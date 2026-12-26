"""Negative controls with temporary PostgreSQL 16 tables only."""

import os

import asyncpg
import pytest

from scripts.bench_audit import EFFECT_MISMATCHES, RECEIPT_MISMATCHES, commits
from scripts.stage_client import committed_rates


@pytest.mark.skipif(
    "AG_TEST_PG_PORT" not in os.environ, reason="needs a private PostgreSQL 16"
)
@pytest.mark.asyncio
async def test_history_swaps_duplicate_effects_and_commit_cutoff():
    db = await asyncpg.connect(
        host="127.0.0.1",
        port=int(os.environ["AG_TEST_PG_PORT"]),
        database=os.getenv("POSTGRES_DB", "actiongate"),
        user=os.getenv("POSTGRES_USER", "actiongate"),
        password=os.getenv("POSTGRES_PASSWORD", "local-actiongate-only"),
        server_settings={"search_path": "pg_temp"},
    )
    try:
        # Keep the SQL independent from application migrations and user schemas.
        await db.execute("""
            CREATE TEMP TABLE action_requests AS
                SELECT i AS id, i::text AS idempotency_key, 'succeeded' AS status,
                    i + 10 AS upstream_key, to_timestamp(i) AS created_at,
                    jsonb_build_object('body',jsonb_build_object('amount', i, 'currency', 'USD')) AS request,
                    jsonb_build_object('refunded',i) AS response_body
                FROM generate_series(1,3) i;
            CREATE TEMP TABLE bench_effects AS
                SELECT i+10 AS key, i AS amount, 'USD' AS currency, 1 AS operations
                FROM generate_series(1,3) i;
            CREATE TEMP TABLE bench_receipts AS
                SELECT i::text AS key, i AS action_id, i AS amount, 0.0::float AS planned, 0.0::float AS issued
                FROM generate_series(2,3) i;
        """)
        assert await db.fetchval(EFFECT_MISMATCHES) == 0
        assert await db.fetchval(RECEIPT_MISMATCHES, 2) == 0
        assert await db.fetchval(RECEIPT_MISMATCHES, 1) == 1
        await db.execute(
            "UPDATE bench_effects SET amount=5-amount WHERE key IN (12,13)"
        )
        # The number of effects and the total refunded amount have not changed.
        assert await db.fetchval(EFFECT_MISMATCHES) == 2
        await db.execute(
            "UPDATE bench_effects SET amount=key-10, operations=2 WHERE key IN (12,13)"
        )
        assert await db.fetchval(EFFECT_MISMATCHES) == 2
        await db.execute("UPDATE bench_effects SET key=21, operations=1 WHERE key=12")
        assert await db.fetchval(EFFECT_MISMATCHES) == 3
        await db.execute("UPDATE bench_receipts SET key=(5-action_id)::text")
        assert await db.fetchval(RECEIPT_MISMATCHES, 2) == 4
        if await db.fetchval("SHOW track_commit_timestamp") == "on":
            start = await db.fetchval(
                "SELECT extract(epoch FROM clock_timestamp())::float8"
            )
            await db.execute("""
                CREATE TEMP TABLE audit_events AS
                    SELECT i AS action_id, v AS version, 'action.changed' AS event_type,
                       '{"status":"succeeded"}'::jsonb AS summary
                    FROM generate_series(1,3) i CROSS JOIN generate_series(1,3) v
            """)
            rates = await committed_rates(db, start, 10)
            assert all(
                rates[key]["in_window"] == 2
                for key in ("admitted", "started", "succeeded")
            )
            with pytest.raises(RuntimeError, match="before release"):
                await committed_rates(db, start, 10, 20)
            report = await commits(db, start, 10)
            assert report["timed_commits"] == 4 and report["window"]["completed"] == 2
    finally:
        await db.close()
