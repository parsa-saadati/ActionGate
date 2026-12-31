"""Measure one fresh disposable deployment. Invoked inside Compose only."""

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime

import aiohttp
import asyncpg

from scripts.bench_stats import sync_clock
from scripts.parallel_load import drive_four
from scripts.stream_check import evaluate

clock = time.perf_counter

PENDING = """
SELECT (SELECT coalesce(sum(cardinality(ids)),0) FROM stream_leases) AS pending,
 (SELECT coalesce(sum(cardinality(ids)*CASE WHEN states IS NULL THEN 2 ELSE 1 END),0)
 FROM stream_outbox) AS unpublished
"""


async def lookup(client, path):
    async with client.get("http://stream-receiver:8000/" + path) as res:
        res.raise_for_status()
        return await res.json(content_type=None)


async def copy_effects(client):
    async with client.get("http://stream-receiver:8000/effects") as res:
        res.raise_for_status()
        async for block in res.content.iter_chunked(1 << 19):
            yield block


async def audit(db, client, spool, start, seconds):
    # The audit runs after traffic. No temporary table is used to acknowledge
    # an operation. Its input streams are independent of both database tables.
    print("Loading independent client and receiver files", file=sys.stderr, flush=True)
    await db.execute("""
    SET work_mem='180MB';
    SET maintenance_work_mem='384MB';
    CREATE TEMP TABLE receipts(k text,id uuid,amount bigint,planned float8,issued float8);
    CREATE TEMP TABLE effects(k uuid,amount bigint,currency text);
    """)
    spool.seek(0)
    await db.copy_to_table("receipts", source=spool, format="text")
    await db.copy_to_table("effects", source=copy_effects(client), format="text")
    print("Checking uniqueness and audit timelines", file=sys.stderr, flush=True)
    await db.execute("""
    CREATE UNIQUE INDEX receipt_ids ON receipts(id);
    CREATE UNIQUE INDEX receipt_keys ON receipts(k);
    CREATE UNIQUE INDEX receiver_keys ON effects(k);
    ANALYZE receipts;
    ANALYZE effects;
    ANALYZE stream_actions;
    ANALYZE stream_results;
    """)
    timeline = [{"seconds": i + 1, "stored": 0, "completed": 0} for i in range(seconds)]
    for label, table, condition in (
        ("stored", "stream_actions", "compact"),
        ("completed", "stream_results", "status='succeeded'"),
    ):
        rows = await db.fetch(
            f"""
          SELECT floor(extract(epoch FROM pg_xact_commit_timestamp(xmin))::float8-$1)::int AS tick,
          count(*) AS n FROM {table} WHERE {condition} GROUP BY 1
        """,
            start,
        )
        for r in rows:
            if r["tick"] is None or r["tick"] < 0:
                raise ValueError("Missing commit timestamp or dirty deployment")
            if r["tick"] < seconds:
                timeline[r["tick"]][label] += r["n"]
        for i in range(1, seconds):
            timeline[i][label] += timeline[i - 1][label]
    print(
        "Matching receipts, claims, confirmed results and independent effects",
        file=sys.stderr,
        flush=True,
    )
    counts = dict(
        await db.fetchrow("""
    SELECT (SELECT count(*) FROM receipts) AS receipts,
      (SELECT count(*) FROM effects) AS receiver_keys,
      (SELECT count(*) FROM stream_actions) AS reservations,
      (SELECT count(*) FROM stream_results) AS results,
      (SELECT count(*) FROM stream_results WHERE status='succeeded') AS successes,
      (SELECT count(*) FROM action_requests) AS fallback_actions,
      (SELECT count(*) FROM stream_actions WHERE compact) AS claims,
      (SELECT count(*) FROM stream_results WHERE status='outcome_unknown') AS uncertain
    """)
    )
    # Unique receipt ids and keys plus a unique receiver key and distinct
    # upstream addresses ensure this inner join proves coverage in both directions.
    counts.update(
        dict(
            await db.fetchrow(
                """
    SELECT count(*) AS joined, count(DISTINCT a.upstream_key) AS distinct_upstream,
    count(*) FILTER (WHERE c.k<>a.key OR c.amount<>a.amount OR e.amount<>a.amount
      OR a.currency<>'USD' OR e.currency<>a.currency OR r.confirmed IS DISTINCT FROM a.amount
      OR NOT a.compact OR r.status<>'succeeded' OR r.code<>200
      OR a.agent_id<>'10000000-0000-4000-8000-000000000013'
      OR a.environment_id<>'10000000-0000-4000-8000-000000000001'
      OR a.policy IS DISTINCT FROM '10000000-0000-4000-8000-000000000033'::uuid
      OR a.revision IS DISTINCT FROM 1 OR r.elapsed_us<0
      OR a.created_at>r.finished
      OR pg_xact_commit_timestamp(a.xmin)>pg_xact_commit_timestamp(r.xmin)
      OR NOT (c.planned>=0 AND c.planned<$1 AND c.issued>=0)) AS mismatches
    FROM receipts c JOIN stream_actions a ON c.id=a.id JOIN stream_results r ON r.id=a.id
    JOIN effects e ON e.k=a.upstream_key
    """,
                float(seconds),
            )
        )
    )
    for row in timeline:
        row["backlog"] = row["stored"] - row["completed"]
    return counts, timeline


async def run(rate, seconds, connections):
    db = await asyncpg.connect(
        host="postgres",
        user=os.environ["POSTGRES_USER"],
        database=os.environ["POSTGRES_DB"],
        password=os.environ["POSTGRES_PASSWORD"],
    )
    samples = []

    async def observe(start):
        for tick in range(1, seconds + 1):
            await asyncio.sleep(max(0, start + tick - clock()))
            r = await db.fetchrow(PENDING)
            samples.append(dict(r, at=round(clock() - start, 4)))
            if tick % 30 == 0 or tick == seconds:
                print(
                    f"tick={tick} pending={r['pending']} unpublished={r['unpublished']}",
                    file=sys.stderr,
                    flush=True,
                )

    durability = {
        k: await db.fetchval("SHOW " + k)
        for k in (
            "fsync",
            "full_page_writes",
            "synchronous_commit",
            "track_commit_timestamp",
        )
    }
    if set(durability.values()) != {"on"}:
        raise RuntimeError("Durability or commit timestamps disabled")
    durability["wal_init_zero"] = await db.fetchval("SHOW wal_init_zero")
    if await db.fetchval(
        "SELECT EXISTS(SELECT FROM stream_actions) OR EXISTS(SELECT FROM action_requests)"
    ):
        raise RuntimeError("Fresh database required")
    if not os.environ.get("AG_DRIVER_STREAM") == "1":
        raise RuntimeError("Not the stream runner")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=1800),
        headers={"X-Chaos-Token": os.environ["STREAM_RECEIVER_TOKEN"]},
    ) as client:
        if await lookup(client, "stats") != {"calls": 0, "effects": 0}:
            raise RuntimeError("Receiver is not empty")
        before = await db.fetchval("SELECT pg_current_wal_insert_lsn()")
        e1, offset = await sync_clock(db)
        with tempfile.TemporaryFile() as spool:
            print(f"Starting {seconds}s at {rate}/s", file=sys.stderr, flush=True)
            info = await drive_four(
                rate,
                seconds,
                connections,
                os.environ["AG_STREAM_SECRET"].encode(),
                spool,
                observe=observe,
            )
            start = info.pop("start_clock")
            e2, after = await sync_clock(db)
            while True:
                pending = dict(await db.fetchrow(PENDING))
                if not any(pending.values()) or clock() > start + seconds + 120:
                    break
                await asyncio.sleep(0.05)
            stats = await lookup(client, "stats")
            info.update(
                rate=rate,
                pulse_ms=int(os.getenv("AG_DRIVER_PULSE_MS", "0")),
                seconds=seconds,
                connections=connections,
                samples=samples,
                drain_observed_s=round(clock() - start - seconds, 4),
                final=pending,
                durability=durability,
                receiver=stats,
                measured_at=datetime.now(UTC).isoformat(timespec="seconds"),
                wal_bytes=int(
                    await db.fetchval(
                        "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),$1)", before
                    )
                ),
                db_bytes=await db.fetchval(
                    "SELECT pg_database_size(current_database())"
                ),
                spool_bytes=spool.tell(),
                clock_sync_ms={
                    "start_half_rtt": e1,
                    "end_half_rtt": e2,
                    "offset_change": (after - offset) * 1000,
                },
            )
            info["audit"], info["timeline"] = await audit(
                db, client, spool, start + offset, seconds
            )
    await db.close()
    info["http"] = {str(k): v for k, v in info["http"].items()}
    info["checks"] = evaluate(info)
    return info


if __name__ == "__main__":
    import uvloop

    print(json.dumps(uvloop.run(run(*map(int, sys.argv[1:]))), separators=(",", ":")))
