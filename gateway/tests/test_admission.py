import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.core.access import Scope
from app.engine.idempotency import Decision, admit, fingerprint
from app.models import (
    ActionRequest,
    Agent,
    ApprovalTask,
    AuditEvent,
    Dispatch,
    Environment,
    ExecutionAttempt,
)
from app.seed import AGENTS, ENVIRONMENT, POLICIES

FIXTURES = Path(__file__).resolve().parents[2] / "contracts" / "fixtures"
CASES = {s["name"]: s for s in json.loads((FIXTURES / "scenarios.json").read_text())["scenarios"]}
REQUEST = CASES["allowed"]["request"]
ALLOW = Decision("ALLOW")
REVIEW = Decision("REQUIRE_APPROVAL", POLICIES[0], 1, 60)


def args(request=REQUEST, decision=ALLOW, **changes):
    return (
        dict(
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            request=request,
            header_key=request.get("idempotency_key"),
            decision=decision,
        )
        | changes
    )


async def submit(sessions, **kwargs):
    async with sessions.begin() as session:
        return await admit(session, **args(**kwargs))


async def counts(sessions):
    async with sessions() as session:
        tables = (ActionRequest, ApprovalTask, Dispatch, AuditEvent)
        query = select(*(select(func.count()).select_from(t).scalar_subquery() for t in tables))
        return (await session.execute(query)).one()


def test_canonical_full_request():
    vector = json.loads((FIXTURES / "signing.json").read_text())
    original = json.loads(vector["raw_body"])
    assert fingerprint(original) == vector["payload_sha256"]
    equivalent = dict(reversed(original.items())) | {"headers": {}}
    equivalent["body"] = {"currency": "USD", "amount": 150.0}
    assert fingerprint(equivalent) == fingerprint(original)


async def test_competing_payloads_have_one_winner(sessions):
    competing = REQUEST | {"body": {"amount": 150, "currency": "USD"}}
    results = await asyncio.gather(
        submit(sessions), submit(sessions, request=competing, decision=REVIEW)
    )
    winner, other = sorted(results, key=lambda r: r.status_code)
    assert winner.status_code == 202
    assert other.action.id == winner.action.id
    assert (other.status_code, other.code) == (409, "payload_mismatch")
    if winner.action.policy_decision == "ALLOW":
        assert await counts(sessions) == (1, 0, 1, 1)
    else:
        assert await counts(sessions) == (1, 1, 0, 1)


@pytest.mark.parametrize(
    ("case", "decision", "expected"),
    [("allowed", ALLOW, (1, 0, 1, 1)), ("approved", REVIEW, (1, 1, 0, 1))],
)
async def test_five_concurrent_connections(sessions, case, decision, expected):
    barrier = asyncio.Barrier(5)

    async def race():
        async with sessions.begin() as session:
            await session.connection()
            await barrier.wait()
            return await admit(session, **args(CASES[case]["request"], decision))

    async with asyncio.timeout(15):
        results = await asyncio.gather(*(race() for _ in range(5)))
    assert sorted(result.status_code for result in results) == [202, 409, 409, 409, 409]
    assert len({result.action.id for result in results}) == 1
    assert [r.code for r in results if not r.created] == ["in_flight"] * 4
    assert await counts(sessions) == expected
    if decision == REVIEW:
        async with sessions() as session:
            task = (await session.scalars(select(ApprovalTask))).one()
            assert task.expires_at - results[0].action.created_at == timedelta(hours=1)


@pytest.mark.parametrize(
    "change",
    [
        {"method": "PUT"},
        {"target_url": "https://example.invalid/refunds"},
        {"body": {"amount": 81}},
        {"headers": {"x-currency": "usd"}},
    ],
)
async def test_same_key_different_request(sessions, change):
    original = await submit(sessions)
    result = await submit(sessions, request=REQUEST | change)
    assert (result.status_code, result.code) == (409, "payload_mismatch")
    assert result.action.id == original.action.id
    assert await counts(sessions) == (1, 0, 1, 1)


async def test_missing_and_different_key(sessions):
    for header_key in (None, "other"):
        with pytest.raises(ValueError):
            await submit(sessions, header_key=header_key)
    with pytest.raises(ValueError):
        await submit(sessions, request={k: v for k, v in REQUEST.items() if k != "idempotency_key"})
    assert await counts(sessions) == (0, 0, 0, 0)


async def test_keyless_get_is_not_reserved(sessions):
    req = {"target_url": REQUEST["target_url"], "method": "GET", "body": {}}
    first = await submit(sessions, request=req)
    second = await submit(sessions, request=req)
    assert first.action.id != second.action.id
    assert await counts(sessions) == (2, 0, 2, 2)


async def test_denial_is_stable_across_decision_change(sessions):
    denied = await submit(sessions, decision=Decision("DENY"))
    repeated = await submit(sessions)
    assert denied.created and not repeated.created
    for result in (denied, repeated):
        assert (result.status_code, result.code) == (403, "policy_denied")
        assert result.action.status == "rejected"
    assert await counts(sessions) == (1, 0, 0, 1)


async def test_rollback_releases_key_and_all_side_effects(sessions):
    with pytest.raises(RuntimeError, match="abort"):
        async with sessions.begin() as session:
            await admit(session, **args(decision=REVIEW))
            raise RuntimeError("abort")
    assert await counts(sessions) == (0, 0, 0, 0)
    assert (await submit(sessions)).created


async def test_agent_and_environment_boundaries(sessions):
    env_id, agent_id = uuid4(), uuid4()
    async with sessions.begin() as session:
        session.add(
            Environment(
                id=env_id,
                kind="sandbox",
                max_rpm=10,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await session.flush()
        session.add(
            Agent(
                id=agent_id,
                environment_id=env_id,
                name="other",
                max_rpm=10,
                key_ref="test",
                allowed_targets=[],
            )
        )
    first = await submit(sessions)
    second = await submit(sessions, agent_id=AGENTS[1])
    other = await submit(sessions, environment_id=env_id, agent_id=agent_id)
    assert len({r.action.upstream_key for r in (first, second, other)}) == 3
    async with sessions() as db:
        assert (await Scope(ENVIRONMENT).get_action(db, first.action.id)).id == first.action.id
        for scope in (Scope(env_id), Scope(ENVIRONMENT, AGENTS[1])):
            with pytest.raises(LookupError):
                await scope.get_action(db, first.action.id)
    with pytest.raises(PermissionError):
        await submit(sessions, environment_id=env_id)
    with pytest.raises(IntegrityError):
        await submit(
            sessions,
            environment_id=env_id,
            agent_id=agent_id,
            request=REQUEST | {"idempotency_key": "new"},
            decision=REVIEW,
        )
    with pytest.raises(IntegrityError):
        async with sessions.begin() as session:
            session.add(
                Dispatch(
                    environment_id=env_id,
                    action_id=first.action.id,
                    queued_version=2,
                    attempt_number=1,
                    not_before=datetime.now(UTC),
                )
            )
    assert await counts(sessions) == (3, 0, 3, 3)


async def test_inactive_agent_and_expired_environment(sessions):
    async with sessions.begin() as session:
        await session.execute(update(Agent).where(Agent.id == AGENTS[0]).values(is_active=False))
    with pytest.raises(PermissionError):
        await submit(sessions)
    async with sessions.begin() as session:
        await session.execute(
            update(Environment).values(
                kind="sandbox", expires_at=datetime.now(UTC) - timedelta(minutes=1)
            )
        )
    with pytest.raises(PermissionError):
        await submit(sessions, agent_id=AGENTS[1])
    assert await counts(sessions) == (0, 0, 0, 0)


@pytest.mark.parametrize("final", ["succeeded", "outcome_unknown"])
async def test_result_survives_reconnection(engine, sessions, final):
    admitted = await submit(sessions)
    action = admitted.action
    async with sessions.begin() as session:
        change = update(ActionRequest).where(ActionRequest.id == action.id)
        await session.execute(change.values(status="executing", version=2))
        finished = final == "succeeded"
        session.add(
            ExecutionAttempt(
                action_id=action.id,
                environment_id=ENVIRONMENT,
                attempt_number=1,
                started_at=datetime.now(UTC),
                latency_ms=87,
                outcome="success" if finished else "uncertain",
            )
        )
        await session.execute(
            change.values(
                status=final,
                version=3,
                completed_at=func.now() if finished else None,
                response_body={"refunded": 80} if finished else None,
                response_status_code=200 if finished else None,
            )
        )
    await engine.dispose()
    result = await submit(sessions)
    assert result.action.id == action.id and result.action.status == final
    assert not result.created
    if finished:
        assert result.status_code == 200 and result.action.response_body == {"refunded": 80}
        assert result.headers == {"X-ActionGate-Deduplicated": "true"}
        assert [a.attempt_number for a in result.attempts] == [1]
    else:
        assert (result.status_code, result.code) == (409, "outcome_unknown")
        assert result.headers == {}
    assert await counts(sessions) == (1, 0, 1, 3)
    async with sessions() as session:
        events = await session.scalars(select(AuditEvent).order_by(AuditEvent.version))
        assert [e.summary for e in events] == [
            {"status": status} for status in ("queued", "executing", final)
        ]
