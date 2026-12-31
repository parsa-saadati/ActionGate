"""Run inside the disposable Docker network created by scripts.burst only."""

import asyncio
import hmac
import json
import os
import sys
import time
from collections import Counter
from math import ceil
from uuid import uuid4

import asyncpg

AGENT = "10000000-0000-4000-8000-000000000011"
TARGET = "http://chaos-upstream:8000/api/refunds"
clock = time.perf_counter


def sign(key, amount, secret, agent=AGENT):
    body = json.dumps(
        {
            "method": "POST",
            "target_url": TARGET,
            "idempotency_key": key,
            "body": {"amount": amount, "currency": "USD"},
        }
    ).encode()
    stamp = str(int(time.time()))
    sig = hmac.digest(secret, stamp.encode() + b"." + body, "sha256").hex()
    return (
        "POST /v1/execute HTTP/1.1\r\nHost: gateway:8000\r\n"
        "Content-Type: application/json\r\nConnection: close\r\n"
        f"X-Agent-Id: {agent}\r\nX-Timestamp: {stamp}\r\n"
        f"Idempotency-Key: {key}\r\nX-Signature-256: {sig}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body


def percentiles(values):
    ordered = sorted(values)
    return {
        f"p{p}": round(ordered[ceil(len(ordered) * p / 100) - 1], 2)
        for p in (50, 95, 99)
    }


async def main(n, unique, rpm):
    db = await asyncpg.connect(
        host="postgres",
        user=os.environ["POSTGRES_USER"],
        database=os.environ["POSTGRES_DB"],
        password=os.environ["POSTGRES_PASSWORD"],
    )
    if await db.fetchval("SELECT count(*) FROM action_requests"):
        raise RuntimeError("Requires a fresh test database")
    if await db.fetchval("SELECT max_rpm FROM agents WHERE id=$1", AGENT) != rpm:
        raise RuntimeError("Unexpected quota")
    sockets = []
    # Preconnect progressively to keep DNS and TCP setup outside the burst.
    for offset in range(0, n, 100):
        sockets.extend(
            await asyncio.gather(
                *(
                    asyncio.open_connection("gateway", 8000)
                    for _ in range(min(n - offset, 100))
                )
            )
        )
    keys = [str(uuid4()) for _ in range(unique)]
    amounts = {key: 1 + (37 * i) % 100 for i, key in enumerate(keys)}
    secret = os.environ["ACTIONGATE_DEMO_KEY_1"].encode()
    packets = [
        sign(keys[i % unique], amounts[keys[i % unique]], secret) for i in range(n)
    ]
    samples = []
    replies = []
    errors = Counter()
    start = clock()
    for (_, writer), packet in zip(sockets, packets, strict=True):
        writer.write(packet)
    launch = clock() - start

    async def read(i, reader, writer):
        try:
            async with asyncio.timeout(120):
                raw = await reader.read()
            elapsed = clock() - start
            header, body = raw.split(b"\r\n\r\n", 1)
            code = int(header.split()[1])
            data = json.loads(body)
            replies.append(
                (
                    elapsed,
                    code,
                    keys[i % unique],
                    data.get("action_id"),
                    data.get("code"),
                )
            )
        except (ValueError, IndexError, OSError, TimeoutError) as e:
            errors[type(e).__name__] += 1
        finally:
            writer.close()

    async def observe():
        while True:
            row = await db.fetchrow("""
                SELECT count(*) AS stored,
                  count(*) FILTER (WHERE status='queued') AS queued,
                  count(*) FILTER (WHERE status='executing') AS executing,
                  count(*) FILTER (WHERE status='succeeded') AS succeeded
                FROM action_requests
            """)
            samples.append(
                {
                    "seconds": round(clock() - start, 3),
                    "replies": len(replies),
                    **dict(row),
                }
            )
            if (
                len(replies) + sum(errors.values()) == n
                and not row["queued"]
                and not row["executing"]
            ):
                break
            if clock() - start > 300:
                raise TimeoutError("Queue did not drain within 300 s")
            await asyncio.sleep(0.25)

    await asyncio.gather(observe(), *(read(i, *s) for i, s in enumerate(sockets)))
    elapsed = clock() - start
    rows = await db.fetch("""
        SELECT id::text, idempotency_key, status, (request->'body'->>'amount')::bigint AS amount,
          (response_body->>'refunded')::bigint AS refunded FROM action_requests
    """)
    attempts = await db.fetchval("SELECT count(*) FROM execution_attempts")
    dispatches = await db.fetchval("SELECT count(*) FROM dispatch WHERE status='done'")
    await db.close()
    by_key = {r["idempotency_key"]: r for r in rows}
    statuses = Counter(str(r[1]) for r in replies)
    latency = [r[0] * 1000 for r in replies]
    expected = min(rpm, unique)
    mismatches = sum(
        key not in by_key
        or by_key[key]["id"] != uid
        or code not in (200, 202, 409)
        or (code == 409 and reason != "in_flight")
        for _, code, key, uid, reason in replies
        if code != 429
    )
    verified = (
        not errors
        and mismatches == 0
        and len(rows) == len(by_key) == expected
        and attempts == dispatches == statuses["202"] == expected
        and statuses["429"] == max(n - rpm, 0)
        and all(
            r["status"] == "succeeded" and amounts[k] == r["amount"] == r["refunded"]
            for k, r in by_key.items()
        )
    )
    print(
        json.dumps(
            {
                "connections": len(sockets),
                "write_window_ms": round(launch * 1000, 2),
                "http": dict(statuses),
                "transport_errors": dict(errors),
                "receipt_mismatches": mismatches,
                "response_ms": percentiles(latency) if latency else {},
                "last_response_s": round(max(latency, default=0) / 1000, 3),
                "queue_drained_s": round(elapsed, 3),
                "actions": len(rows),
                "states": dict(Counter(r["status"] for r in rows)),
                "attempts": attempts,
                "finished_dispatches": dispatches,
                "refunded_usd": sum(r["refunded"] or 0 for r in rows),
                "verified": verified,
                "samples": samples,
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main(*map(int, sys.argv[1:])))
