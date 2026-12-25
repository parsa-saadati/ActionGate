import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from dotenv import dotenv_values
from redis.asyncio import Redis
from sqlalchemy import select, update

from app.core.circuits import HOST, breaker, breaker_batch, keys
from app.core.sandbox import Sandbox
from app.engine.idempotency import Decision, admit
from app.engine.retry import TARGET, UNKNOWN, Result, Settings, next_time
from app.engine.review import review
from app.models import ActionRequest, Agent, ApprovalTask, Dispatch, ExecutionAttempt
from app.seed import AGENTS, ENVIRONMENT, POLICIES
from app.worker import claim, finish


async def test_revoke_cannot_erase_an_uncertain_retry(sessions):
    demo = Sandbox(enabled=True)
    async with sessions.begin() as db:
        issued = await demo.create(db)
        uid = issued.visitor.environment_id
        agent = await db.scalar(select(Agent.id).where(Agent.environment_id == uid))
        admission = await admit(
            db,
            environment_id=uid,
            agent_id=agent,
            header_key="lost",
            request={
                "method": "POST",
                "target_url": TARGET,
                "body": {"amount": 80, "currency": "USD"},
                "idempotency_key": "lost",
            },
            decision=Decision("ALLOW"),
        )
    job = await claim(sessions)
    assert await finish(sessions, job, UNKNOWN, 1)
    async with sessions.begin() as db:
        await demo.revoke(db, issued.token)
        assert not await demo.purge(db, uid)
        assert (await db.get(ActionRequest, admission.action.id)).status == "outcome_unknown"
    assert await claim(sessions) is None


async def test_concurrent_approval_and_rejection_have_one_winner(sessions):
    async with sessions.begin() as db:
        admission = await admit(
            db,
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            header_key="review",
            request={
                "method": "POST",
                "target_url": TARGET,
                "body": {"amount": 150, "currency": "USD"},
                "idempotency_key": "review",
            },
            decision=Decision("REQUIRE_APPROVAL", POLICIES[0], 1, 60),
        )
        task = await db.scalar(select(ApprovalTask.id))

    async def decide(approve):
        async with sessions.begin() as db:
            return await review(db, ENVIRONMENT, task, "operator", approve, None)

    results = await asyncio.gather(decide(True), decide(False))
    assert results.count(None) == 1
    async with sessions() as db:
        approved = (await db.get(ApprovalTask, task)).status == "approved"
        action = await db.get(ActionRequest, admission.action.id)
        assert action.status == ("queued" if approved else "rejected") and action.version == 2
        assert len((await db.scalars(select(Dispatch))).all()) == int(approved)


async def test_circuit_half_open_one_probe_and_rolling_window():
    port = (
        os.getenv("REDIS_PORT")
        or dotenv_values(Path(__file__).resolve().parents[2] / ".env").get("REDIS_PORT")
        or 56379
    )
    env, other = uuid4(), uuid4()
    async with Redis(host="127.0.0.1", port=int(port)) as redis:
        state, errors = keys(env)
        try:
            await redis.zadd(errors, {"old": 1})
            for i in range(4):
                await breaker(redis, env, "failure", f"failure{i}")
            assert (await breaker(redis, env, "read"))["state"] == "closed"
            await breaker(redis, env, "failure", "fifth")
            assert 29000 < await breaker(redis, env, "acquire", "blocked") <= 30000
            assert await breaker(redis, other, "acquire", "other") == 0
            await redis.hset(state, "until", "1")
            assert (await breaker(redis, env, "read"))["state"] == "half_open"
            waits = await asyncio.gather(*(breaker(redis, env, "acquire", i) for i in range(12)))
            assert waits.count(0) == 1
            await breaker(redis, env, "success", "obsolete")
            assert (await breaker(redis, env, "read"))["state"] == "half_open"
            await breaker(redis, env, "failure", waits.index(0))
            assert (await breaker(redis, env, "read"))["state"] == "open"
            await redis.hset(state, "until", "1")
            batch = [(env, HOST, "acquire", f"job{i}") for i in range(5)]
            assert await breaker_batch(redis, batch) == [0, 1000, 1000, 1000, 1000]
            assert all(await breaker_batch(redis, batch))
            other_success = [(env, HOST, "success", "old"), (env, HOST, "success", "late")]
            await breaker_batch(redis, other_success)
            assert (await breaker(redis, env, "read"))["state"] == "half_open"
            await breaker_batch(redis, [*other_success, (env, HOST, "success", "job0")])
            assert await breaker_batch(redis, batch) == [0] * 5
            result = await breaker(redis, env, "read")
            assert result["state"] == "closed" and result["failures"] == 0
        finally:
            await redis.delete(*keys(env), *keys(other))


def test_jitter_budget_and_retention(monkeypatch):
    now = datetime.now(UTC)
    settings = Settings(attempts=6, base_ms=500, cap_ms=1200)
    monkeypatch.setattr("app.engine.retry.random.uniform", lambda low, high: high)
    confirmed = Result("dlq", "retryable_failure", 503)
    assert [next_time(settings, now, i, confirmed, None, None) - now for i in range(1, 5)] == [
        timedelta(milliseconds=n) for n in (500, 1000, 1200, 1200)
    ]
    assert next_time(settings, now, 6, confirmed, None, None) is None
    assert next_time(settings, now, 1, UNKNOWN, None, None) is None
    assert next_time(settings, now, 1, UNKNOWN, now + timedelta(milliseconds=500), None) is None
    monkeypatch.setattr("app.engine.retry.random.uniform", lambda low, high: low)
    assert next_time(settings, now, 1, confirmed, None, None) == now
    assert next_time(
        settings, now, 1, Result("dlq", "retryable_failure", 429, retry_after=10), None, None
    ) == now + timedelta(seconds=10)


@pytest.mark.parametrize("expired", [True, False])
async def test_lost_worker_rechecks_retention_and_stable_key(sessions, expired):
    settings = Settings(hosted_retention=100, base_ms=1)
    async with sessions.begin() as db:
        initial = await admit(
            db,
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            request={
                "method": "POST",
                "target_url": TARGET,
                "body": {"amount": 80, "currency": "USD"},
                "idempotency_key": "example",
            },
            header_key="example",
            decision=Decision("ALLOW"),
        )
    job = await claim(sessions, settings=settings)
    async with sessions.begin() as db:
        await db.execute(
            update(Dispatch).values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert await claim(sessions, settings=settings) is None
    async with sessions.begin() as db:
        action = await db.get(ActionRequest, initial.action.id)
        assert action.status == "queued"
        retry = await db.scalar(select(Dispatch).where(Dispatch.status == "ready"))
        attempt = await db.scalar(select(ExecutionAttempt))
        assert retry.not_before == attempt.next_retry_at and retry.attempt_number == 2
        if expired:
            action.retry_until = datetime.now(UTC) - timedelta(seconds=1)
    second = await claim(sessions, settings=settings)
    if expired:
        assert second is None
    else:
        assert (
            second.upstream_key == job.upstream_key
            and second.body == job.body
            and second.cached_only
        )
        assert await finish(
            sessions, second, Result("succeeded", "success", 200, {"refunded": 80}), 1, settings
        )
    async with sessions() as db:
        result = await db.get(ActionRequest, initial.action.id)
        assert result.status == ("outcome_unknown" if expired else "succeeded")
        attempts = (
            await db.scalars(select(ExecutionAttempt).order_by(ExecutionAttempt.attempt_number))
        ).all()
        assert len(attempts) == (1 if expired else 2)
        assert result.first_sent_at == attempts[0].started_at
