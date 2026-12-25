import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.core.security import CHAOS_ORIGIN
from app.engine.idempotency import Decision, admit
from app.models import ActionRequest, Agent, AuditEvent, Dispatch, ExecutionAttempt
from app.seed import AGENTS, ENVIRONMENT
from app.worker import DEFAULTS, Result, claim, claim_many, finish, finish_many, run_once


@pytest.fixture
async def queued(sessions):
    async with sessions.begin() as db:
        result = await admit(
            db,
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            header_key="client-key",
            request={
                "method": "POST",
                "target_url": CHAOS_ORIGIN + "/api/refunds",
                "idempotency_key": "client-key",
                "body": {"amount": 80, "currency": "USD"},
            },
            decision=Decision("ALLOW"),
        )
        return result.action


async def test_workers_share_one_dispatch(sessions, queued):
    sent = []

    async def refund(request):
        sent.append(request)
        return httpx.Response(200, json={"refunded": 80})

    async with httpx.AsyncClient(
        base_url=CHAOS_ORIGIN, transport=httpx.MockTransport(refund)
    ) as client:
        results = await asyncio.gather(*(run_once(sessions, client) for _ in range(5)))
    assert results.count(True) == len(sent) == 1
    assert sent[0].headers["Idempotency-Key"] == str(queued.upstream_key)
    assert sent[0].headers["X-Chaos-Environment"] == str(ENVIRONMENT)
    assert "X-Agent-Id" not in sent[0].headers
    async with sessions() as db:
        events = await db.scalars(select(AuditEvent).order_by(AuditEvent.version))
        assert [(e.version, e.summary["status"]) for e in events] == [
            (1, "queued"),
            (2, "executing"),
            (3, "succeeded"),
        ]
        assert (await db.scalars(select(ExecutionAttempt))).one().outcome == "success"
        assert (await db.scalars(select(Dispatch))).one().status == "done"


async def test_expired_lease_does_not_send_again_or_accept_late_result(sessions, queued):
    job = await claim(sessions)
    assert job and await claim(sessions) is None
    async with sessions.begin() as db:
        await db.execute(
            update(Dispatch).values(lease_until=datetime.now(UTC) - timedelta(seconds=30))
        )
    assert await claim(sessions) is None
    await finish(sessions, job, Result("succeeded", "success", 200, {"refunded": 80}), 1)
    assert await claim(sessions) is None
    async with sessions() as db:
        action = await db.get(ActionRequest, queued.id)
        assert action.status == "outcome_unknown" and action.completed_at is None
        assert (await db.scalars(select(ExecutionAttempt))).one().outcome == "uncertain"
        assert (await db.scalars(select(Dispatch))).one().status == "done"


@pytest.mark.parametrize("reason", ["revoked", "removed_target", "stale_version"])
async def test_invalid_work_cannot_reach_the_simulator(sessions, queued, reason):
    async with sessions.begin() as db:
        if reason == "stale_version":
            await db.execute(update(Dispatch).values(queued_version=9))
        else:
            changes = {"is_active": False} if reason == "revoked" else {"allowed_targets": []}
            await db.execute(update(Agent).where(Agent.id == AGENTS[0]).values(**changes))
    assert await claim(sessions) is None
    async with sessions() as db:
        assert (await db.scalars(select(Dispatch))).one().status == "cancelled"
        assert not await db.scalar(select(ExecutionAttempt))
        action = await db.get(ActionRequest, queued.id)
        assert action.status == ("queued" if reason == "stale_version" else "expired")


async def test_bulk_completion_fences_stale_results(sessions, queued):
    async with sessions.begin() as db:
        for i in range(3):
            key = f"more-{i}"
            await admit(
                db,
                environment_id=ENVIRONMENT,
                agent_id=AGENTS[0],
                header_key=key,
                request=queued.request | {"idempotency_key": key},
                decision=Decision("ALLOW"),
            )
    jobs = await claim_many(sessions, None, DEFAULTS, 4)
    assert len(jobs) == 4
    success = Result("succeeded", "success", 200, {"refunded": 80})
    assert await finish(sessions, jobs[0], success, 1)
    results = [(job, success, 3) for job in jobs[:3]]
    results.append((jobs[3], Result("failed_fast", "permanent_failure", 400), 2))
    saved = await finish_many(sessions, results, DEFAULTS)
    assert {job.dispatch_id for job, _ in saved} == {j.dispatch_id for j in jobs[1:]}
    assert not await finish_many(sessions, results, DEFAULTS)
    async with sessions() as db:
        rows = (await db.scalars(select(ActionRequest))).all()
        assert (
            sum(r.status == "succeeded" and r.response_body == {"refunded": 80} for r in rows) == 3
        )
        assert sum(r.status == "failed_fast" for r in rows) == 1
        assert len((await db.scalars(select(ExecutionAttempt))).all()) == 4
        assert len((await db.scalars(select(AuditEvent))).all()) == 12
