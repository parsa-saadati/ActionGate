"""Relay committed events to environment-specific Redis channels."""

import json
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import func, select, text

from app.core.management import resolve


def channel(uid):
    return f"ag:{{{uid}}}:events"


PAGE = 512


async def publish(sessions, redis):
    async with sessions.begin() as db:
        # Keep publishers ordered across worker replicas. A crash before commit
        # can repeat a frame, so clients also compare the per-action version.
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(18703022))):
            return
        # Lock and consume physical row locations in the same statement only.
        # Avoid joining every queued event against the page when table estimates
        # lag a burst. Rollback restores the page if Redis publication fails.
        batch = (
            await db.execute(
                text("""
            WITH popped AS (
                DELETE FROM event_outbox o WHERE o.ctid = ANY(ARRAY(
                    SELECT ctid FROM event_outbox
                    ORDER BY occurred_at,event_id LIMIT :size FOR UPDATE
                ))
                RETURNING o.event_id
            )
            SELECT a.environment_id,json_build_object(
                'event_id',a.id,'type','action.changed',
                'occurred_at',to_char(a.occurred_at AT TIME ZONE 'UTC',
                                      'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                'action_id',a.action_id,'version',a.version,'status',a.summary->>'status'
            )::text AS frame
            FROM popped p CROSS JOIN LATERAL (
                SELECT id,environment_id,occurred_at,action_id,version,summary
                FROM audit_events WHERE id=p.event_id LIMIT 1
            ) a
            ORDER BY a.occurred_at,a.version,a.id
        """),
                {"size": PAGE},
            )
        ).all()
        if not batch:
            return False
        # JSON text escapes newlines. One bounded packet per environment retains
        # every event and also accepts the previous single-event wire format.
        packets = defaultdict(list)
        for uid, frame in batch:
            packets[uid].append(frame)
        async with redis.pipeline(transaction=False) as pipe:
            for uid, frames in packets.items():
                pipe.publish(channel(uid), "\n".join(frames))
            await pipe.execute()
        return len(batch) == PAGE


def sse_packet(raw, *, latest=False):
    frames = raw.rsplit(b"\n", 1)[-1:] if latest else raw.split(b"\n")
    return "".join(
        f"id: {json.loads(data)['event_id']}\nevent: action.changed\ndata: {data}\n\n"
        for data in (frame.decode() for frame in frames)
    )


async def stream(request, principal, *, latest=False):
    async with request.app.state.redis.pubsub() as sub:
        await sub.subscribe(channel(principal.uid))
        yield ": connected\n\n"
        while datetime.now(UTC) < principal.expires:
            message = await sub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            try:
                async with request.app.state.sessions() as db:
                    current = await resolve(db, request)
                if (current.uid, current.name, current.role) != (
                    principal.uid,
                    principal.name,
                    principal.role,
                ):
                    break
            except PermissionError:
                break
            if message:
                yield sse_packet(message["data"], latest=latest)
            else:
                yield ": keepalive\n\n"
