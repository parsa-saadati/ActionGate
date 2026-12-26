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


async def run(db, rate, seconds, connections, drain, mode, previous, profile, rpm):
    if await db.fetchval("SELECT count(*) FROM action_requests") != previous:
        raise RuntimeError("Unexpected history in isolated database")
    if await db.fetchval("SELECT min(max_rpm) FROM agents") != rpm:
        raise RuntimeError("Unexpected agent quota")
    settings = await stats.prepare(db, profile)
    samples = []

    async def observe(start):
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
        result = await drive(
            rate,
            seconds,
            connections,
            os.environ["ACTIONGATE_DEMO_KEY_1"].encode(),
            spool,
            observe=None if mode == "off" else observe,
        )
        start = result.pop("start_clock")
        deadline = start + seconds + drain
        while True:
            pending = await db.fetchrow(stats.LIGHT)
            if (
                not (pending["backlog"] or pending["unpublished"])
                or clock() >= deadline
            ):
                break
            await asyncio.sleep(0.1)
        result["drain_s"] = round(clock() - start - seconds, 4)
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
    result["window"].update(
        accepted=result["accepted_in_window"], responses=result["responses_in_window"]
    )
    result["final"].update(
        accepted=result["http"].get(202, 0), responses=sum(result["http"].values())
    )
    result["completed_per_s"] = round(result["window"]["completed"] / seconds, 2)
    return result


async def main(rate, seconds, connections, drain, mode, previous, profile, rpm):
    db = await asyncpg.connect(
        host="postgres",
        user=os.environ["POSTGRES_USER"],
        database=os.environ["POSTGRES_DB"],
        password=os.environ["POSTGRES_PASSWORD"],
    )
    try:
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
        )
        print(json.dumps(result))
    finally:
        await db.close()


if __name__ == "__main__":
    import uvloop

    uvloop.run(main(*sys.argv[1:]))
