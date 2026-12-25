import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from dotenv import dotenv_values
from redis.asyncio import Redis
from sqlalchemy import func, select, update

from app.core.access import RateLimited, Scope
from app.core.sandbox import Sandbox, check_origin
from app.core.security import CHAOS_ORIGIN
from app.engine.idempotency import Decision, admit
from app.models import ActionRequest, Agent, ApprovalTask, Dispatch, Policy, Session
from app.seed import ENVIRONMENT


async def test_expiry_and_isolation(sessions):
    now = datetime.now(UTC)
    demo = Sandbox(enabled=True, lifetime=timedelta(minutes=10), clock=lambda: now)
    async with sessions.begin() as db:
        first = await demo.create(db)
        now += timedelta(minutes=5)
        second = await demo.create(db)
        assert first.visitor != second.visitor
        assert first.token not in repr(first)
        assert first.token not in str(first.visitor.public())
        assert "HttpOnly; Secure; SameSite=Lax" in first.cookie()
        for item in [first, second]:
            uid = item.visitor.environment_id
            agent = await db.scalar(select(Agent).where(Agent.environment_id == uid))
            assert agent.allowed_targets == [CHAOS_ORIGIN]
            policies = (await db.scalars(select(Policy).where(Policy.environment_id == uid))).all()
            assert len(policies) == 3
            policy = next(p for p in policies if p.rule["effect"] == "REQUIRE_APPROVAL")
            for key, decision in [
                ("pay", Decision("ALLOW")),
                ("review", Decision("REQUIRE_APPROVAL", policy.id, 1, 60)),
            ]:
                result = await admit(
                    db,
                    environment_id=uid,
                    agent_id=agent.id,
                    header_key=key,
                    decision=decision,
                    request={
                        "target_url": CHAOS_ORIGIN + "/api/refunds",
                        "method": "POST",
                        "body": {"amount": 80},
                        "idempotency_key": key,
                    },
                )
                assert result.created

    now += timedelta(minutes=5)
    async with sessions.begin() as db:
        with pytest.raises(PermissionError, match="session_expired"):
            await demo.resolve(db, first.token)
        uid = first.visitor.environment_id
        assert await demo.expire(db) == [uid]
        assert await demo.expire(db) == []
        assert (
            await db.scalar(select(ApprovalTask.status).where(ApprovalTask.environment_id == uid))
            == "expired"
        )
        assert (
            await db.scalar(select(Dispatch.status).where(Dispatch.environment_id == uid))
            == "cancelled"
        )
        assert await demo.purge(db, uid)
        assert not await demo.purge(db, second.visitor.environment_id)
        assert not await demo.purge(db, ENVIRONMENT)
        assert await demo.resolve(db, second.token) == second.visitor
        assert await db.scalar(select(func.count()).select_from(ActionRequest)) == 2
        assert await db.scalar(select(func.count()).select_from(Session)) == 1


async def test_no_cleanup_during_execution(sessions):
    demo = Sandbox(enabled=True)
    async with sessions.begin() as db:
        item = await demo.create(db)
        uid = item.visitor.environment_id
        agent = await db.scalar(select(Agent).where(Agent.environment_id == uid))
        await admit(
            db,
            environment_id=uid,
            agent_id=agent.id,
            header_key="one",
            decision=Decision("ALLOW"),
            request={
                "target_url": CHAOS_ORIGIN + "/api/refunds",
                "method": "POST",
                "body": {},
                "idempotency_key": "one",
            },
        )
        await db.execute(update(ActionRequest).values(status="executing", version=2))
        await demo.revoke(db, item.token)
        with pytest.raises(PermissionError):
            await demo.resolve(db, item.token)
        assert not await demo.purge(db, uid)
        await db.execute(update(ActionRequest).values(status="outcome_unknown", version=3))
        assert not await demo.purge(db, uid)


async def test_disabled_and_invalid(sessions):
    async with sessions.begin() as db:
        with pytest.raises(PermissionError):
            await Sandbox().create(db)
        with pytest.raises(PermissionError):
            await Sandbox(enabled=True).resolve(db, "missing")
    with pytest.raises(PermissionError):
        check_origin("https://other.invalid", "https://console.example")


async def test_session_creation_and_usage_quotas(sessions):
    demo = Sandbox(enabled=True, max_rpm=1)
    source = uuid4().hex
    origin = "https://console.example"
    key = uuid5(NAMESPACE_URL, "actiongate:sandbox-creation:" + source)
    keys = [f"ag:{{{key}}}:rpm"]
    port = (
        os.getenv("REDIS_PORT")
        or dotenv_values(Path(__file__).resolve().parents[2] / ".env").get("REDIS_PORT")
        or 56379
    )
    async with Redis(host="127.0.0.1", port=int(port)) as redis, sessions.begin() as db:
        args = dict(source=source, origin=origin, expected_origin=origin, creations_per_minute=1)
        try:
            issued = await demo.issue(db, redis, **args)
            keys.append(f"ag:{{{issued.visitor.environment_id}}}:rpm")
            with pytest.raises(RateLimited):
                await demo.issue(db, redis, **args)
            scope = await demo.access(db, redis, issued.token)
            assert scope.management() == issued.visitor.environment_id
            with pytest.raises(RateLimited):
                await demo.access(db, redis, issued.token)
            with pytest.raises(PermissionError):
                Scope(scope.environment_id, uuid4()).management()
        finally:
            await redis.delete(*keys)
