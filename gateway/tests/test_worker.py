import asyncio
from datetime import UTC, datetime, timedelta

import aiohttp
import httpx
import pytest
from sqlalchemy import select, update

from app.core.security import CHAOS_ORIGIN
from app.engine.idempotency import Decision, admit
from app.models import ActionRequest, Agent, AuditEvent, Dispatch, Environment, ExecutionAttempt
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


async def test_dropped_http_reply_never_reissues_post(sessions, queued, caplog):
    calls = []

    async def disconnect(reader, writer):
        calls.append(await reader.readuntil(b"\r\n\r\n"))
        writer.close()
        await writer.wait_closed()

    async with await asyncio.start_server(disconnect, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession(base_url=f"http://127.0.0.1:{port}") as client:
            assert await run_once(sessions, client)
            assert not await run_once(sessions, client)
    assert len(calls) == 1 and calls[0].startswith(b"POST /api/refunds ")
    assert "Refund transport uncertain" in caplog.text
    assert str(queued.upstream_key) not in caplog.text
    async with sessions() as db:
        assert (await db.get(ActionRequest, queued.id)).status == "outcome_unknown"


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


@pytest.mark.parametrize("issue", ["revoked", "expired", "changed", "stale"])
async def test_first_group_rechecks_permissions(sessions, queued, issue):
    if issue == "expired":
        async with sessions.begin() as db:
            await db.execute(update(Environment).values(status="revoked"))
    elif issue == "stale":
        async with sessions.begin() as db:
            await db.execute(update(Dispatch).values(queued_version=9))
    else:
        async with sessions.begin() as db:
            values = {"is_active": False} if issue == "revoked" else {"allowed_targets": []}
            await db.execute(update(Agent).where(Agent.id == AGENTS[0]).values(**values))
    assert await claim_many(sessions, None, DEFAULTS, 48) == []
    async with sessions() as db:
        assert await db.scalar(select(Dispatch.status)) == "cancelled"
        assert not await db.scalar(select(ExecutionAttempt))


async def test_first_group_skips_access_edit_in_progress(sessions, queued):
    async with sessions.begin() as editor:
        await editor.execute(update(Agent).where(Agent.id == AGENTS[0]).values(is_active=False))
        assert await asyncio.wait_for(claim_many(sessions, None, DEFAULTS, 48), 2) == []
    assert await claim_many(sessions, None, DEFAULTS, 48) == []


async def test_pipeline_refills_while_a_sibling_is_slow(monkeypatch):
    from app import worker

    available = list(range(4))
    completed = []
    running = set()
    first = asyncio.Event()
    release = asyncio.Event()
    saving = asyncio.Event()
    flush = asyncio.Event()

    async def claim_jobs(sessions, redis, settings, limit):
        assert len(running) + limit <= 2
        jobs = available[:limit]
        del available[:limit]
        return jobs

    async def send(client, job):
        running.add(job)
        try:
            if job == 0:
                first.set()
                await release.wait()
            return job, None, 0
        finally:
            running.remove(job)

    async def save(sessions, redis, settings, results):
        saving.set()
        await flush.wait()
        completed.extend(r[0] for r in results)

    monkeypatch.setattr(worker, "claim_many", claim_jobs)
    monkeypatch.setattr(worker, "execute_job", send)
    monkeypatch.setattr(worker, "save_group", save)
    window = worker.Window()

    async def advance():
        return await worker.run_once(None, None, limit=2, window=window)

    try:
        assert await advance()
        await asyncio.wait_for(first.wait(), 1)
        await asyncio.wait_for(saving.wait(), 1)
        assert len(window.calls) == 1 and not completed
        next_group = asyncio.create_task(advance())
        await asyncio.sleep(0)
        assert available == [3]
        flush.set()
        assert await asyncio.wait_for(next_group, 1)
        assert 1 in completed and 0 not in completed
        release.set()
        while await asyncio.wait_for(advance(), 1):
            pass
        assert sorted(completed) == [0, 1, 2, 3]
    finally:
        flush.set()
        release.set()
        await window.close()
