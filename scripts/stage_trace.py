"""Disposable Compose entry points. Measure the existing coroutines, never replace their results."""

import json
import os
import time
from contextvars import ContextVar
from functools import wraps

from app import db, events, main, maintenance, worker
from app.engine import batch
from redis.asyncio import Redis
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSessionTransaction
from sqlalchemy.pool import Pool

app = main.app
role = os.environ["AG_TRACE_STAGE"]
clock = time.perf_counter
section = ContextVar("section", default="other")
batch_begin = ContextVar("batch_begin")
cycle = ContextVar("cycle", default=None)
points = {}
last = time.time()


def record(name, duration, items=1):
    global last
    row = points.setdefault(name, [0, 0.0, 0.0, 0])
    row[0] += 1
    row[1] += duration * 1000
    row[2] = max(row[2], duration * 1000)
    row[3] += items
    now = time.time()
    if now - last >= 0.5:
        # A single pipe write keeps concurrent Uvicorn processes from sharing a line.
        packet = (
            "AG_STAGE "
            + json.dumps([role, last, now, points], separators=(",", ":"))
            + "\n"
        )
        os.write(1, packet.encode("ascii"))
        points.clear()
        last = now


def measure(module, method, name):
    original = getattr(module, method)

    @wraps(original)
    async def timed(*args, **kwargs):
        begin = clock()
        token = section.set(name)
        if name == "identify":
            batch_begin.set(begin)
        elif name == "validate":
            entries = args[0]
            for entry in entries:
                record("before_identify", batch_begin.get() - entry.start)
        elif name == "cycle":
            cycle.set({})
        elif name == "finish":
            for job, _, _ in args[1]:
                if cycle.get() is not None and id(job) in cycle.get():
                    record("done_to_flush", begin - cycle.get().pop(id(job)))
        try:
            result = await original(*args, **kwargs)
            done = clock()
            items = 1
            if name == "validate":
                items = len(args[0])
            elif name == "claim":
                items = len(result)
            elif name == "finish":
                items = len(args[1])
            elif name == "call" and cycle.get() is not None:
                cycle.get()[id(result[0])] = done
            if name == "cycle" and not result:
                record("empty_cycle", done - begin)
            elif name == "claim" and not result:
                record("empty_claim", done - begin)
            else:
                record(name, done - begin, items)
            return result
        finally:
            section.reset(token)

    setattr(module, method, timed)


def install():
    old_connect = Pool.connect
    old_exit = AsyncSessionTransaction.__aexit__

    def checkout(pool):
        start = clock()
        connection = old_connect(pool)
        record(section.get() + ".checkout", clock() - start)
        return connection

    async def exit_transaction(transaction, *args):
        start = clock()
        try:
            return await old_exit(transaction, *args)
        finally:
            label = section.get()
            record(
                ("admission" if role == "gateway" and label == "other" else label)
                + ".tx_exit",
                clock() - start,
            )

    Pool.connect = checkout
    AsyncSessionTransaction.__aexit__ = exit_transaction

    @event.listens_for(Engine, "before_cursor_execute")
    def start_sql(conn, cursor, statement, parameters, context, executemany):
        context.stage_start = clock()

    @event.listens_for(Engine, "after_cursor_execute")
    def end_sql(conn, cursor, statement, parameters, context, executemany):
        label = section.get()
        if label == "store" and "INSERT INTO action_requests" in statement:
            label = "store.insert"
        record(label + ".sql", clock() - context.stage_start)

    @event.listens_for(Engine, "handle_error")
    def sql_error(context):
        state = getattr(context.original_exception, "sqlstate", None)
        if state and len(state) == 5 and state.isalnum():
            entry = [role, time.time(), section.get(), state]
            os.write(1, ("AG_SQLSTATE " + json.dumps(entry) + "\n").encode("ascii"))

    if role == "gateway":
        measure(main, "identify", "identify")
        measure(batch, "validate_batch", "validate")
        measure(batch, "consume_batch", "quota_redis")
        measure(batch, "store", "store")
        measure(batch, "rules", "policy_read")
        measure(events, "resolve", "sse_auth")
    else:
        for method, name in (
            ("claim_many", "claim"),
            ("run_once", "cycle"),
            ("finish_many", "finish"),
            ("execute_job", "call"),
            ("breaker_batch", "breaker_redis"),
        ):
            measure(worker, method, name)
        measure(maintenance, "publish", "publish")


create_engine = db.create_async_engine


def tagged_engine(*args, **kwargs):
    kwargs["connect_args"] = {"server_settings": {"application_name": "stage_" + role}}
    return create_engine(*args, **kwargs)


db.create_async_engine = tagged_engine
if os.environ["AG_TIMERS"] == "1":
    install()


async def boot():
    if os.environ["AG_GATE_WORKERS"] == "1":
        async with Redis(host="redis") as redis:
            await redis.incr("bench:ready")
            if not await redis.blpop("bench:release", timeout=300):
                raise TimeoutError("Admission gate timed out")
    await worker.main()


if __name__ == "__main__":
    import uvloop

    uvloop.run(boot())
