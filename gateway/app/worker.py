"""Durable dispatch and recovery. No database lock is held during a refund."""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from time import monotonic
from urllib.parse import urlsplit

import httpx
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.circuits import breaker
from app.core.security import CHAOS_ORIGIN
from app.core.webhook import configured, credential
from app.db import make_engine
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
from app.seed import ENVIRONMENT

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


async def eligible(db, action, env, now):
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
    agent = await db.scalar(
        select(Agent)
        .where(Agent.id == action.agent_id, Agent.environment_id == env.id, Agent.is_active)
        .with_for_update(read=True)
    )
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


async def claim(sessions, redis=None, settings=DEFAULTS) -> Job | None:
    async with sessions.begin() as db:
        row = (
            await db.execute(
                work_query()
                .where(
                    or_(
                        and_(
                            Dispatch.status == "ready",
                            Dispatch.not_before <= func.now(),
                            or_(Dispatch.lease_until.is_(None), Dispatch.lease_until <= func.now()),
                        ),
                        and_(Dispatch.status == "claimed", Dispatch.lease_until <= func.now()),
                    )
                )
                .order_by(Dispatch.not_before, Dispatch.id)
                .limit(1)
                .with_for_update(skip_locked=True, of=(Dispatch, ActionRequest))
            )
        ).one_or_none()
        if not row:
            return None
        item, action, env = row
        # Avoid waiting on expiry/revocation while holding a dispatch lock.
        if not await db.scalar(
            select(Environment.id)
            .where(Environment.id == env.id)
            .with_for_update(read=True, skip_locked=True)
        ):
            return None
        await db.refresh(env)
        now = await db.scalar(select(func.clock_timestamp()))
        if item.status == "claimed":
            if action.status == "executing" and action.version == item.queued_version + 1:
                started = item.started_at or action.first_sent_at
                save_result(
                    db, *row, UNKNOWN, (now - started).total_seconds() * 1000, now, settings
                )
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
        allowed = await eligible(db, action, env, now)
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
        if redis is not None:
            wait = await breaker(
                redis,
                env.id,
                "acquire",
                item.id,
                host=urlsplit(action.request["target_url"]).hostname,
            )
            if wait:
                # Defer checks briefly so a manual reset wakes work promptly.
                # Preserve the retry's original not_before and attempt number.
                item.lease_until = now + timedelta(milliseconds=min(1000, wait))
                return None
        now = await db.scalar(select(func.clock_timestamp()))
        if not active(env, now):
            return None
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
        )


async def finish(sessions, job: Job, result: Result, latency_ms: float, settings=DEFAULTS):
    async with sessions.begin() as db:
        await db.scalar(
            select(Environment.id)
            .where(Environment.id == job.environment_id)
            .with_for_update(read=True)
        )
        row = (
            await db.execute(
                work_query()
                .where(
                    Dispatch.id == job.dispatch_id,
                    Dispatch.environment_id == job.environment_id,
                    Dispatch.status == "claimed",
                    ActionRequest.status == "executing",
                    ActionRequest.version == job.version,
                )
                .with_for_update(of=(Dispatch, ActionRequest))
            )
        ).one_or_none()
        if not row:
            return False
        now = await db.scalar(select(func.clock_timestamp()))
        save_result(db, *row, result, latency_ms, now, settings)
        action = row[1]
        parent = action.replay_of if action.status == "succeeded" else None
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
        return True


async def run_once(sessions, client, redis=None, settings=DEFAULTS) -> bool:
    job = await claim(sessions, redis, settings)
    if not job:
        return False
    start = monotonic()
    if job.cached_only and (not job.retry_until or datetime.now(UTC) >= job.retry_until):
        result = UNKNOWN
    else:
        result = await send(client, job) if job.target == TARGET else await deliver(job)
    elapsed = (monotonic() - start) * 1000
    if await finish(sessions, job, result, elapsed, settings) and redis is not None:
        failure = result.code is None or result.code >= 500
        await breaker(
            redis,
            job.environment_id,
            "failure" if failure else "success",
            job.dispatch_id,
            host=urlsplit(job.target).hostname,
        )
    return True


async def consume(sessions, client, redis, settings):
    while True:
        try:
            if not await run_once(sessions, client, redis, settings):
                await asyncio.sleep(0.1)
        except (SQLAlchemyError, RedisError, OSError, TimeoutError) as exc:
            logging.warning("Worker dependency unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(1)


async def main():
    if configured():
        credential("AG_WEBHOOK_TOKEN")
    concurrency = int(os.getenv("AG_WORKER_CONCURRENCY", "1"))
    if not 1 <= concurrency <= 12:
        raise ValueError("AG_WORKER_CONCURRENCY must be between 1 and 12")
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
                timeout=15,
            ) as client,
            asyncio.TaskGroup() as group,
        ):
            group.create_task(maintenance(sessions, redis, client))
            for _ in range(concurrency):
                group.create_task(consume(sessions, client, redis, settings))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
