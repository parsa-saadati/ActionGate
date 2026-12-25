"""Relay committed events to environment-specific Redis channels."""

import json
from datetime import UTC, datetime

from sqlalchemy import delete, func, select

from app.core.management import resolve
from app.models import AuditEvent, EventOutbox


def channel(uid):
    return f"ag:{{{uid}}}:events"


async def publish(sessions, redis):
    async with sessions.begin() as db:
        # Keep publishers ordered across worker replicas. A crash before DELETE
        # can repeat a frame, so clients also compare the per-action version.
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(18703022))):
            return
        batch = (
            await db.scalars(
                select(AuditEvent)
                .join(EventOutbox, AuditEvent.id == EventOutbox.event_id)
                .order_by(AuditEvent.occurred_at, AuditEvent.version)
                .limit(100)
            )
        ).all()
        if not batch:
            return
        async with redis.pipeline(transaction=False) as pipe:
            for event in batch:
                frame = {
                    "event_id": str(event.id),
                    "type": "action.changed",
                    "occurred_at": event.occurred_at.astimezone(UTC)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "action_id": str(event.action_id),
                    "version": event.version,
                    "status": event.summary["status"],
                }
                pipe.publish(
                    channel(event.environment_id), json.dumps(frame, separators=(",", ":"))
                )
            await pipe.execute()
        await db.execute(delete(EventOutbox).where(EventOutbox.event_id.in_([e.id for e in batch])))


async def stream(request, principal):
    async with request.app.state.redis.pubsub() as sub:
        await sub.subscribe(channel(principal.uid))
        yield ": connected\n\n"
        while datetime.now(UTC) < principal.expires:
            message = await sub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            try:
                async with request.app.state.sessions() as db:
                    current = await resolve(db, request)
                if current.uid != principal.uid:
                    break
            except PermissionError:
                break
            if message:
                data = message["data"].decode()
                uid = json.loads(data)["event_id"]
                yield f"id: {uid}\nevent: action.changed\ndata: {data}\n\n"
            else:
                yield ": keepalive\n\n"
