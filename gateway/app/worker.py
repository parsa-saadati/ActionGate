"""Durable dispatch and recovery. No database lock is held during a refund."""

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from time import monotonic
from urllib.parse import urlsplit

import aiohttp
import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.circuits import breaker_batch
from app.core.security import CHAOS_ORIGIN
from app.core.webhook import configured, credential
from app.db import make_engine
from app.engine.completion import finish_successes
from app.engine.retry import (
    CAPABILITY_VERSION,
    LEASE,
    TARGET,
    UNKNOWN,
    Job,
    Result,
    Settings,
    next_time,
    send,
    stop_uncertain_retry,
)
from app.engine.webhook import deliver
from app.maintenance import maintenance
from app.models import (
    ActionRequest,
    Agent,
    ApprovalTask,
    DeadLetterItem,
    Dispatch,
    Environment,
    ExecutionAttempt,
)
from app.seed import ENVIRONMENT, STREAM_AGENT

DEFAULTS = Settings()


def work_query():
    return (
        select(Dispatch, ActionRequest, Environment)
        .join_from(
            Dispatch,
            ActionRequest,
            and_(
                Dispatch.environment_id == ActionRequest.environment_id,
                Dispatch.action_id == ActionRequest.id,
            ),
        )
        .join_from(Dispatch, Environment, Environment.id == Dispatch.environment_id)
        .where(or_(Environment.kind == "sandbox", Environment.id == ENVIRONMENT))
    )


def active(env, now):
    return env.status == "active" and (not env.expires_at or env.expires_at > now)


def deadline(action, env, settings):
    if (
        action.capability_version != CAPABILITY_VERSION
        or not action.retry_until
        or action.request["target_url"] != TARGET
        or action.request["method"] != "POST"
    ):
        return None
    retention = settings.retention(env.kind == "sandbox")
    if retention:
        return min(action.retry_until, action.first_sent_at + timedelta(seconds=retention))
    return None


def save_result(db, item, action, env, result, elapsed_ms, now, settings):
    due = (
        next_time(
            settings,
            now,
            item.attempt_number,
            result,
            deadline(action, env, settings),
            action.scenario,
        )
        if active(env, now)
        else None
    )
    db.add(
        ExecutionAttempt(
            environment_id=env.id,
            action_id=action.id,
            attempt_number=item.attempt_number,
            started_at=item.started_at or action.first_sent_at,
            latency_ms=max(0, elapsed_ms),
            upstream_status_code=result.code,
            outcome=result.outcome,
            next_retry_at=due,
        )
    )
    item.status = "done"
    item.lease_until = None
    action.version += 1
    action.status = "queued" if due else result.status
    action.response_status_code = result.code
    action.response_body = result.body
    if due:
        db.add(
            Dispatch(
                environment_id=env.id,
                action_id=action.id,
                queued_version=action.version,
                attempt_number=item.attempt_number + 1,
                not_before=due,
            )
        )
    elif action.status != "outcome_unknown":
        action.completed_at = now
        if action.status == "dlq":
            db.add(
                DeadLetterItem(
                    environment_id=env.id,
                    action_id=action.id,
                    failure_reason=f"Retry budget exhausted ({result.code or 'connection'})",
                    last_payload=action.request["body"],
                )
            )


async def eligible(db, action, env, now, agent):
    endpoint = configured()
    event = (
        endpoint
        and action.request["target_url"] == endpoint.url
        and action.agent_id == endpoint.agent_id
        and env.id == ENVIRONMENT
    )
    if (
        not active(env, now)
        or action.request.get("headers")
        or (not event and action.request["target_url"] != TARGET)
        or action.request["method"] != "POST"
    ):
        return False
    if not agent or (endpoint.origin if event else CHAOS_ORIGIN) not in agent.allowed_targets:
        return False
    if action.policy_decision == "REQUIRE_APPROVAL":
        return (
            await db.scalar(
                select(ApprovalTask.status).where(
                    ApprovalTask.environment_id == env.id, ApprovalTask.action_id == action.id
                )
            )
            == "approved"
        )
    return action.policy_decision == "ALLOW"


def candidates(limit):
    # Lock only the leading due rows before joining the much wider action history.
    # A literal partial-index predicate also works with PostgreSQL generic plans.
    blocked = select(Environment.id).where(
        Environment.kind != "sandbox", Environment.id != ENVIRONMENT
    )
    return (
        select(Dispatch.id)
        .where(
            text("dispatch.status IN ('ready','claimed')"),
            Dispatch.not_before <= func.now(),
            or_(Dispatch.lease_until.is_(None), Dispatch.lease_until <= func.now()),
            Dispatch.environment_id.not_in(blocked),
        )
        .order_by(Dispatch.not_before, Dispatch.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte()
        .prefix_with("MATERIALIZED")
    )


async def claim(sessions, redis=None, settings=DEFAULTS) -> Job | None:
    jobs = await claim_many(sessions, redis, settings, 1)
    return jobs[0] if jobs else None


# All selected dispatch and action rows are locked and authorized by claim_many.
# Only untouched, first attempts share this statement. Retried jobs retain the
# original first_sent_at and retention deadline via start_job.
START_FIRST = text("""
WITH claimed AS (
 UPDATE dispatch SET status='claimed',started_at=:now,lease_until=:lease
 WHERE id=ANY(CAST(:ids AS uuid[])) AND status='ready' AND attempt_number=1
 RETURNING id, environment_id,action_id,queued_version
)
UPDATE action_requests a
SET status='executing',version=a.version+1,first_sent_at=:now,capability_version=:cap,
    retry_until=CASE WHEN a.request->>'target_url'=:target
    THEN CASE WHEN e.kind='sandbox' THEN CAST(:sandbox AS timestamptz)
              ELSE CAST(:hosted AS timestamptz) END END
FROM claimed c JOIN environments e ON c.environment_id=e.id
WHERE a.id=c.action_id AND a.environment_id=c.environment_id
  AND a.status='queued' AND a.version=c.queued_version AND a.first_sent_at IS NULL
RETURNING c.id
""")


async def mark_started(db, ids, now, settings):
    hosted = settings.retention(False)
    started = await db.scalars(
        START_FIRST,
        dict(
            ids=ids,
            now=now,
            lease=now + LEASE,
            cap=CAPABILITY_VERSION,
            target=TARGET,
            sandbox=now + timedelta(seconds=settings.retention(True)),
            hosted=now + timedelta(seconds=hosted) if hosted else None,
        ),
    )
    if set(started) != set(ids):
        raise SQLAlchemyError("Dispatch changed during claim")


async def start_first(db, first, now, settings):
    await mark_started(db, [item.id for item, _, _ in first], now, settings)
    return [
        Job(
            item.id,
            action.version + 1,
            action.upstream_key,
            action.request["body"],
            env.id,
            1,
            action.scenario if env.kind == "sandbox" else None,
            False,
            None,
            action.request["target_url"],
            stream=action.agent_id == STREAM_AGENT,
        )
        for item, action, env in first
    ]


async def claim_first(db, redis, settings, limit):
    """Narrow read for first ALLOW refunds. Fall back as a unit for mixed queues."""
    due = candidates(limit)
    # Keep the authorization rows locked through commit. A concurrent scope edit
    # wins if it already holds the lock. Skip those rows until the next poll.
    rows = (
        await db.execute(
            select(
                Dispatch.id,
                Dispatch.environment_id,
                Dispatch.status,
                Dispatch.attempt_number,
                Dispatch.queued_version,
                ActionRequest.status.label("action_status"),
                ActionRequest.version,
                ActionRequest.policy_decision,
                ActionRequest.request,
                ActionRequest.first_sent_at,
                ActionRequest.upstream_key,
                ActionRequest.agent_id,
                Environment.kind,
                Environment.expires_at,
                Environment.status.label("env_status"),
                Agent.is_active,
                Agent.allowed_targets,
            )
            .select_from(Dispatch)
            .join(due, due.c.id == Dispatch.id)
            .join(
                ActionRequest,
                and_(
                    ActionRequest.id == Dispatch.action_id,
                    ActionRequest.environment_id == Dispatch.environment_id,
                ),
            )
            .join(Environment, Environment.id == Dispatch.environment_id)
            .join(
                Agent,
                and_(
                    Agent.id == ActionRequest.agent_id,
                    Agent.environment_id == Dispatch.environment_id,
                ),
            )
            .order_by(Dispatch.not_before, Dispatch.id)
            .with_for_update(of=ActionRequest, skip_locked=True)
            .suffix_with("FOR SHARE OF environments, agents SKIP LOCKED")
        )
    ).all()
    if not rows:
        return []
    if not all(
        r.status == "ready"
        and r.attempt_number == 1
        and r.first_sent_at is None
        and r.action_status == "queued"
        and r.version == r.queued_version
        and r.policy_decision == "ALLOW"
        and r.request.get("method") == "POST"
        and r.request.get("target_url") == TARGET
        and not r.request.get("headers")
        and r.is_active
        and CHAOS_ORIGIN in r.allowed_targets
        and r.env_status == "active"
        and r.expires_at is None
        and r.kind == "self_hosted"
        and r.environment_id == ENVIRONMENT
        for r in rows
    ):
        return None
    waits = (
        await breaker_batch(
            redis, [(r.environment_id, urlsplit(TARGET).hostname, "acquire", r.id) for r in rows]
        )
        if redis is not None
        else [0] * len(rows)
    )
    now = await db.scalar(select(func.clock_timestamp()))
    first = []
    deferred = {}
    for r, wait in zip(rows, waits, strict=True):
        if wait:
            deferred.setdefault(min(1000, wait), []).append(r.id)
        else:
            first.append(r)
    for delay, ids in deferred.items():
        await db.execute(
            update(Dispatch)
            .where(Dispatch.id.in_(ids))
            .values(lease_until=now + timedelta(milliseconds=delay))
        )
    if not first:
        return []
    await mark_started(db, [r.id for r in first], now, settings)
    return [
        Job(
            r.id,
            r.version + 1,
            r.upstream_key,
            r.request["body"],
            r.environment_id,
            1,
            None,
            False,
            None,
            TARGET,
            stream=r.agent_id == STREAM_AGENT,
        )
        for r in first
    ]


async def claim_many(sessions, redis, settings, limit):
    async with sessions.begin() as db:
        if limit > 1:
            jobs = await claim_first(db, redis, settings, limit)
            if jobs is not None:
                return jobs
        due = candidates(limit)
        rows = (
            await db.execute(
                work_query()
                .join(due, due.c.id == Dispatch.id)
                .order_by(Dispatch.not_before, Dispatch.id)
                .with_for_update(skip_locked=True, of=ActionRequest)
            )
        ).all()
        if not rows:
            return []
        # Re-read locked scope rows after selecting the queue. Skip revocations in progress.
        envs = set(
            await db.scalars(
                select(Environment)
                .where(Environment.id.in_({e.id for _, _, e in rows}))
                .execution_options(populate_existing=True)
                .with_for_update(read=True, skip_locked=True)
            )
        )
        agents = {
            (a.environment_id, a.id): a
            for a in await db.scalars(
                select(Agent)
                .where(Agent.id.in_({a.agent_id for _, a, _ in rows}), Agent.is_active)
                .order_by(Agent.id)
                .with_for_update(read=True)
            )
        }
        now = await db.scalar(select(func.clock_timestamp()))
        ready = []
        for row in rows:
            _, action, env = row
            if env in envs:
                agent = agents.get((env.id, action.agent_id))
                state = await prepare(db, row, agent, now, settings)
                if state is not None:
                    ready.append((*row, *state))
        if not ready:
            return []
        waits = (
            await breaker_batch(
                redis,
                [
                    (env.id, urlsplit(action.request["target_url"]).hostname, "acquire", item.id)
                    for item, action, env, _, _ in ready
                ],
            )
            if redis is not None
            else [0] * len(ready)
        )
        now = await db.scalar(select(func.clock_timestamp()))
        jobs = []
        first = []
        for (item, action, env, uncertain, until), wait in zip(ready, waits, strict=True):
            if wait:
                item.lease_until = now + timedelta(milliseconds=min(1000, wait))
            elif active(env, now):
                if item.attempt_number == 1 and not action.first_sent_at and len(ready) > 1:
                    first.append((item, action, env))
                else:
                    jobs.append(start_job(item, action, env, uncertain, until, now, settings))
        if first:
            jobs.extend(await start_first(db, first, now, settings))
        return jobs


async def prepare(db, row, agent, now, settings):
    item, action, env = row
    if item.status == "claimed":
        if action.status == "executing" and action.version == item.queued_version + 1:
            started = item.started_at or action.first_sent_at
            save_result(db, *row, UNKNOWN, (now - started).total_seconds() * 1000, now, settings)
        else:
            item.status = "cancelled"
        return None
    if action.status != "queued" or action.version != item.queued_version:
        item.status = "cancelled"
        return None
    uncertain = False
    if item.attempt_number > 1:
        previous = await db.scalar(
            select(ExecutionAttempt).where(
                ExecutionAttempt.environment_id == env.id,
                ExecutionAttempt.action_id == action.id,
                ExecutionAttempt.attempt_number == item.attempt_number - 1,
            )
        )
        if not previous or not previous.next_retry_at:
            item.status = "cancelled"
            return None
        uncertain = previous.outcome == "uncertain"
    until = deadline(action, env, settings)
    allowed = await eligible(db, action, env, now, agent)
    if uncertain and (not allowed or not until or now >= until):
        item.status = "cancelled"
        await stop_uncertain_retry(db, action)
        return None
    if not allowed:
        item.status = "cancelled"
        action.status = "expired"
        action.completed_at = now
        action.version += 1
        return None
    return uncertain, until


def start_job(item, action, env, uncertain, until, now, settings):
    item.status = "claimed"
    item.lease_until = now + LEASE
    item.started_at = now
    action.status = "executing"
    action.version += 1
    if action.first_sent_at is None:
        action.first_sent_at = now
        action.capability_version = CAPABILITY_VERSION
        retention = settings.retention(env.kind == "sandbox")
        if retention and action.request["target_url"] == TARGET:
            action.retry_until = now + timedelta(seconds=retention)
    return Job(
        item.id,
        action.version,
        action.upstream_key,
        action.request["body"],
        env.id,
        item.attempt_number,
        action.scenario if env.kind == "sandbox" else None,
        uncertain,
        until,
        action.request["target_url"],
        stream=action.agent_id == STREAM_AGENT,
    )


async def finish(sessions, job: Job, result: Result, latency_ms: float, settings=DEFAULTS):
    saved = await finish_many(sessions, [(job, result, latency_ms)], settings)
    return bool(saved)


async def finish_many(sessions, completed, settings):
    # A deadlock/serialization abort rolls back the entire transaction. Only
    # replay its DB writes, using the original results and the same lease fence.
    for attempt in range(3):
        try:
            return await persist_results(sessions, completed, settings)
        except DBAPIError as exc:
            code = getattr(exc.orig, "sqlstate", None)
            if code not in {"40P01", "40001"} or attempt == 2:
                raise
            logging.warning("Retrying aborted result transaction (%s)", code)
            await asyncio.sleep(0.01 * 2**attempt)


async def persist_results(sessions, completed, settings):
    results = {job.dispatch_id: (job, result, latency) for job, result, latency in completed}
    accepted = []
    async with sessions.begin() as db:
        scopes = set(
            await db.scalars(
                select(Environment.id)
                .where(
                    Environment.id.in_({job.environment_id for job, _, _ in completed}),
                    or_(Environment.kind == "sandbox", Environment.id == ENVIRONMENT),
                )
                .order_by(Environment.id)
                .with_for_update(read=True)
            )
        )
        successes = [
            r
            for r in results.values()
            if r[0].environment_id in scopes
            and r[1].status == "succeeded"
            and r[1].outcome == "success"
        ]
        if len(successes) > 1:
            saved = await finish_successes(db, successes)
            for dispatch_id in saved:
                job, result, _ = results.pop(dispatch_id)
                accepted.append((job, result))
            if not results:
                return accepted
        rows = (
            await db.execute(
                work_query()
                .where(
                    Dispatch.id.in_(results.keys()),
                    Dispatch.status == "claimed",
                    ActionRequest.status == "executing",
                )
                .order_by(Dispatch.id)
                .with_for_update(of=(Dispatch, ActionRequest))
            )
        ).all()
        now = await db.scalar(select(func.clock_timestamp()))
        for item, action, env in rows:
            job, result, latency = results[item.id]
            if job.environment_id != env.id or job.version != action.version:
                continue
            save_result(db, item, action, env, result, latency, now, settings)
            accepted.append((job, result))
            if action.status == "succeeded" and action.replay_of:
                await close_ancestors(db, action, now)
    return accepted


async def close_ancestors(db, action, now):
    parent = action.replay_of
    while parent:
        await db.execute(
            update(DeadLetterItem)
            .where(
                DeadLetterItem.environment_id == action.environment_id,
                DeadLetterItem.action_id == parent,
                DeadLetterItem.resolved_at.is_(None),
            )
            .values(resolved_at=now)
        )
        parent = await db.scalar(
            select(ActionRequest.replay_of).where(
                ActionRequest.environment_id == action.environment_id,
                ActionRequest.id == parent,
            )
        )


async def execute_job(client, job):
    start = monotonic()
    if job.cached_only and (not job.retry_until or datetime.now(UTC) >= job.retry_until):
        result = UNKNOWN
    else:
        if job.stream:
            # Approved and deferred stream refunds must reach the same receiver.
            secret = os.getenv("STREAM_RECEIVER_TOKEN")
            if not secret or job.target != TARGET:
                result = UNKNOWN
            else:
                async with httpx.AsyncClient(
                    base_url="http://stream-receiver:8000",
                    trust_env=False,
                    follow_redirects=False,
                    timeout=12,
                    headers={"X-Chaos-Token": secret},
                ) as receiver:
                    result = await send(receiver, job)
        else:
            result = await send(client, job) if job.target == TARGET else await deliver(job)
    return job, result, (monotonic() - start) * 1000


async def save_group(sessions, redis, settings, results):
    saved = await finish_many(sessions, results, settings)
    if redis is not None:
        await breaker_batch(
            redis,
            [
                (
                    job.environment_id,
                    urlsplit(job.target).hostname,
                    "failure" if result.code is None or result.code >= 500 else "success",
                    job.dispatch_id,
                )
                for job, result in saved
            ],
        )


class Window:
    """At most one completed group being persisted and limit outstanding calls."""

    def __init__(self):
        self.calls = set()
        self.saving = None

    async def flush(self):
        if self.saving is not None:
            task, self.saving = self.saving, None
            await task

    async def step(self, sessions, client, redis, settings, limit):
        if self.saving and self.saving.done():
            await self.flush()
        free = limit - len(self.calls)
        if free:
            jobs = await claim_many(sessions, redis, settings, free)
            self.calls.update(asyncio.create_task(execute_job(client, job)) for job in jobs)
        if not self.calls:
            await self.flush()
            return False
        # Keep slow HTTP calls in their slots and refill the ones that finished.
        # Only claims and HTTP can overlap the previous group's write.
        done, _ = await asyncio.wait(self.calls, timeout=0.05)
        if done:
            await self.flush()
            self.calls.difference_update(done)
            self.saving = asyncio.create_task(
                save_group(sessions, redis, settings, [task.result() for task in done])
            )
        return True

    async def close(self):
        for task in self.calls:
            task.cancel()
        await asyncio.gather(*self.calls, return_exceptions=True)
        await self.flush()


async def run_once(sessions, client, redis=None, settings=DEFAULTS, limit=1, *, window=None):
    if window is not None:
        return await window.step(sessions, client, redis, settings, limit)
    # One-shot callers must observe all the commits before returning.
    jobs = await claim_many(sessions, redis, settings, limit)
    if not jobs:
        return False
    current = Window()
    current.calls = {asyncio.create_task(execute_job(client, job)) for job in jobs}
    try:
        while current.calls:
            await current.step(sessions, client, redis, settings, len(current.calls))
        return True
    finally:
        await current.close()


async def consume(sessions, client, redis, settings, limit):
    window = Window() if limit > 1 and os.getenv("AG_WORKER_PIPELINE", "0") == "1" else None
    idle = 0.005
    try:
        while True:
            try:
                if await run_once(sessions, client, redis, settings, limit, window=window):
                    idle = 0.005
                else:
                    await asyncio.sleep(idle)
                    idle = min(0.1, idle * 2)
            except (SQLAlchemyError, RedisError, OSError, TimeoutError) as exc:
                logging.warning("Worker dependency unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(1)
    finally:
        if window:
            await window.close()


async def main():
    if configured():
        credential("AG_WEBHOOK_TOKEN")
    concurrency = int(os.getenv("AG_WORKER_CONCURRENCY", "1"))
    if not 1 <= concurrency <= 128:
        raise ValueError("AG_WORKER_CONCURRENCY must be between 1 and 128")
    if os.getenv("AG_WORKER_PIPELINE", "0") not in {"0", "1"}:
        raise ValueError("AG_WORKER_PIPELINE must be 0 or 1")
    engine = make_engine()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings.load()
    try:
        async with (
            Redis(
                host=os.getenv("REDIS_HOST", "127.0.0.1"),
                port=int(os.getenv("REDIS_PORT", "56379")),
                socket_timeout=2,
                socket_connect_timeout=2,
            ) as redis,
            httpx.AsyncClient(
                base_url=CHAOS_ORIGIN,
                headers={"X-Chaos-Token": os.environ["CHAOS_TOKEN"]},
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(
                    max_connections=concurrency + 2, max_keepalive_connections=concurrency + 2
                ),
                timeout=15,
            ) as client,
            aiohttp.ClientSession(
                base_url=CHAOS_ORIGIN,
                headers={"X-Chaos-Token": os.environ["CHAOS_TOKEN"]},
                # Retire idle sockets before the simulator closes them at five seconds.
                connector=aiohttp.TCPConnector(limit=concurrency, keepalive_timeout=2),
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as upstream,
            asyncio.TaskGroup() as group,
        ):
            group.create_task(maintenance(sessions, redis, client))
            group.create_task(consume(sessions, upstream, redis, settings, concurrency))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    if sys.platform == "linux":
        import uvloop

        uvloop.run(main())
    else:
        asyncio.run(main())
