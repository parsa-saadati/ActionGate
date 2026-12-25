"""Coalesce signed HTTP requests by principal. Futures settle only after commit."""

import asyncio
import os
from collections import deque
from dataclasses import dataclass
from time import perf_counter

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.access import RateLimited
from app.core.limits import consume_batch
from app.core.security import authorize_target, verify_execute
from app.core.webhook import configured, validate_body
from app.engine.idempotency import INITIAL, existing, fingerprint, schedule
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


class Admissions:
    def __init__(self, identify, size=64):
        if not 1 <= size <= 128:
            raise ValueError("AG_BATCH_SIZE must be 1..128")
        self.identify = identify
        self.size = size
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
            payload = verify_execute(agent, entry.request.headers, entry.raw)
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

    found = await lookup(list(by_key))
    policy = await rules(db, uid)
    inserts = []
    decisions = {}
    denied_at = None
    # Use one lock order across processes when two batches overlap on multiple keys.
    for key in sorted(by_key.keys() - found.keys()):
        for i in by_key[key]:
            payload = checked[i]
            try:
                decision = policy.evaluate(payload)
            except ValueError as exc:
                results[i] = exc
                continue
            if decision.effect == "DENY" and denied_at is None:
                denied_at = await db.scalar(select(func.now()))
            decisions[key] = (i, decision)
            inserts.append(
                {
                    "environment_id": uid,
                    "agent_id": aid,
                    "idempotency_key": key,
                    "payload_sha256": fingerprint(payload),
                    "request": payload,
                    "policy_decision": decision.effect,
                    "matched_policy_id": decision.policy_id,
                    "policy_version": decision.policy_version,
                    "status": INITIAL[decision.effect],
                    "completed_at": denied_at if decision.effect == "DENY" else None,
                    "gateway_overhead_ms": (perf_counter() - batch[i].start) * 1000,
                }
            )
            break
    if inserts:
        winners = await db.scalars(
            insert(ActionRequest)
            .on_conflict_do_nothing(constraint="uq_action_key")
            .returning(ActionRequest),
            inserts,
            execution_options={"render_nulls": True},
        )
        for row in winners:
            key = row.idempotency_key
            found[key] = row
            index, decision = decisions[key]
            results[index] = schedule(db, row, decision)
        if conflicts := decisions.keys() - found.keys():
            found.update(await lookup(list(conflicts)))
    for key, indices in by_key.items():
        for i in indices:
            if isinstance(results[i], dict):
                results[i] = await existing(db, found[key], fingerprint(checked[i]))
    return results
