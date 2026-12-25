import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from alembic import command
from conftest import migrate
from jsonschema import Draft202012Validator
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import delete, func, inspect, select, update
from sqlalchemy.exc import IntegrityError

from app.engine.idempotency import Decision, admit
from app.events import channel, publish
from app.models import (
    ActionRequest,
    Agent,
    ApprovalTask,
    AuditEvent,
    Base,
    Dispatch,
    Environment,
    EventOutbox,
    Policy,
)
from app.seed import AGENTS, ENVIRONMENT, POLICIES, seed

SPEC = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "contracts/openapi.yaml").read_text(encoding="utf-8")
)


async def test_migration_round_trip_in_temporary_schema(engine):
    async with engine.begin() as conn:
        assert (await conn.scalar(select(func.current_schema()))).startswith("ag_test_")
        await conn.run_sync(migrate, command.downgrade, "base")
        assert await conn.run_sync(lambda c: inspect(c).get_table_names()) == ["alembic_version"]
        await conn.run_sync(migrate, command.upgrade, "head")
        tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
        assert set(tables) == set(Base.metadata.tables) | {"alembic_version"}
        await conn.run_sync(migrate, command.check)


async def test_seed_is_repeatable_and_rules_match_contract(engine):
    async with engine.begin() as conn:
        await seed(conn)
        assert await conn.scalar(select(func.count()).select_from(Agent)) == 2
        rules = (await conn.scalars(select(Policy.rule))).all()
        assert len(rules) == 3
        validator = Draft202012Validator(SPEC).evolve(
            schema=SPEC["components"]["schemas"]["PolicyInput"]
        )
        for rule in rules:
            validator.validate(rule)


@pytest.fixture
async def action(sessions):
    async with sessions.begin() as session:
        result = await admit(
            session,
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            request={
                "method": "POST",
                "target_url": "http://chaos-upstream:8000/api/refunds",
                "body": {"amount": 150},
                "idempotency_key": "example",
            },
            header_key="example",
            decision=Decision("REQUIRE_APPROVAL", POLICIES[0], 1, 60),
        )
        return result.action


async def test_history_and_request_identity_are_immutable(sessions, action):
    for statement in (
        update(AuditEvent).values(summary={}),
        delete(AuditEvent),
        update(Policy).values(rule={}),
        update(ActionRequest).values(payload_sha256="0" * 64),
        update(ActionRequest).values(status="executing", version=2),
        update(ActionRequest).values(status="queued", version=3),
    ):
        with pytest.raises(IntegrityError) as error:
            async with sessions.begin() as session:
                await session.execute(statement)
        assert error.value.orig.sqlstate == "23514"
    async with sessions.begin() as session:
        await session.execute(delete(Environment).where(Environment.id == action.environment_id))
        assert await session.scalar(select(func.count()).select_from(AuditEvent)) == 0


async def test_child_uniqueness_and_failing_transaction(sessions, action):
    with pytest.raises(IntegrityError):
        async with sessions.begin() as session:
            session.add(
                ApprovalTask(environment_id=ENVIRONMENT, action_id=action.id, expires_at=func.now())
            )
    async with sessions.begin() as session:
        await session.execute(update(ActionRequest).values(status="queued", version=2))
        session.add(
            Dispatch(
                environment_id=ENVIRONMENT,
                action_id=action.id,
                queued_version=2,
                attempt_number=1,
                not_before=func.now(),
            )
        )
    with pytest.raises(IntegrityError):
        async with sessions.begin() as session:
            await session.execute(update(ActionRequest).values(status="executing", version=3))
            session.add(
                Dispatch(
                    environment_id=ENVIRONMENT,
                    action_id=action.id,
                    queued_version=2,
                    attempt_number=1,
                    not_before=func.now(),
                )
            )
    async with sessions() as session:
        assert await session.scalar(select(ActionRequest.status)) == "queued"
        assert await session.scalar(select(func.count()).select_from(AuditEvent)) == 2


async def test_migration_preserves_unpublished_events(action, engine):
    async with engine.begin() as conn:
        event = await conn.scalar(select(AuditEvent.id).where(AuditEvent.action_id == action.id))
        assert event
        await conn.run_sync(migrate, command.downgrade, "0002")
        await conn.run_sync(migrate, command.upgrade, "head")
        row = (await conn.execute(select(EventOutbox.event_id, EventOutbox.occurred_at))).one()
        assert row.event_id == event
        assert row.occurred_at == await conn.scalar(select(AuditEvent.occurred_at))


async def test_failed_publication_restores_the_outbox(sessions, action):
    pipe = MagicMock()
    pipe.execute = AsyncMock(side_effect=RedisConnectionError("offline"))
    redis = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipe
    with pytest.raises(RedisConnectionError):
        await publish(sessions, redis)
    async with sessions() as db:
        event_id = (await db.scalars(select(EventOutbox.event_id))).one()
    pipe.execute.side_effect = None
    await publish(sessions, redis)
    assert pipe.publish.call_count == 2
    for call in pipe.publish.call_args_list:
        topic, raw = call.args
        frame = json.loads(raw)
        assert topic == channel(ENVIRONMENT)
        assert frame["event_id"] == str(event_id)
        assert frame["action_id"] == str(action.id)
        assert frame["version"] == 1 and frame["status"] == action.status
        assert frame["occurred_at"].endswith("Z")
    async with sessions() as db:
        assert await db.scalar(select(EventOutbox)) is None
        assert await db.scalar(select(AuditEvent.id)) == event_id
