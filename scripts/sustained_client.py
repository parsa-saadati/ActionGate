"""Single window on the disposable network. Benchmark-only settings are mandatory."""

import asyncio
import json
import os
import sys
import tempfile
from time import perf_counter as clock

import asyncpg

from scripts import bench_audit as audit
from scripts import bench_stats as stats
from scripts.load_driver import drive


async def run(
    db, rate, seconds, connections, drain, mode, previous, profile, rpm, experiment=None
):
    if await db.fetchval("SELECT count(*) FROM action_requests") != previous:
        raise RuntimeError("Unexpected history in isolated database")
    if await db.fetchval("SELECT min(max_rpm) FROM agents") != rpm:
        raise RuntimeError("Unexpected agent quota")
    settings = await stats.prepare(db, profile)
    samples = []

    if experiment:
        await experiment.open(db)

    async def observe(start):
        if experiment:
            experiment.start()
        for i in range(seconds):
            await asyncio.sleep(max(0, start + i - clock()))
            begin = clock()
            if begin >= start + seconds:
                break
            row = dict(await db.fetchrow(stats.FULL if mode == "full" else stats.LIGHT))
            end = clock()
            if mode == "full":
                row["stored"] -= previous
                row["completed"] -= previous
            samples.append(
                dict(
                    tick=i,
                    seconds=round(begin - start, 6),
                    end_s=round(end - start, 6),
                    sql_ms=round((end - begin) * 1000, 3),
                    **row,
                )
            )

    before = await stats.snapshot(db)
    error, offset = await stats.sync_clock(db)
    with tempfile.TemporaryFile() as spool:
        sender = drive
        if experiment and os.getenv("AG_DRIVERS") == "4":
            from scripts.parallel_load import drive_four

            sender = drive_four
        result = await sender(
            rate,
            seconds,
            connections,
            os.environ["ACTIONGATE_DEMO_KEY_1"].encode(),
            spool,
            observe=None if mode == "off" else observe,
        )
        start = result.pop("start_clock")
        if experiment:
            before = await experiment.cutoff(db, result, before)
        deadline = (
            experiment.release if experiment and experiment.split else start + seconds
        ) + drain
        while True:
            pending = await db.fetchrow(stats.LIGHT)
            if (
                not (pending["backlog"] or pending["unpublished"])
                or clock() >= deadline
            ):
                break
            await asyncio.sleep(0.1)
        result["drain_s"] = round(clock() - start - seconds, 4)
        if experiment:
            await experiment.drained(result)
        after_error, after_offset = await stats.sync_clock(db)
        result.update(await stats.diagnostics(db, before, profile))
        result.update(
            samples=samples,
            durability=settings,
            clock_sync_ms={
                "half_rtt": round(error, 4),
                "end_half_rtt": round(after_error, 4),
                "offset_change": round((after_offset - offset) * 1000, 4),
            },
            receipt_file_bytes=spool.tell(),
        )
        if profile:
            result["plans"] = await stats.plans(db)
        await audit.load_inputs(db, spool)
        result.update(await audit.reconcile(db, start + offset, previous))
        result.update(await audit.commits(db, start + offset, seconds))
        if experiment:
            from scripts.stage_client import committed_rates

            result["outcomes"] = [
                dict(row)
                for row in await db.fetch("""
                SELECT a.status,x.outcome,count(*) AS n,count(e.key) AS destination_effects,
                    round(avg(x.latency_ms)::numeric,2)::float AS mean_attempt_ms
                FROM bench_receipts r JOIN action_requests a ON a.id=r.action_id
                LEFT JOIN execution_attempts x ON x.action_id=a.id
                LEFT JOIN bench_effects e ON a.upstream_key=e.key GROUP BY 1,2 ORDER BY 1,2
            """)
            ]

            result["commits"] = await committed_rates(
                db,
                start + offset,
                seconds,
                experiment.release - start if experiment.split else None,
            )
    result["window"].update(
        accepted=result["accepted_in_window"], responses=result["responses_in_window"]
    )
    result["final"].update(
        accepted=result["http"].get(202, 0), responses=sum(result["http"].values())
    )
    result["completed_per_s"] = round(result["window"]["completed"] / seconds, 2)
    return result


async def main(rate, seconds, connections, drain, mode, previous, profile, rpm, *extra):
    db = await asyncpg.connect(
        host="postgres",
        user=os.environ["POSTGRES_USER"],
        database=os.environ["POSTGRES_DB"],
        password=os.environ["POSTGRES_PASSWORD"],
    )
    try:
        experiment = None
        if extra:
            from scripts.stage_client import Experiment

            stage, workers, viewers = extra
            experiment = Experiment(stage, int(workers), int(viewers))
        result = await run(
            db,
            int(rate),
            int(seconds),
            int(connections),
            int(drain),
            mode,
            int(previous),
            bool(int(profile)),
            int(rpm),
            experiment,
        )
        print(json.dumps(result))
    finally:
        await db.close()


if __name__ == "__main__":
    import uvloop

    uvloop.run(main(*sys.argv[1:]))
