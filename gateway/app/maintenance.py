"""Worker timers run independently of slow HTTP requests and survive restarts."""

import asyncio
import logging
import os
from time import monotonic

import httpx
from redis.exceptions import RedisError
from sqlalchemy import exists, func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.circuits import keys
from app.core.sandbox import Sandbox
from app.engine.review import expire_tasks
from app.events import publish
from app.models import ActionRequest, Agent, Environment
from app.stream import publish_stream, sweep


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


async def initial_statistics(sessions):
    """Prime the planner during rapid initial growth, then leave it to autovacuum."""
    async with sessions.begin() as db:
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(18703023))):
            return False
        estimate, size, last_size = (
            await db.execute(
                text("""
            SELECT reltuples, pg_relation_size(oid),
                   relpages::bigint * current_setting('block_size')::int FROM pg_class
            WHERE oid='action_requests'::regclass
        """)
            )
        ).one()
        if estimate >= 5000:
            return True
        if size < max(1024 * 1024, 4 * last_size):
            return False
        await db.execute(text("SET LOCAL lock_timeout = '250ms'"))
        await db.execute(
            text("ANALYZE action_requests, dispatch, audit_events, execution_attempts")
        )
        return False


async def maintenance(sessions, redis, client):
    sandbox = Sandbox()
    due = 0
    initialized = False
    while True:
        try:
            if monotonic() >= due:
                due = monotonic() + 1
                if os.getenv("AG_STREAM_ENABLED") == "1":
                    await sweep(sessions)
                async with sessions.begin() as db:
                    await sandbox.expire(db)
                    await expire_tasks(db)
                await cleanup(sessions, redis, client, sandbox)
                if not initialized:
                    try:
                        initialized = await initial_statistics(sessions)
                    except SQLAlchemyError as exc:
                        # Optional optimization must not stall event publication.
                        initialized = True
                        logging.warning("Planner warmup skipped (%s)", type(exc).__name__)
            more = await publish(sessions, redis)
            if os.getenv("AG_STREAM_ENABLED") == "1":
                more = await publish_stream(sessions, redis) or more
            await asyncio.sleep(0 if more else 0.03)
        except (SQLAlchemyError, RedisError, httpx.HTTPError, OSError, TimeoutError) as exc:
            logging.warning("Maintenance deferred (%s)", type(exc).__name__)
            await asyncio.sleep(1)
