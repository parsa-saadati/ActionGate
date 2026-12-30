"""Extra observers and explicit release barrier on the disposable network."""

import asyncio
import json
import os
import secrets
import time
from collections import Counter
from datetime import datetime

import aiohttp
import asyncpg
from app.core.sandbox import credential
from app.seed import ENVIRONMENT
from redis.asyncio import Redis

from scripts import bench_stats as stats
from scripts.load_driver import Histogram

BASE = "http://gateway:8000/v1"


class Viewers:
    """One real SSE connection and the console's debounced snapshot per operator."""

    def __init__(self, count):
        self.count = count
        self.tasks = []
        self.received = [0] * count
        self.age = Histogram()
        self.snap = Histogram()
        self.errors = Counter()
        self.recent = 0
        self.snapshots = 0
        self.totals = 0

    async def open(self, db):
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=5)
        )
        for index in range(self.count):
            key = secrets.token_urlsafe(32)
            await db.execute(
                """
             INSERT INTO sessions(environment_id,identity_ref,credential_ref,role,expires_at)
             VALUES ($1,'local-operator',$2,'operator',clock_timestamp()+interval '20 minutes')
            """,
                ENVIRONMENT,
                credential(key),
            )
            headers = {"Cookie": "ag_session=" + key}
            mode = "all" if os.getenv("AG_STREAM_ONLY") == "1" else "latest"
            feed = await self.session.get(
                BASE + "/actions/stream?mode=" + mode, headers=headers
            )
            feed.raise_for_status()
            if not (await asyncio.wait_for(feed.content.readline(), 10)).startswith(
                b": connected"
            ):
                raise RuntimeError("Missing SSE connection")
            changed = asyncio.Event()
            changed.set()
            self.tasks.append(asyncio.create_task(self.listen(feed, index, changed)))
            if os.getenv("AG_STREAM_ONLY") != "1":
                self.tasks.append(asyncio.create_task(self.refresh(headers, changed)))

    async def listen(self, feed, index, changed):
        try:
            async for line in feed.content:
                if line.startswith(b"data: "):
                    data = json.loads(line[6:])
                    self.age.add(
                        time.time()
                        - datetime.fromisoformat(data["occurred_at"]).timestamp()
                    )
                    self.received[index] += 1
                    changed.set()
            self.errors["eof"] += 1
        except (aiohttp.ClientError, OSError, ValueError, KeyError) as exc:
            self.errors[type(exc).__name__] += 1
        finally:
            feed.close()

    async def refresh(self, headers, changed):
        next_totals = 0.0
        while True:
            try:
                await asyncio.wait_for(changed.wait(), 15)
            except TimeoutError:
                pass
            await asyncio.sleep(0.35)
            changed.clear()
            started = time.perf_counter()
            try:
                async with (
                    asyncio.timeout(8),
                    self.session.get(BASE + "/console", headers=headers) as res,
                ):
                    res.raise_for_status()
                    payload = await res.json()
                    if payload["environment_id"] != str(ENVIRONMENT):
                        raise RuntimeError("Wrong console environment")
                    self.recent = max(self.recent, len(payload["items"]))
                    self.snapshots += 1
                    self.snap.add(time.perf_counter() - started)
                if payload.get("next_cursor") and time.monotonic() >= next_totals:
                    async with (
                        asyncio.timeout(8),
                        self.session.get(
                            BASE + "/console/traffic?minutes=1", headers=headers
                        ) as res,
                    ):
                        res.raise_for_status()
                        stats = await res.json()
                        if (
                            stats["environment_id"] != str(ENVIRONMENT)
                            or len(stats["buckets"]) != 60
                        ):
                            raise RuntimeError("Wrong console totals")
                        self.totals += 1
                        next_totals = time.monotonic() + 5
            except aiohttp.ClientResponseError as exc:
                self.errors["http_" + str(exc.status)] += 1
            except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                self.errors[type(exc).__name__] += 1

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.session.close()
        for result in results:
            if isinstance(result, Exception):
                raise result
        return {
            "viewers": self.count,
            "stream_only": os.getenv("AG_STREAM_ONLY") == "1",
            "feed_mode": "all" if os.getenv("AG_STREAM_ONLY") == "1" else "latest",
            "frames_at_stop": self.received,
            "event_age_ms": self.age.report(),
            "snapshots": self.snapshots,
            "totals_reads": self.totals,
            "snapshot_ms": self.snap.report(),
            "max_items": self.recent,
            "errors": dict(self.errors),
        }


class Experiment:
    def __init__(self, mode, workers, viewers):
        self.split = mode == "split"
        self.workers = workers
        self.console = Viewers(viewers)
        self.waits = Counter()
        self.reads = 0

    async def open(self, db):
        if self.split:
            async with Redis(host="redis") as redis:
                async with asyncio.timeout(30):
                    while int(await redis.get("bench:ready") or 0) != self.workers:
                        await asyncio.sleep(0.05)
                    await redis.delete("bench:ready")
        await self.console.open(db)
        self.monitor = await asyncpg.connect(
            host="postgres",
            user=os.environ["POSTGRES_USER"],
            database=os.environ["POSTGRES_DB"],
            password=os.environ["POSTGRES_PASSWORD"],
        )

        self.deadlocks = await self.monitor.fetchval(
            "SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()"
        )
        self.blocking = Counter()

    async def sample(self):
        while True:
            rows = await self.monitor.fetch("""
                SELECT application_name,coalesce(wait_event_type||'.'||wait_event,'running') AS state,
                       count(*) AS n FROM pg_stat_activity WHERE state='active'
                    AND application_name IN ('stage_worker','stage_gateway') GROUP BY 1,2
            """)
            for r in rows:
                self.waits[r["application_name"] + "." + r["state"]] += r["n"]
            if any(r["state"].startswith("Lock.") for r in rows):
                blocked = await self.monitor.fetch("""
                  SELECT a.application_name AS waiter,b.application_name AS holder,
                      CASE WHEN a.query ILIKE '%from action_requests%order by%created_at%desc%' THEN 'snapshot'
                           WHEN a.query ILIKE '%locked AS MATERIALIZED%' THEN 'save_success'
                           WHEN a.query ILIKE '%dispatch%' THEN 'dispatch' ELSE 'other' END AS task
                  FROM pg_stat_activity a
                  JOIN pg_stat_activity b ON b.pid=ANY(pg_blocking_pids(a.pid))
                  WHERE a.wait_event_type='Lock' AND a.application_name IN ('stage_worker','stage_gateway')
                      AND b.application_name IN ('stage_worker','stage_gateway')
                """)
                for pair in blocked:
                    self.blocking[
                        pair["waiter"] + "." + pair["task"] + " <- " + pair["holder"]
                    ] += 1
            self.reads += 1
            await asyncio.sleep(0.05)

    def start(self):
        self.task = asyncio.create_task(self.sample())

    async def stop_sample(self):
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        result = {"snapshots": self.reads, "active_sessions": dict(self.waits)}
        self.reads = 0
        self.waits.clear()
        return result

    async def cutoff(self, db, result, before):
        result["traffic_waits"] = await self.stop_sample()
        result["console"] = await self.console.stop()
        if not self.split:
            return before
        # All responses must have arrived and no worker may have touched this set.
        state = dict(await db.fetchrow(stats.LIGHT))
        result["before_release"] = state
        if state["backlog"] != result["http"].get(202, 0) or await db.fetchval(
            "SELECT EXISTS(SELECT 1 FROM dispatch WHERE status='claimed')"
        ):
            raise RuntimeError("Invalid isolation at the admission barrier")
        result["admission_db"] = await stats.diagnostics(db, before, True)
        await db.execute("SELECT pg_stat_statements_reset()")
        before = await stats.snapshot(db)
        self.start()
        async with Redis(host="redis") as redis:
            result["release_epoch"] = time.time()
            self.release = time.perf_counter()
            await redis.lpush("bench:release", *(["start"] * self.workers))
        return before

    async def drained(self, result):
        if self.split:
            result["release_to_empty_s"] = round(time.perf_counter() - self.release, 5)
            result["drain_waits"] = await self.stop_sample()
        result["blocking_samples"] = dict(self.blocking)
        result["deadlocks"] = (
            await self.monitor.fetchval(
                "SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()"
            )
        ) - self.deadlocks
        await self.monitor.close()


async def committed_rates(db, start, seconds, release=None):
    rows = await db.fetch(
        """
        WITH stages AS (
          SELECT version,extract(epoch FROM pg_xact_commit_timestamp(e.xmin))::float8-$1 AS t
          FROM audit_events e JOIN bench_receipts USING(action_id) WHERE event_type='action.changed'
            AND (e.version IN (1,2) OR (e.version=3 AND e.summary->>'status'='succeeded'))
        )
        SELECT version,count(*) AS n,min(t) AS first_s,max(t) AS last_s,
          percentile_disc(0.1) WITHIN GROUP (ORDER BY t) AS t10,
          percentile_disc(0.9) WITHIN GROUP (ORDER BY t) AS t90,
          count(*) FILTER(WHERE t>=0 AND t<$2) AS in_window
        FROM stages GROUP BY 1 ORDER BY 1
    """,
        start,
        seconds,
    )
    data = {}
    for row in rows:
        stage = ("admitted", "started", "succeeded")[row["version"] - 1]
        span = row["t90"] - row["t10"]
        data[stage] = {
            "n": row["n"],
            "in_window": row["in_window"],
            "first_s": round(row["first_s"], 5),
            "last_s": round(row["last_s"], 5),
            "middle_80_per_s": round(0.8 * row["n"] / span, 2) if span > 0 else None,
        }
        if release is not None and row["version"] > 1:
            if row["first_s"] < release:
                raise RuntimeError("Worker processed traffic before release")
            data[stage]["from_release_per_s"] = round(
                row["n"] / (row["last_s"] - release), 2
            )
    return data
