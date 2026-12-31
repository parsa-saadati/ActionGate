"""Internal microbatch endpoints for the optional refund relay.

The agent still signs each original request. A lease is the right to make one
HTTP call per returned claim, never a request to resend a previous call.
"""

import hmac
import json
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from sqlalchemy import select, text

from app.core.access import RateLimited
from app.core.circuits import HOST, breaker, breaker_batch
from app.engine.batch import Entry, store, validate_batch
from app.engine.retry import TARGET
from app.engine.review import rules
from app.seed import ENVIRONMENT, STREAM_AGENT
from app.views import error, snapshot, utc

router = APIRouter(prefix="/_stream", include_in_schema=False)
RESERVE = """
INSERT INTO stream_actions(
 environment_id,agent_id,key,digest,compact,amount,currency,policy,revision)
SELECT $1, $2, x.* FROM unnest($3::text[],$4::text[],$5::bool[],$6::bigint[],
 $7::text[],$8::uuid[],$9::integer[]) AS x(k,d,c,a,m,p,r) ORDER BY k COLLATE "C"
ON CONFLICT(agent_id,key) DO NOTHING RETURNING key,id,upstream_key
"""
LEASE_SQL = """
WITH lease AS (INSERT INTO stream_leases(token,ids) VALUES($1,$2) RETURNING ids)
INSERT INTO stream_outbox(ids) SELECT ids FROM lease
"""
READ = """
SELECT a.*,r.status,r.code,r.elapsed_us,r.confirmed,r.finished
FROM stream_actions a LEFT JOIN stream_results r USING(id)
"""


def authorize(request):
    token = os.getenv("AG_STREAM_TOKEN")
    given = request.headers.get("x-stream-token", "")
    if not token or not given.isascii() or not hmac.compare_digest(token, given):
        raise PermissionError("unauthorized")


async def connection(db):
    return (await (await db.connection()).get_raw_connection()).driver_connection


def response(row, *, console=False):
    status = row["status"] or "executing"
    created = utc(row["created_at"])
    data = dict(
        action_id=str(row["id"]),
        agent_id=str(row["agent_id"]),
        status=status,
        version=3 if row["status"] else 2,
        created_at=created,
        attempts=[],
        policy_decision="ALLOW",
        request={
            "method": "POST",
            "target_url": TARGET,
            "headers": {},
            "idempotency_key": row["key"],
            "body": {"amount": row["amount"], "currency": row["currency"]},
        },
    )
    if row["policy"]:
        data["matched_policy_id"] = str(row["policy"])
    history = [{"status": s, "time": created} for s in ("queued", "executing")]
    if row["status"]:
        outcome = {
            "succeeded": "success",
            "failed_fast": "permanent_failure",
            "outcome_unknown": "uncertain",
        }[status]
        attempt = dict(
            attempt_number=1,
            started_at=created,
            latency_ms=row["elapsed_us"] / 1000,
            outcome=outcome,
        )
        if row["code"]:
            data["response_status_code"] = attempt["upstream_status_code"] = row["code"]
        if status == "succeeded":
            data["response_body"] = {"refunded": row["confirmed"]}
        if status != "outcome_unknown":
            data["completed_at"] = utc(row["finished"])
        data["attempts"].append(attempt)
        history.append({"status": status, "time": utc(row["finished"])})
    if console:
        data.update(history=history, approval=None, letter=None)
    return data


async def read_one(db, uid, action_id):
    row = await db.execute(
        text(READ + " WHERE a.compact AND a.environment_id=:uid AND a.id=:id"),
        {"uid": uid, "id": action_id},
    )
    return row.mappings().first()


def failure(exc):
    if isinstance(exc, RateLimited):
        return {"code": 429, "error": "rate_limited", "retry": exc.retry_after}
    if isinstance(exc, PermissionError):
        if str(exc) == "target_forbidden":
            return {"code": 403, "error": "target_forbidden"}
        return {"code": 401, "error": "unauthorized"}
    if not isinstance(exc, (ValueError, RecursionError)):
        raise exc
    return {"code": 422, "error": "invalid_request"}


def previous(row, digest):
    out = {"code": 409, "id": str(row["id"])}
    if row["digest"] != digest:
        return out | {"error": "payload_mismatch"}
    if row["status"] in (None, "outcome_unknown"):
        return out | {"error": row["status"] or "in_flight"}
    return out | {"code": 200, "body": response(row)}


async def admit_group(request, db, entries):
    from app.main import identify

    state = request.app.state
    try:
        agent, rpm = await identify(db, entries[0].request, lock=True)
    except PermissionError as exc:
        # An inactive agent is a definitive authorization failure, not overload.
        return {"items": [failure(exc) for _ in entries]}
    checked = await validate_batch(entries, agent, rpm, state.redis)
    engine = await rules(db, agent.environment_id)
    results = [None] * len(entries)
    groups = {}
    for i, p in enumerate(checked):
        if isinstance(p, Exception):
            results[i] = failure(p)
        else:
            groups.setdefault(p["idempotency_key"], []).append(i)
    if not groups:
        return {"items": results}
    lease = uuid4()
    uid = agent.environment_id
    waits = await breaker_batch(state.redis, [(uid, HOST, "acquire", lease)] * len(groups))
    rows = []
    for (key, idx), wait in zip(groups.items(), waits, strict=True):
        i = idx[0]
        p = checked[i]
        try:
            d = engine.evaluate(p)
        except ValueError as exc:
            # A policy edit must not invalidate a previously accepted key.
            for k in idx:
                results[k] = failure(exc)
            continue
        compact = (
            not wait and d.effect == "ALLOW" and p["method"] == "POST" and p["target_url"] == TARGET
        )
        rows.append(
            (
                key,
                entries[i].digest,
                compact,
                p["body"].get("amount", 0),
                p["body"].get("currency", ""),
                d.policy_id,
                d.policy_version,
            )
        )
    conn = await connection(db)
    inserted = {}
    if rows:
        inserted = {
            r["key"]: r
            for r in await conn.fetch(
                RESERVE, uid, agent.agent_id, *map(list, zip(*rows, strict=True))
            )
        }
    missing = [key for key in groups if key not in inserted]
    old = {}
    if missing:
        old = {
            r["key"]: r
            for r in await conn.fetch(
                READ + " WHERE a.agent_id=$1 AND a.key=ANY($2::text[])", agent.agent_id, missing
            )
        }
    compact_keys = {r[0] for r in rows if r[2]}
    claims = []
    slow = []
    for key, idx in groups.items():
        if key in old:
            if old[key]["compact"]:
                for k in idx:
                    results[k] = previous(old[key], entries[k].digest)
            else:
                slow.extend(idx)
            continue
        if key not in inserted:
            continue
        if key not in compact_keys:
            slow.extend(idx)
            continue
        i = idx[0]
        record = inserted[key]
        claims.append(record["id"])
        results[i] = {
            "code": 202,
            "id": str(record["id"]),
            "up": str(record["upstream_key"]),
            **checked[i]["body"],
        }
        for k in idx[1:]:
            err = "in_flight" if entries[k].digest == entries[i].digest else "payload_mismatch"
            results[k] = {"code": 409, "id": str(record["id"]), "error": err}
    if claims:
        await conn.execute(LEASE_SQL, lease, claims)
    if slow:
        admitted = await store(db, agent, [entries[i] for i in slow], [checked[i] for i in slow])
        for i, a in zip(slow, admitted, strict=True):
            if isinstance(a, Exception):
                results[i] = failure(a)
                continue
            v = {
                "code": a.status_code,
                "id": str(a.action.id),
                "status": a.action.status,
                "error": a.code or "",
            }
            if a.status_code == 200:
                v["body"] = snapshot(a.action, a.attempts)
            results[i] = v
    return {"items": results, "token": str(lease) if claims else ""}


@router.post("/admit")
async def admit(request: Request):
    authorize(request)
    data = await request.json()
    if not isinstance(data, list) or not 1 <= len(data) <= 128:
        return error(422, "invalid_request")
    from time import perf_counter

    batch = []
    for stamp, sig, key, raw in data:
        headers = {
            "x-agent-id": str(STREAM_AGENT),
            "x-timestamp": stamp,
            "x-signature-256": sig,
            "idempotency-key": key,
        }
        batch.append(
            Entry(
                SimpleNamespace(headers=headers, app=request.app),
                raw.encode(),
                perf_counter(),
                None,
            )
        )
    async with request.app.state.sessions.begin() as db:
        result = await admit_group(request, db, batch)
    return result


# Remove the one-shot lease and append all outcomes and their publication
# record atomically. Retrying this transaction never gives out execution rights.
FINISH = """
WITH taken AS (
 DELETE FROM stream_leases WHERE token=$1 AND ids=$2 RETURNING ids
), done AS (
 INSERT INTO stream_results(id,status,code,elapsed_us,confirmed)
 SELECT x.id,CASE WHEN x.code BETWEEN 200 AND 299 AND x.amount=a.amount THEN 'succeeded'
                  WHEN x.code IN (400,401,403,404,409,422) THEN 'failed_fast'
                  ELSE 'outcome_unknown' END,x.code,x.us,x.amount
 FROM taken t CROSS JOIN LATERAL unnest(t.ids,$3::integer[],$4::integer[],$5::bigint[])
 x(id,code,us,amount)
 JOIN stream_actions a ON x.id=a.id
 RETURNING id,status
)
INSERT INTO stream_outbox(ids,states)
SELECT array_agg(id ORDER BY id),array_agg(status ORDER BY id) FROM done HAVING count(*)>0
RETURNING cardinality(ids)
"""


async def save(db, token, ids, codes, elapsed, amounts):
    conn = await connection(db)
    n = await conn.fetchval(FINISH, token, ids, codes, elapsed, amounts)
    if not n and await conn.fetchval(
        "SELECT EXISTS(SELECT FROM stream_leases WHERE token=$1)", token
    ):
        raise ValueError("Mismatched claim group")
    if n and n != len(ids):
        raise ValueError("Incomplete result group")
    return n or 0


@router.post("/finish")
async def finish(request: Request):
    authorize(request)
    data = await request.json()
    token = UUID(data["token"])
    if not 1 <= len(data["items"]) <= 128:
        return error(422, "invalid_request")
    ids, codes, elapsed, amounts = map(list, zip(*data["items"], strict=True))
    ids = [UUID(x) for x in ids]
    async with request.app.state.sessions.begin() as db:
        n = await save(db, token, ids, codes, elapsed, amounts)
    if n:
        failures = [i for i, c in enumerate(codes) if not c or c >= 500]
        if failures:
            await breaker_batch(
                request.app.state.redis,
                [
                    (ENVIRONMENT, HOST, "failure", token if j == 0 else ids[k])
                    for j, k in enumerate(failures)
                ],
            )
        else:
            await breaker(request.app.state.redis, ENVIRONMENT, "success", token)
    return {"saved": n}


async def sweep(sessions):
    async with sessions.begin() as db:
        rows = (
            await db.execute(
                text("""
        SELECT token,ids FROM stream_leases WHERE created_at<now()-interval '45 seconds'
        ORDER BY created_at LIMIT 32 FOR UPDATE SKIP LOCKED
        """)
            )
        ).all()
        for token, ids in rows:
            n = len(ids)
            await save(db, token, ids, [0] * n, [0] * n, [None] * n)


async def publish_stream(sessions, redis):
    from app.events import channel

    async with sessions.begin() as db:
        if not await db.scalar(select(text("pg_try_advisory_xact_lock(18703029)"))):
            return False
        rows = await db.execute(
            text("""
            DELETE FROM stream_outbox WHERE sequence IN
            (SELECT sequence FROM stream_outbox ORDER BY sequence LIMIT 64)
            RETURNING sequence,ids,states,created_at
        """)
        )
        batches = sorted(rows.all())
        if not batches:
            return False
        async with redis.pipeline(transaction=False) as pipe:
            for _, ids, states, at in batches:
                frames = []
                for i, aid in enumerate(ids):
                    for version, status in (
                        [(3, states[i])] if states else [(1, "queued"), (2, "executing")]
                    ):
                        # Disjoint UUID variants for the three immutable events.
                        event = UUID(int=aid.int ^ (version << 76))
                        frames.append(
                            json.dumps(
                                {
                                    "type": "action.changed",
                                    "action_id": str(aid),
                                    "event_id": str(event),
                                    "occurred_at": utc(at),
                                    "status": status,
                                    "version": version,
                                },
                                separators=(",", ":"),
                            )
                        )
                pipe.publish(channel(ENVIRONMENT), "\n".join(frames))
            await pipe.execute()
    return len(batches) == 64


async def cursor_row(db, uid, cursor):
    from app.models import ActionRequest, StreamAction

    for model in (ActionRequest, StreamAction):
        query = select(model.id, model.created_at).where(
            model.environment_id == uid, model.id == cursor
        )
        if model == StreamAction:
            query = query.where(StreamAction.compact)
        found = (await db.execute(query)).first()
        if found:
            return found
    return None


async def mixed_page(db, uid, query, limit, last, *, status=None, agent_id=None, decision=None):
    """Merge at most two indexed pages on a single repeatable read snapshot."""
    from app.models import ActionRequest

    regular = (
        await db.scalars(
            query.order_by(ActionRequest.created_at.desc(), ActionRequest.id.desc()).limit(
                limit + 1
            )
        )
    ).all()
    rows = [(a.created_at, a.id, a, None) for a in regular]
    if (
        uid == ENVIRONMENT
        and agent_id in (None, STREAM_AGENT)
        and decision in (None, "ALLOW")
        and status in (None, "succeeded", "failed_fast", "outcome_unknown", "executing")
    ):
        sql = READ + " WHERE a.environment_id=:uid AND a.compact"
        params = {"uid": uid, "size": limit + 1}
        if last:
            sql += " AND (a.created_at,a.id)<(:created,:cursor)"
            params.update(created=last.created_at, cursor=last.id)
        if status:
            sql += " AND coalesce(r.status,'executing')=:status"
            params["status"] = status
        sql += " ORDER BY a.created_at DESC,a.id DESC LIMIT :size"
        records = await db.execute(text(sql), params)
        rows.extend((r["created_at"], r["id"], None, r) for r in records.mappings())
        rows.sort(key=lambda x: x[:2], reverse=True)
    return rows[:limit], str(rows[limit - 1][1]) if len(rows) > limit else None
