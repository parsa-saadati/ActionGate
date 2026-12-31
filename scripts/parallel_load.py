"""Multiple local drivers on a common monotonic clock, one global request schedule."""

import asyncio
import multiprocessing
import os
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path

from scripts.load_driver import Histogram, drive


def child(pipe, path, slot, rate, seconds, connections):
    import uvloop

    with open(path, "wb") as spool:
        row = uvloop.run(
            drive(
                rate // 4,
                seconds,
                connections // 4,
                os.environ[
                    "AG_STREAM_SECRET"
                    if os.getenv("AG_DRIVER_STREAM") == "1"
                    else "ACTIONGATE_DEMO_KEY_1"
                ].encode(),
                spool,
                partition=(pipe, slot, 4),
            )
        )
    # Pipe result must only be sent after closing the buffered receipt file.
    pipe.send(row)
    pipe.close()


def merge(rows, seconds, start, epoch):
    if any(row["start_clock"] != start for row in rows):
        raise RuntimeError("Driver clock disagreement")
    result = {"start_clock": start, "started_at": epoch}
    for key in (
        "scheduled",
        "sent",
        "missed",
        "written_late",
        "overload_503",
        "accepted_in_window",
        "responses_in_window",
    ):
        result[key] = sum(row[key] for row in rows)
    result["writes_per_second"] = [
        sum(row["writes_per_second"][i] for row in rows) for i in range(seconds)
    ]
    for key in ("http", "transport_errors"):
        counts = Counter()
        for row in rows:
            counts.update(row[key])
        result[key] = dict(counts)
    for name in (
        "scheduler_lag_ms",
        "response_ms",
        "receipt_ms",
        "scheduled_receipt_ms",
    ):
        hist = Histogram()
        for row in rows:
            raw = row["raw_hist"][name]
            hist.buckets.update(raw.buckets)
            hist.maximum = max(hist.maximum, raw.maximum)
        result[name] = hist.report()
    result["accepted_per_s"] = round(result["accepted_in_window"] / seconds, 2)
    result["drivers"] = [
        {k: r[k] for k in ("sent", "missed", "written_late", "scheduler_lag_ms")}
        for r in rows
    ]
    return result


async def drive_four(rate, seconds, connections, secret, spool, *, observe):
    if rate % 4 or connections % 4:
        raise ValueError("Both rate and socket count must be divisible by 4")
    ctx = multiprocessing.get_context("spawn")
    processes = []
    pipes = []
    observer = None
    with tempfile.TemporaryDirectory() as directory:
        files = [Path(directory) / str(i) for i in range(4)]
        try:
            for slot, path in enumerate(files):
                parent, worker = ctx.Pipe()
                proc = ctx.Process(
                    target=child, args=(worker, path, slot, rate, seconds, connections)
                )
                proc.start()
                worker.close()
                processes.append(proc)
                pipes.append(parent)
            ready = await asyncio.gather(*(asyncio.to_thread(p.recv) for p in pipes))
            if ready != ["ready"] * 4:
                raise RuntimeError("Generator did not open sockets")
            start = time.perf_counter() + 0.1
            epoch = time.time() + (start - time.perf_counter())
            for p in pipes:
                p.send(start)
            if observe:
                observer = asyncio.create_task(observe(start))
            rows = await asyncio.gather(*(asyncio.to_thread(p.recv) for p in pipes))
            if observer:
                await observer
            for path in files:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, spool)
            return merge(rows, seconds, start, epoch)
        finally:
            if observer and not observer.done():
                observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)
            for p in pipes:
                p.close()
            for proc in processes:
                proc.join(1)
                if proc.is_alive():
                    proc.terminate()
                    proc.join()
