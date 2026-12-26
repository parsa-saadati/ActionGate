"""Postgres 16 and Redis deltas for the isolated benchmark, including drain."""

import json
from time import perf_counter

from redis.asyncio import Redis

FULL = """
    SELECT count(*) AS stored,
           count(*) FILTER (WHERE status='succeeded') AS completed,
           count(*) FILTER (WHERE status IN ('queued','executing')) AS backlog,
           (SELECT count(*) FROM event_outbox) AS unpublished
    FROM action_requests
"""
LIGHT = """
    SELECT count(*) AS backlog,
           (SELECT count(*) FROM event_outbox) AS unpublished
    FROM dispatch WHERE status IN ('ready','claimed')
"""
TABLES = """('action_requests','dispatch','audit_events','execution_attempts','event_outbox')"""


async def sync_clock(db):
    readings = []
    for _ in range(7):
        a = perf_counter()
        epoch = await db.fetchval(
            "SELECT extract(epoch FROM clock_timestamp())::float8"
        )
        b = perf_counter()
        readings.append(((b - a) * 500, epoch - (a + b) / 2))
    return min(readings)


async def prepare(db, profile):
    settings = dict(
        await db.fetchrow("""
        SELECT current_setting('fsync') AS fsync, current_setting('synchronous_commit') AS synchronous_commit,
            current_setting('full_page_writes') AS full_page_writes,
            current_setting('track_commit_timestamp') AS track_commit_timestamp
    """)
    )
    if set(settings.values()) != {"on"}:
        raise RuntimeError(f"Unexpected benchmark settings {settings}")
    if profile:
        await db.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        await db.execute("SELECT pg_stat_statements_reset()")
    return settings


async def snapshot(db):
    tables = await db.fetch(f"""
        SELECT relname, n_tup_ins, n_tup_upd, n_tup_hot_upd, seq_tup_read,
               idx_tup_fetch, analyze_count, autoanalyze_count,
               pg_total_relation_size(relid) AS bytes
        FROM pg_stat_user_tables WHERE relname IN {TABLES}
    """)
    io = await db.fetchrow("""
        SELECT sum(reads)::bigint AS reads, sum(writes)::bigint AS writes,
               sum(read_time) AS read_ms, sum(write_time) AS write_ms,
               sum(fsyncs)::bigint AS fsyncs, sum(fsync_time) AS fsync_ms
        FROM pg_stat_io
    """)
    wal = await db.fetchrow("""
        SELECT pg_current_wal_insert_lsn() AS position, wal_records, wal_fpi,
            wal_write_time AS write_ms, wal_sync_time AS sync_ms FROM pg_stat_wal
    """)
    async with Redis(host="redis") as redis:
        stats = await redis.info("commandstats")
    return {
        "tables": {
            r["relname"]: {k: v for k, v in r.items() if k != "relname"} for r in tables
        },
        "io": dict(io),
        "wal": dict(wal),
        "redis": {
            k: {"calls": v["calls"], "usec": v["usec"]}
            for k, v in stats.items()
            if k.startswith("cmdstat_eval")
        },
    }


def delta(before, after):
    return {k: round((v or 0) - (before.get(k) or 0), 3) for k, v in after.items()}


async def diagnostics(db, before, profile):
    after = await snapshot(db)
    tables = {k: delta(before["tables"][k], v) for k, v in after["tables"].items()}
    wal = delta(before["wal"], after["wal"])
    wal["bytes"] = wal.pop("position")
    redis = {k: delta(before["redis"].get(k, {}), v) for k, v in after["redis"].items()}
    for stats in redis.values():
        if stats["calls"]:
            stats["mean_us"] = round(stats["usec"] / stats["calls"], 2)
    statements = []
    if profile:
        statements = [
            dict(r)
            for r in await db.fetch("""
          SELECT queryid::text AS id, calls, round(total_exec_time::numeric,3)::float AS total_ms,
                round(mean_exec_time::numeric,4)::float AS mean_ms, rows, shared_blks_read, shared_blks_hit,
                wal_bytes::bigint, CASE
                   WHEN query ILIKE '%from action_requests%' THEN 'actions'
                   WHEN query ILIKE '%into action_requests%' THEN 'insert'
                   WHEN query ILIKE '%dispatch%' THEN 'dispatch'
                   WHEN query ILIKE '%audit_events%' THEN 'audit'
                   WHEN query ILIKE '%event_outbox%' THEN 'outbox'
                   ELSE 'other' END AS relation
          FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
          ORDER BY total_exec_time DESC LIMIT 15
        """)
        ]
    return {
        "database": tables,
        "table_bytes": sum(t["bytes"] for t in tables.values()),
        "pg_io": delta(before["io"], after["io"]),
        "wal": wal,
        "redis": redis,
        "statements": statements,
    }


async def plans(db):
    # No ANALYZE during the load. Only inspect the isolated copy after both counters stop.
    result = {}
    for mode, query in (("light", LIGHT), ("full", FULL)):
        raw = await db.fetchval("EXPLAIN (FORMAT JSON, COSTS OFF) " + query)
        result[mode] = json.loads(raw)[0]["Plan"]
    return result
