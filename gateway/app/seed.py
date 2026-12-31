"""Optional development fixtures. Only references to keys are stored."""

import asyncio
import os
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.webhook import configured
from app.db import make_engine
from app.models import Agent, Environment, Policy

ENVIRONMENT = UUID("10000000-0000-4000-8000-000000000001")
STREAM_AGENT = UUID("10000000-0000-4000-8000-000000000013")
AGENTS = [UUID(f"10000000-0000-4000-8000-{i:012}") for i in (11, 12)]
POLICIES = [UUID(f"10000000-0000-4000-8000-{i:012}") for i in (31, 32, 33)]
RULES = [
    {
        "name": "refund-high-value-guard",
        "priority": 10,
        "match": {
            "method": "POST",
            "target_pattern": "*/api/refunds*",
            "conditions": [{"field": "body.amount", "op": "gt", "value": 100}],
        },
        "effect": "REQUIRE_APPROVAL",
        "approval_ttl_minutes": 60,
    },
    {
        "name": "deny-delete",
        "priority": 20,
        "match": {"method": "DELETE", "target_pattern": "*", "conditions": []},
        "effect": "DENY",
    },
    {
        "name": "allow-refunds",
        "priority": 30,
        "match": {"method": "POST", "target_pattern": "*/api/refunds*", "conditions": []},
        "effect": "ALLOW",
    },
]


async def seed(conn: AsyncConnection) -> None:
    rpm = int(os.getenv("AG_INITIAL_RPM", "100"))
    if rpm < 1:
        raise ValueError("AG_INITIAL_RPM must be positive")
    await conn.execute(
        insert(Environment)
        .values(id=ENVIRONMENT, kind="self_hosted", max_rpm=rpm)
        .on_conflict_do_nothing(index_elements=["id"])
    )
    for index, agent in enumerate(AGENTS, start=1):
        await conn.execute(
            insert(Agent)
            .values(
                id=agent,
                environment_id=ENVIRONMENT,
                name=f"demo-{index}",
                key_ref=f"env:ACTIONGATE_DEMO_KEY_{index}",
                max_rpm=rpm,
                allowed_targets=["http://chaos-upstream:8000"],
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
    if os.getenv("AG_STREAM_ENABLED") == "1":
        await conn.execute(
            insert(Agent)
            .values(
                id=STREAM_AGENT,
                environment_id=ENVIRONMENT,
                name="stream-refunds",
                key_ref="env:AG_STREAM_SECRET",
                max_rpm=rpm,
                allowed_targets=["http://chaos-upstream:8000"],
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
    endpoint = configured()
    if endpoint:
        await conn.execute(
            insert(Agent)
            .values(
                id=endpoint.agent_id,
                environment_id=ENVIRONMENT,
                name="webhook",
                key_ref="env:AG_WEBHOOK_KEY",
                max_rpm=rpm,
                allowed_targets=[endpoint.origin],
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        await conn.execute(
            insert(Policy)
            .values(
                id=endpoint.agent_id,
                environment_id=ENVIRONMENT,
                version=1,
                rule={
                    "name": "webhook-review",
                    "priority": 5,
                    "match": {"method": "POST", "target_pattern": endpoint.url, "conditions": []},
                    "effect": "REQUIRE_APPROVAL",
                    "approval_ttl_minutes": 60,
                },
            )
            .on_conflict_do_nothing(index_elements=["id", "version"])
        )
        print(f"Webhook agent and review policy ID: {endpoint.agent_id}")
    for policy, rule in zip(POLICIES, RULES, strict=True):
        await conn.execute(
            insert(Policy)
            .values(
                id=policy,
                environment_id=ENVIRONMENT,
                version=1,
                rule=rule,
            )
            .on_conflict_do_nothing(index_elements=["id", "version"])
        )


async def main():
    engine = make_engine()
    try:
        async with engine.begin() as conn:
            await seed(conn)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
