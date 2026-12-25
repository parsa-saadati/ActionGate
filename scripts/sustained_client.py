"""Fixed arrival schedule for the private Compose network. No external targets."""

import asyncio
import json
import os
import sys
import time
from collections import Counter, deque
from uuid import uuid4

import asyncpg
import uvloop

from scripts.burst_client import percentiles, sign

clock = time.perf_counter


async def main(rate, duration, connections, drain):
    db = await asyncpg.connect(
        host="postgres",
        user=os.environ["POSTGRES_USER"],
        database=os.environ["POSTGRES_DB"],
        password=os.environ["POSTGRES_PASSWORD"],
    )
    if await db.fetchval("SELECT count(*) FROM action_requests"):
        raise RuntimeError("Not an isolated database")
    total = rate * duration
    secret = os.environ["ACTIONGATE_DEMO_KEY_1"].encode()
    keys = [str(uuid4()) for _ in range(total)]
    packets = [
        sign(key, 1 + i % 100, secret).replace(
            b"Connection: close", b"Connection: keep-alive"
        )
        for i, key in enumerate(keys)
    ]
    idle = deque()
    for i in range(0, connections, 100):
        idle.extend(
            await asyncio.gather(
                *(
                    asyncio.open_connection("gateway", 8000)
                    for _ in range(min(connections - i, 100))
                )
            )
        )
    pending = set()
    codes, failures, sent_by_second = Counter(), Counter(), Counter()
    samples, lag, latencies, accepted_latencies = [], [], [], []
    receipts = {}
    busy = Counter()
    sent = missed = 0

    async def response(i, reader, writer, issued):
        try:
            async with asyncio.timeout(60):
                head = await reader.readuntil(b"\r\n\r\n")
                status = int(head.split()[1])
                length = int(head.lower().split(b"content-length: ")[1].split(b"\r")[0])
                body = json.loads(await reader.readexactly(length))
            elapsed = (clock() - issued) * 1000
            if status == 202:
                receipts[keys[i]] = (body["action_id"], 1 + i % 100)
                accepted_latencies.append(elapsed)
            if status == 503 and b"retry-after: 1\r\n" in head.lower():
                busy["overload"] += 1
            codes[status] += 1
            latencies.append(elapsed)
            idle.append((reader, writer))
        except (
            OSError,
            EOFError,
            ValueError,
            TimeoutError,
            KeyError,
            IndexError,
        ) as exc:
            failures[type(exc).__name__] += 1
            writer.close()

    async def observe():
        while True:
            tick = clock()
            row = await db.fetchrow("""
              SELECT count(*) AS stored,
                count(*) FILTER (WHERE status='succeeded') AS completed,
                count(*) FILTER (WHERE status IN ('queued','executing')) AS backlog,
                (SELECT count(*) FROM event_outbox) AS unpublished
              FROM action_requests
            """)
            sample = dict(
                seconds=round(tick - start, 3),
                sent=sent,
                accepted=codes[202],
                responses=sum(codes.values()),
                **dict(row),
            )
            samples.append(sample)
            if (
                tick - start >= duration
                and sent + missed == total
                and not pending
                and (
                    (
                        row["stored"] == codes[202]
                        and not row["backlog"]
                        and not row["unpublished"]
                    )
                    or tick - start >= duration + drain
                )
            ):
                return
            await asyncio.sleep(max(0.01, 1 - (clock() - tick)))

    epoch = time.time()
    start = clock()
    observer = asyncio.create_task(observe())
    i = 0
    while i < total:
        now = clock()
        due = min(total, int((now - start) * rate) + 1)
        while i < due:
            if idle:
                reader, writer = idle.popleft()
                issued = clock()
                writer.write(packets[i])
                sent += 1
                sent_by_second[int(issued - start)] += 1
                lag.append(1000 * (issued - start - i / rate))
                task = asyncio.create_task(response(i, reader, writer, issued))
                pending.add(task)
                task.add_done_callback(pending.discard)
            else:
                missed += 1
            i += 1
        await asyncio.sleep(max(0, start + i / rate - clock()))
    await observer
    for _, writer in idle:
        writer.close()
    # Independently match each committed row with its receipt, key and refund.
    missing = dict(receipts)
    mismatches = 0
    async with db.transaction():
        async for row in db.cursor(
            """
          SELECT id::text, idempotency_key, status,
            (request->'body'->>'amount')::bigint AS amount,
            (response_body->>'refunded')::bigint AS refunded FROM action_requests
        """,
            prefetch=2048,
        ):
            pair = missing.pop(row["idempotency_key"], None)
            if pair != (row["id"], row["amount"]) or (
                row["status"] == "succeeded" and row["amount"] != row["refunded"]
            ):
                mismatches += 1
    # Read cumulative counters before the extra consistency checks. Statistics
    # from other sessions may lag the last commits, so these are diagnostic only.
    database = await db.fetch("""
        SELECT relname, n_tup_ins, n_tup_upd, n_tup_hot_upd, seq_tup_read,
               idx_tup_fetch, analyze_count, autoanalyze_count
        FROM pg_stat_user_tables WHERE relname IN
            ('action_requests','dispatch','audit_events','execution_attempts','event_outbox')
    """)
    # Uniqueness per action/version plus these checks and the row totals prove
    # each action has the expected dispatch, attempt and ordered status history.
    stats = await db.fetchrow("""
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
          (SELECT round(avg(latency_ms)::numeric,2)::float FROM execution_attempts)
            AS mean_upstream_ms,
          (SELECT round(avg(extract(epoch FROM first_sent_at-created_at))::numeric,3)::float
            FROM action_requests) AS mean_queue_seconds
    """)
    await db.close()
    window = min(samples, key=lambda x: abs(x["seconds"] - duration))
    print(
        json.dumps(
            dict(
                started_at=epoch,
                database={r["relname"]: dict(r) for r in database},
                scheduled=total,
                sent=sent,
                missed=missed,
                writes_per_second=[sent_by_second[i] for i in range(duration)],
                written_late=sum(v for k, v in sent_by_second.items() if k >= duration),
                http=dict(codes),
                overload_503=busy["overload"],
                transport_errors=dict(failures),
                receipt_mismatches=mismatches + len(missing),
                scheduler_lag_ms=percentiles(lag) if lag else {},
                response_ms=percentiles(latencies) if latencies else {},
                receipt_ms=percentiles(accepted_latencies)
                if accepted_latencies
                else {},
                accepted_per_s=round(window["accepted"] / window["seconds"], 2),
                completed_per_s=round(window["completed"] / window["seconds"], 2),
                window=window,
                final=samples[-1],
                samples=samples,
                **dict(stats),
            )
        )
    )


if __name__ == "__main__":
    uvloop.run(main(*map(int, sys.argv[1:])))
