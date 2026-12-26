"""Measure the private refund service over HTTP without ActionGate or its database."""

import argparse
import asyncio
import json
import os
import socket
import time
from collections import Counter, deque
from pathlib import Path
from uuid import UUID, uuid4

import aiohttp

from scripts.load_driver import Histogram

CONTROL = "/_control/environments/10000000-0000-4000-8000-000000000001"
clock = time.perf_counter


def owner(key, count):
    # Fixed environment, one immutable routing table per run. Never randomize retries.
    return key.int % count


async def run(count, rate, seconds):
    ips = sorted(
        {x[4][0] for x in socket.getaddrinfo("chaos-upstream", 8000, socket.AF_INET)}
    )
    if len(ips) != count:
        raise RuntimeError("Unexpected simulator count")
    hosts = [f"http://{ip}:8000" for ip in ips]
    base = uuid4().int & ~0xFFFFFFFF
    headers = {
        "X-Chaos-Token": os.environ["CHAOS_TOKEN"],
        "X-Chaos-Environment": CONTROL.rsplit("/", 1)[1],
    }
    total = rate * seconds
    observed = bytearray(total)
    matched = bytearray(total)
    lag, latency = Histogram(), Histogram()
    codes = Counter()
    pending = set()
    bad = late = missed = inside = 0
    async with aiohttp.ClientSession(
        headers=headers,
        connector=aiohttp.TCPConnector(limit=512),
        timeout=aiohttp.ClientTimeout(total=20),
        trust_env=False,
    ) as session:
        for host in hosts:
            async with session.get(host + CONTROL) as res:
                if (await res.json())["operations"]:
                    raise RuntimeError("Requires a clean environment")

        sockets = [deque() for _ in ips]
        for slot, ip in enumerate(ips):
            for _ in range(256 // count // 32):
                sockets[slot].extend(
                    await asyncio.gather(
                        *(asyncio.open_connection(ip, 8000) for _ in range(32))
                    )
                )
        prefix = (
            "POST /api/refunds HTTP/1.1\r\nHost: chaos-upstream:8000\r\n"
            "Connection: keep-alive\r\nContent-Type: application/json\r\n"
            f"X-Chaos-Token: {headers['X-Chaos-Token']}\r\nX-Chaos-Environment: {headers['X-Chaos-Environment']}\r\n"
            "Idempotency-Key: "
        ).encode()

        async def receive(i, slot, reader, writer, issued):
            nonlocal bad, inside
            try:
                async with asyncio.timeout(15):
                    head = await reader.readuntil(b"\r\n\r\n")
                    length = int(
                        head.lower().split(b"content-length: ")[1].split(b"\r")[0]
                    )
                    payload = json.loads(await reader.readexactly(length))
                finished = clock()
                status = head.split()[1].decode()
                latency.add(finished - issued)
                codes[status] += 1
                if status == "200" and payload == {"refunded": 1 + i % 100}:
                    observed[i] = 1
                    inside += int(finished < start + seconds)
                else:
                    bad += 1
                sockets[slot].append((reader, writer))
            except (OSError, ValueError, EOFError, TimeoutError, IndexError):
                codes["transport"] += 1
                writer.close()

        epoch = time.time()
        start = clock()
        i = 0
        while i < total:
            due = min(total, int((clock() - start) * rate) + 1)
            while i < due:
                key = UUID(int=base + i)
                slot = owner(key, count)
                if not sockets[slot]:
                    missed += 1
                else:
                    reader, writer = sockets[slot].popleft()
                    payload = b'{"amount":%d,"currency":"USD"}' % (1 + i % 100)
                    packet = (
                        prefix
                        + str(key).encode()
                        + b"\r\nContent-Length: %d\r\n\r\n" % len(payload)
                        + payload
                    )
                    issued = clock()
                    lag.add(issued - start - i / rate)
                    late += int(issued >= start + seconds)
                    writer.write(packet)
                    task = asyncio.create_task(receive(i, slot, reader, writer, issued))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
                i += 1
            delay = start + i / rate - clock()
            await asyncio.sleep(0 if i >= total - rate * 0.002 else max(0, delay))
        if pending:
            await asyncio.gather(*pending)
        elapsed = clock() - start
        for pool in sockets:
            for _, writer in pool:
                writer.close()
        counts = []
        for slot, host in enumerate(hosts):
            async with session.get(host + CONTROL) as res:
                stats = await res.json()
                counts.append(stats["operations"])
                bad += int(stats["calls"] != stats["operations"])
            async with session.get(host + CONTROL + "/effects") as res:
                res.raise_for_status()
                async for line in res.content:
                    key, amount, currency, n = line.decode().split()
                    k = UUID(key)
                    index = k.int - base
                    if (
                        not 0 <= index < total
                        or owner(k, count) != slot
                        or matched[index]
                        or int(amount) != 1 + index % 100
                        or currency != "USD"
                        or n != "1"
                    ):
                        bad += 1
                    else:
                        matched[index] = 1
        # The timed counters exclude this replay and conflict control.
        for slot, host in enumerate(hosts):
            index = next(
                i for i, ok in enumerate(observed) if ok and (base + i) % count == slot
            )
            key = UUID(int=base + index)
            for delta, status in ((0, 200), (1, 409)):
                async with session.post(
                    host + "/api/refunds",
                    headers={"Idempotency-Key": str(key)},
                    json={"amount": index % 100 + 1 + delta, "currency": "USD"},
                ) as res:
                    bad += int(
                        res.status != status
                        or (
                            not delta
                            and res.headers.get("X-Chaos-Deduplicated") != "true"
                        )
                    )
            async with session.get(host + CONTROL) as res:
                bad += int((await res.json())["operations"] != counts[slot])
    verified = (
        not bad
        and observed == matched
        and sum(counts) == sum(observed) == codes["200"]
        and not codes["transport"]
    )
    return {
        "started_at": epoch,
        "processes": count,
        "rate": rate,
        "seconds": seconds,
        "scheduled": total,
        "sent": total - missed,
        "missed": missed,
        "late": late,
        "http": dict(codes),
        "effects": counts,
        "within_window": inside,
        "per_s": round(inside / seconds, 2),
        "duration_with_drain": round(elapsed, 4),
        "lag_ms": lag.report(),
        "response_ms": latency.report(),
        "reconciled": verified,
        "all_on_time": verified and not late and sum(counts) == total,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("sustained-target.json"))
    parser.add_argument("--inside", type=int, nargs=3, help=argparse.SUPPRESS)
    parser.add_argument("--seconds", type=int, default=12)
    parser.add_argument("--rate", type=int, default=5000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.inside:
        import uvloop

        print(json.dumps(uvloop.run(run(*args.inside))))
        return
    from scripts.check_core import ROOT, temporary_stack
    from scripts.profile_stack import profile, summary

    if not (
        1 <= args.repeats <= 5 and 1 <= args.rate <= 7500 and 5 <= args.seconds <= 60
    ):
        parser.error("Outside the local probe limits")
    rows = []
    with temporary_stack(
        replicas=0,
        measurement=True,
        access_log=False,
        sim_keys=args.rate * args.seconds,
    ) as (compose, *_):
        for i in range(args.repeats):
            for count in (1, 4) if i % 2 == 0 else (4, 1):
                compose(
                    "up",
                    "--wait",
                    "--no-deps",
                    "--force-recreate",
                    "--scale",
                    f"chaos-upstream={count}",
                    "chaos-upstream",
                )
                with profile(compose) as points:
                    raw = compose(
                        "run",
                        "--rm",
                        "--no-deps",
                        "-T",
                        "-v",
                        f"{ROOT / 'scripts'}:/app/scripts:ro",
                        "-e",
                        "CHAOS_TOKEN",
                        "gateway",
                        "python",
                        "-m",
                        "scripts.target_probe",
                        "--inside",
                        str(count),
                        str(args.rate),
                        str(args.seconds),
                        capture=True,
                    )
                row = json.loads(raw)
                row["resources"] = summary(points, row.pop("started_at"), args.seconds)
                rows.append(row)
                args.out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
                print(
                    "TARGET",
                    count,
                    row["per_s"],
                    row["missed"],
                    row["reconciled"],
                    flush=True,
                )
                if not row["reconciled"]:
                    raise RuntimeError("Inconsistent simulator effects")


if __name__ == "__main__":
    main()
