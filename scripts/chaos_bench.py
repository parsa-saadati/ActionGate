"""Run 100 simultaneous signed submissions on a fresh two-worker installation."""

import asyncio
import json
import time
from collections import Counter
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from uuid import uuid4

import httpx

from examples.python_sdk_client import ActionGate
from scripts.check_core import CONTROL, TARGET, temporary_stack

AGENT = "10000000-0000-4000-8000-000000000011"


async def burst(url, signer):
    async with httpx.AsyncClient(
        base_url=url,
        timeout=30,
        trust_env=False,
        limits=httpx.Limits(max_connections=100),
    ) as client:
        barrier = asyncio.Barrier(100)
        shared = str(uuid4())

        async def submit(i):
            key = shared if i < 20 else str(uuid4())
            raw = json.dumps(
                {
                    "method": "DELETE" if 20 <= i < 30 else "POST",
                    "target_url": TARGET,
                    "idempotency_key": key,
                    "body": {"amount": 150 if 30 <= i < 40 else 80, "currency": "USD"},
                }
            ).encode()
            headers = signer.headers(raw) | {
                "Idempotency-Key": key,
                "Content-Type": "application/json",
            }
            await barrier.wait()
            start = time.perf_counter()
            response = await client.post("/v1/execute", content=raw, headers=headers)
            ms = (time.perf_counter() - start) * 1000
            assert response.status_code in {202, 403, 409, 200}, response.text
            return (
                response.status_code,
                response.json(),
                ms,
                float(response.headers["Server-Timing"].split("dur=")[1]),
            )

        return await asyncio.gather(*(submit(i) for i in range(100)))


def percentile(values, fraction):
    return sorted(values)[ceil(len(values) * fraction) - 1]


def single_client(api, signer):
    samples = []
    for _ in range(40):
        key = str(uuid4())
        raw = json.dumps(
            {
                "target_url": TARGET,
                "method": "POST",
                "body": {"amount": 80, "currency": "USD"},
                "idempotency_key": key,
            }
        ).encode()
        response = api.post(
            "/v1/execute",
            content=raw,
            headers=signer.headers(raw)
            | {"Idempotency-Key": key, "Content-Type": "application/json"},
        )
        assert response.status_code == 202, response.text
        samples.append(float(response.headers["Server-Timing"].split("dur=")[1]))
        time.sleep(0.25)
    return samples


def bench(api, chaos, secret):
    signer = ActionGate(api, AGENT, secret)
    chaos.put(
        CONTROL,
        json={
            "supports_idempotency": True,
            "first_attempt_only": True,
            "outcomes": ["rate_limit", "unavailable"] * 15,
            "retry_after_seconds": 1,
        },
    ).raise_for_status()
    start = time.perf_counter()
    results = asyncio.run(burst(api.base_url, signer))
    admission = time.perf_counter() - start
    codes = Counter(r[0] for r in results)
    ids = {r[1]["action_id"] for r in results}
    assert len(ids) == 81 and len({r[1]["action_id"] for r in results[:20]}) == 1
    assert codes[403] == 10 and codes[202] == 71 and codes[409] + codes[200] == 19
    assert all(r[1].get("code") == "policy_denied" for r in results[20:30])
    assert all(r[1]["status"] == "awaiting_approval" for r in results[30:40])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        stats = chaos.get(CONTROL).raise_for_status().json()
        if stats["operations"] >= 61:
            break
        time.sleep(0.1)
    else:
        raise TimeoutError(stats)
    actions = []
    for uid in ids:
        action = signer.get(uid)
        while action["status"] in {"executing", "queued"}:
            if time.monotonic() >= deadline:
                raise TimeoutError(uid)
            time.sleep(0.05)
            action = signer.get(uid)
        actions.append(action)
    elapsed = time.perf_counter() - start
    states = Counter(a["status"] for a in actions)
    attempts = Counter(
        t.get("upstream_status_code") for a in actions for t in a["attempts"]
    )
    assert states == {"succeeded": 61, "rejected": 10, "awaiting_approval": 10}, states
    assert attempts == {200: 61, 429: 15, 503: 15}, attempts
    assert stats["calls"] == 91 and stats["operations"] == 61
    recovered = sum(len(a["attempts"]) > 1 for a in actions)
    assert recovered == 30, recovered
    rtt = [r[2] for r in results]
    server = [r[3] for r in results]
    # Leave the rolling one-minute quota intact and start a separate workload.
    time.sleep(max(0, admission + 61 - elapsed))
    steady = single_client(api, signer)
    return f"""# ActionGate v1.0 · Local chaos benchmark

Measured {datetime.now(UTC).isoformat(timespec="seconds")} on Docker Compose with PostgreSQL 16, Redis 7, one gateway, two workers and the local refund simulator. The test synchronizes 100 signed HTTP POSTs at one barrier. The simulator alternates 429 and confirmed 503 for the first attempts of 30 distinct upstream operations. Each 429 requests a one-second delay.

| Measurement | Observed |
| --- | ---: |
| Incoming requests | {len(results)} |
| Unique actions | {len(ids)} |
| Same-key requests | 20 |
| Duplicate responses (409 / cached 200) | {codes[409]} / {codes[200]} |
| Accepted (202) | {codes[202]} |
| DELETE denied (403) | {codes[403]} |
| Waiting for human approval | {states["awaiting_approval"]} |
| First-attempt successes | {states["succeeded"] - recovered} |
| Recovered after injected faults | {recovered} |
| Upstream replies (429 / 503) | {attempts[429]} / {attempts[503]} |
| Upstream calls / simulated refunds | {stats["calls"]} / {stats["operations"]} |
| Burst admission handler p50 / p95 | {percentile(server, 0.50):.2f} / {percentile(server, 0.95):.2f} ms |
| HTTP round trip p50 / p95 | {percentile(rtt, 0.50):.2f} / {percentile(rtt, 0.95):.2f} ms |
| Submission batch elapsed | {admission:.2f} s |
| Batch through status verification | {elapsed:.2f} s |

After the one-minute quota window cleared, a single client submitted 40 additional signed $80 refunds over a reused HTTP connection, pausing 250 ms between requests. Admission handler p50 / p95 was **{percentile(steady, 0.50):.2f} / {percentile(steady, 0.95):.2f} ms**. These requests are excluded from the burst totals.

The handler timer includes database pool waits, signature verification, quota checks, policy evaluation and commit. The HTTP timer also includes client scheduling and loopback transport. Both stop before waiting for worker results. The 31 direct successes include the single winner from 20 requests sharing a key. The 10 pending requests are deliberately left for review. These measurements describe this run only.
"""


if __name__ == "__main__":
    with temporary_stack() as (_, api, chaos, keys):
        report = bench(api, chaos, keys[0])
    path = Path(__file__).resolve().parents[1] / "BENCHMARK.md"
    path.write_text(report, encoding="utf-8")
    print(report)
