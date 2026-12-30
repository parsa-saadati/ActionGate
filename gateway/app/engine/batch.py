"""Coalesce signed HTTP requests by principal. Futures settle only after commit."""

import asyncio
import json
import os
from collections import deque
from dataclasses import dataclass
from time import perf_counter

from sqlalchemy import select, text

from app.core.access import RateLimited
from app.core.limits import consume_batch
from app.core.security import authorize_target, verify_and_hash
from app.core.webhook import configured, validate_body
from app.engine.idempotency import INITIAL, Admission, existing
from app.engine.replay import Refund
from app.engine.review import rules
from app.models import ActionRequest


class Overloaded(Exception):
    """Too many submissions awaiting admission for this agent."""


@dataclass
class Entry:
    request: object
    raw: bytes
    start: float
    future: asyncio.Future
    digest: str = ""


class Admissions:
    def __init__(self, identify, size=64):
        if not 1 <= size <= 128:
            raise ValueError("AG_BATCH_SIZE must be 1..128")
        self.identify = identify
        self.size = size
        self.wait_ms = int(os.getenv("AG_BATCH_WAIT_MS", "0"))
        if not 0 <= self.wait_ms <= 15:
            raise ValueError("AG_BATCH_WAIT_MS must be 0..15")
        self.limit = int(os.getenv("AG_PENDING_LIMIT", "8192"))
        if not 1 <= self.limit <= 8192:
            raise ValueError("AG_PENDING_LIMIT must be 1..8192")
        self.pending = {}
        self.saturated = set()
        self.tasks = set()

    async def submit(self, uid, request, raw, start):
        fresh = uid not in self.pending
        queue = self.pending.setdefault(uid, deque())
        if len(queue) >= self.limit:
            raise Overloaded
        future = asyncio.get_running_loop().create_future()
        queue.append(Entry(request, raw, start, future))
        if len(queue) == self.limit:
            self.saturated.add(str(uid).encode())
        if fresh:
            task = asyncio.create_task(self.drain(uid, queue))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return await future

    async def drain(self, uid, queue):
        try:
            while queue:
                # Age the oldest entry only. Never sleep again on an overdue batch.
                if self.wait_ms and len(queue) < self.size:
                    delay = queue[0].start + self.wait_ms / 1000 - perf_counter()
                    if delay > 0:
                        await asyncio.sleep(delay)
                batch = [queue.popleft() for _ in range(min(len(queue), self.size))]
                self.saturated.discard(str(uid).encode())
                state = batch[0].request.app.state
                try:
                    async with state.sessions.begin() as db:
                        agent, rpm = await self.identify(db, batch[0].request, lock=True)
                        checked = await validate_batch(batch, agent, rpm, state.redis)
                        results = await store(db, agent, batch, checked)
                except Exception as exc:
                    results = [exc] * len(batch)
                for e, result in zip(batch, results, strict=True):
                    if not e.future.done():
                        if isinstance(result, BaseException):
                            e.future.set_exception(result)
                        else:
                            e.future.set_result(result)
        finally:
            self.pending.pop(uid, None)
            self.saturated.discard(str(uid).encode())


async def validate_batch(batch, agent, rpm, redis):
    checked = []
    signed = []
    endpoint = configured()
    webhook = endpoint and agent.agent_id == endpoint.agent_id
    for i, entry in enumerate(batch):
        try:
            payload, entry.digest = verify_and_hash(agent, entry.request.headers, entry.raw)
            if webhook:
                if (
                    payload["method"] != "POST"
                    or payload["target_url"] != endpoint.url
                    or endpoint.origin not in agent.allowed_targets
                ):
                    raise PermissionError("target_forbidden")
                validate_body(payload["body"])
            signed.append(i)
            checked.append(payload)
        except (ValueError, PermissionError, RecursionError) as exc:
            checked.append(exc)
    if signed:
        waits = await consume_batch(
            redis, agent.environment_id, rpm, agent.agent_id, agent.max_rpm, len(signed)
        )
        for i, wait in zip(signed, waits, strict=True):
            if wait:
                checked[i] = RateLimited(wait)
            elif not webhook:
                try:
                    await check_refund(agent, checked[i])
                except (ValueError, PermissionError) as exc:
                    checked[i] = exc
    return checked


async def check_refund(agent, payload):
    await authorize_target(agent, payload["target_url"], sandbox=True)
    if payload["method"] not in {"POST", "DELETE"}:
        raise ValueError("Unsupported operation")
    if payload["method"] == "POST" or payload["body"]:
        amount = payload["body"].get("amount")
        if isinstance(amount, float) and amount.is_integer():
            payload["body"]["amount"] = int(amount)
        Refund.model_validate(payload["body"])
    return payload


# All three writes share the transaction that locked the principal and policy snapshot.
# PostgreSQL schedules only rows actually inserted, including on cross-process races.
INSERT_BATCH = text("""
WITH input AS MATERIALIZED (
 SELECT * FROM jsonb_to_recordset(CAST(:items AS jsonb)) AS x(
    k text, digest text, payload jsonb, effect text, policy uuid, revision integer,
    initial text, elapsed double precision, ttl bigint)
), added AS (
 INSERT INTO action_requests
    (environment_id,agent_id,idempotency_key,payload_sha256,request,
     policy_decision,matched_policy_id,policy_version,status,completed_at,gateway_overhead_ms)
 SELECT :env,:agent,k,digest,payload,effect,policy,revision,initial,
        CASE WHEN effect='DENY' THEN now() END,elapsed
 FROM input ORDER BY k COLLATE "C"
 ON CONFLICT ON CONSTRAINT uq_action_key DO NOTHING
 RETURNING id,idempotency_key,environment_id,status,version,created_at
), queued AS (
 INSERT INTO dispatch(environment_id,action_id,queued_version,attempt_number,not_before)
 SELECT environment_id,id,version,1,created_at FROM added WHERE status='queued'
), reviews AS (
 INSERT INTO approval_tasks(environment_id,action_id,expires_at)
 SELECT environment_id,id,created_at + ttl * interval '1 minute'
 FROM added JOIN input ON idempotency_key=k WHERE status='awaiting_approval'
)
SELECT id,idempotency_key,status FROM added
""")


async def store(db, agent, batch, checked):
    # identify holds shared locks on the environment and agent for this transaction.
    uid, aid = agent.environment_id, agent.agent_id
    by_key = {}
    results = list(checked)
    for i, payload in enumerate(checked):
        if not isinstance(payload, BaseException):
            by_key.setdefault(payload["idempotency_key"], []).append(i)
    if not by_key:
        return results

    async def lookup(keys):
        rows = await db.scalars(
            select(ActionRequest).where(
                ActionRequest.environment_id == uid,
                ActionRequest.agent_id == aid,
                ActionRequest.idempotency_key.in_(keys),
            )
        )
        return {r.idempotency_key: r for r in rows}

    policy = await rules(db, uid)
    inserts = []
    candidates = {}
    for key, indices in by_key.items():
        for i in indices:
            try:
                decision = policy.evaluate(checked[i])
            except ValueError as exc:
                results[i] = exc
                continue
            candidates[key] = i
            inserts.append(
                {
                    "k": key,
                    "digest": batch[i].digest,
                    "payload": checked[i],
                    "effect": decision.effect,
                    "policy": str(decision.policy_id) if decision.policy_id else None,
                    "revision": decision.policy_version,
                    "initial": INITIAL[decision.effect],
                    "elapsed": (perf_counter() - batch[i].start) * 1000,
                    "ttl": decision.approval_ttl_minutes,
                }
            )
            break

    unresolved = set(by_key)
    if inserts:
        rows = await db.execute(
            INSERT_BATCH,
            {
                "env": uid,
                "agent": aid,
                "items": json.dumps(inserts, ensure_ascii=False, separators=(",", ":")),
            },
        )
        for row in rows:
            key = row.idempotency_key
            index = candidates[key]
            denied = row.status == "rejected"
            results[index] = Admission(
                ActionRequest(id=row.id, status=row.status),
                403 if denied else 202,
                True,
                "policy_denied" if denied else None,
            )
            if len(by_key[key]) == 1:
                unresolved.remove(key)
    if unresolved:
        # A committed duplicate keeps its original decision even if today's rules
        # would reject the old payload. The separate statement sees concurrent winners.
        found = await lookup(list(unresolved))
        for key, row in found.items():
            for i in by_key[key]:
                if not isinstance(results[i], Admission):
                    results[i] = await existing(db, row, batch[i].digest)
    return results
