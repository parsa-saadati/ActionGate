"""Post-load audit. Both inputs are streamed into session-local temporary tables."""

import os

import aiohttp

from scripts.bench_stats import FULL

EFFECTS = "http://chaos-upstream:8000/_control/environments/10000000-0000-4000-8000-000000000001/effects"

EFFECT_MISMATCHES = """
    SELECT count(*) FROM action_requests a
    FULL JOIN bench_effects e ON a.upstream_key=e.key
    WHERE a.id IS NULL OR e.key IS NULL OR e.operations<>1 OR
      e.amount IS DISTINCT FROM (a.request->'body'->>'amount')::bigint OR
      e.currency IS DISTINCT FROM a.request->'body'->>'currency'
"""

RECEIPT_MISMATCHES = """
    SELECT count(*) FROM bench_receipts r
    FULL JOIN (SELECT * FROM action_requests WHERE created_at>=to_timestamp($1)) a
      ON r.action_id=a.id AND r.key=a.idempotency_key
    WHERE r.key IS NULL OR a.id IS NULL OR a.status <> 'succeeded' OR
        r.amount IS DISTINCT FROM (a.request->'body'->>'amount')::bigint OR
        r.amount IS DISTINCT FROM (a.response_body->>'refunded')::bigint OR
        a.request->'body'->>'currency' IS DISTINCT FROM 'USD'
"""


async def load_inputs(db, spool):
    await db.execute("""
        CREATE TEMP TABLE bench_receipts (
            key text PRIMARY KEY, action_id uuid UNIQUE NOT NULL, amount bigint,
            planned float8, issued float8);
        CREATE TEMP TABLE bench_effects (key uuid PRIMARY KEY, amount bigint, currency text, operations bigint NOT NULL);
    """)
    spool.seek(0)
    await db.copy_to_table("bench_receipts", source=spool)
    async with (
        aiohttp.ClientSession(
            headers={"X-Chaos-Token": os.environ["CHAOS_TOKEN"]}
        ) as client,
        client.get(EFFECTS) as response,
    ):
        response.raise_for_status()
        await db.copy_to_table(
            "bench_effects", source=response.content.iter_chunked(65536)
        )
    await db.execute("ANALYZE bench_receipts; ANALYZE bench_effects")


async def reconcile(db, start, previous):
    final = dict(await db.fetchrow(FULL))
    for k in ("stored", "completed"):
        final[k] -= previous
    stats = dict(
        await db.fetchrow(
            """
        SELECT (SELECT count(*) FROM execution_attempts) AS attempts,
          (SELECT count(*) FROM execution_attempts
            WHERE attempt_number<>1 OR outcome<>'success') AS invalid_attempts,
          (SELECT count(*) FROM dispatch WHERE queued_version<>1
            OR attempt_number<>1 OR status<>'done') AS invalid_dispatches,
          (SELECT count(*) FROM audit_events WHERE event_type='action.changed'
            AND (version NOT BETWEEN 1 AND 3 OR summary->>'status' IS DISTINCT FROM
                (ARRAY['queued','executing','succeeded'])[version])) AS invalid_events,
          (SELECT count(*) FROM dispatch WHERE status='done') AS finished_dispatches,
          (SELECT count(*) FROM audit_events WHERE event_type='action.changed') AS events,
          (SELECT count(*) FROM bench_effects) AS effects,
          (SELECT count(*) FROM bench_receipts) AS receipts,
          (SELECT round(avg(latency_ms)::numeric,2)::float FROM execution_attempts
            JOIN bench_receipts USING(action_id)) AS mean_upstream_ms,
          (SELECT round(avg(extract(epoch FROM first_sent_at-created_at))::numeric,5)::float
            FROM action_requests WHERE created_at>=to_timestamp($1)) AS mean_queue_seconds
    """,
            start,
        )
    )
    for k in ("attempts", "finished_dispatches", "effects"):
        stats[k] -= previous
    stats["events"] -= 3 * previous
    stats["effect_mismatches"] = await db.fetchval(EFFECT_MISMATCHES)
    stats["receipt_mismatches"] = await db.fetchval(RECEIPT_MISMATCHES, start)
    return dict(final=final, **stats)


def timeline(buckets, seconds):
    stored = completed = 0
    points = []
    for second in range(seconds):
        admissions, completions = buckets.get(second, (0, 0))
        stored += admissions
        completed += completions
        points.append(
            {
                "seconds": second + 1,
                "stored": stored,
                "completed": completed,
                "backlog": stored - completed,
            }
        )
    return points


async def commits(db, start, seconds):
    # The immutable event, unlike the action, retains its original transaction id.
    await db.execute(
        """
        CREATE TEMP TABLE bench_commits AS
        SELECT e.version, r.planned, r.issued,
            extract(epoch FROM pg_xact_commit_timestamp(e.xmin))::float8 - $1::float8 AS elapsed
        FROM audit_events e JOIN bench_receipts r USING(action_id)
        WHERE e.event_type='action.changed' AND
          (e.version=1 OR (e.version=3 AND e.summary->>'status'='succeeded'))
    """,
        start,
    )
    buckets = await db.fetch("""
        SELECT floor(elapsed)::int AS bucket, count(*) FILTER(WHERE version=1) AS admissions,
            count(*) FILTER(WHERE version=3) AS completions
        FROM bench_commits GROUP BY 1
    """)
    points = timeline(
        {b["bucket"]: (b["admissions"], b["completions"]) for b in buckets}, seconds
    )
    row = await db.fetchrow("""
        SELECT count(*) FILTER(WHERE elapsed IS NULL OR elapsed<0) AS invalid_timestamps,
             count(*) AS timed_commits,
             percentile_disc(ARRAY[0.5,0.95,0.99]) WITHIN GROUP (ORDER BY elapsed-issued)
                FILTER(WHERE version=3) AS issued,
             percentile_disc(ARRAY[0.5,0.95,0.99]) WITHIN GROUP (ORDER BY elapsed-planned)
                FILTER(WHERE version=3) AS planned
        FROM bench_commits
    """)

    def report(values):
        return {f"p{p}": round(t * 1000, 3) for p, t in zip((50, 95, 99), values or [])}

    return {
        "timeline": points,
        "window": points[-1].copy(),
        "timed_commits": row["timed_commits"],
        "invalid_timestamps": row["invalid_timestamps"],
        "completion_ms": report(row["issued"]),
        "scheduled_completion_ms": report(row["planned"]),
    }
