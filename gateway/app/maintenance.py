"""Worker timers run independently of slow HTTP requests and survive restarts."""

import asyncio
import logging
from time import monotonic

import httpx
from redis.exceptions import RedisError
from sqlalchemy import exists, select
from sqlalchemy.exc import SQLAlchemyError

from app.core.circuits import keys
from app.core.sandbox import Sandbox
from app.engine.review import expire_tasks
from app.events import publish
from app.models import ActionRequest, Agent, Environment


async def cleanup(sessions, redis, client, sandbox):
    pending = exists().where(
        ActionRequest.environment_id == Environment.id,
        ActionRequest.status.in_(("executing", "outcome_unknown")),
    )
    async with sessions() as db:
        ids = (
            await db.scalars(
                select(Environment.id)
                .where(
                    Environment.kind == "sandbox",
                    Environment.status.in_(("expired", "revoked")),
                    ~pending,
                )
                .limit(50)
            )
        ).all()
    for uid in ids:
        # Cleanup operations are idempotent and only run after new work is blocked.
        response = await client.delete(f"/_control/environments/{uid}", timeout=3)
        response.raise_for_status()
        async with sessions.begin() as db:
            agents = await db.scalars(select(Agent.id).where(Agent.environment_id == uid))
            prefix = f"ag:{{{uid}}}:rpm"
            await redis.delete(prefix, *keys(uid), *(f"{prefix}:{a}" for a in agents))
            await sandbox.purge(db, uid)


async def maintenance(sessions, redis, client):
    sandbox = Sandbox()
    due = 0
    while True:
        try:
            if monotonic() >= due:
                due = monotonic() + 1
                async with sessions.begin() as db:
                    await sandbox.expire(db)
                    await expire_tasks(db)
                await cleanup(sessions, redis, client, sandbox)
            more = await publish(sessions, redis)
            await asyncio.sleep(0 if more else 0.1)
        except (SQLAlchemyError, RedisError, httpx.HTTPError, OSError, TimeoutError) as exc:
            logging.warning("Maintenance deferred (%s)", type(exc).__name__)
            await asyncio.sleep(1)
