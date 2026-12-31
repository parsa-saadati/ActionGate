"""Fixed-rate HTTP/1.1 driver shared by the loopback probe and private Compose test."""

import asyncio
import json
import os
import time
from collections import Counter, deque
from math import ceil
from uuid import UUID, uuid4

from scripts.burst_client import AGENT, sign

clock = time.perf_counter


class Histogram:
    """Upper edges in microseconds. Resolution 10 us through 1 s, 1 ms to 60 s."""

    def __init__(self):
        self.buckets = Counter()
        self.maximum = 0

    def add(self, seconds):
        us = max(0, ceil(seconds * 1_000_000))
        step = 10 if us <= 1_000_000 else 1000 if us <= 60_000_000 else 1_000_000
        self.buckets[((us + step - 1) // step) * step] += 1
        self.maximum = max(self.maximum, us)

    def report(self):
        if not self.buckets:
            return {}
        total = self.buckets.total()
        result = {"max": self.maximum / 1000}
        seen = 0
        for edge, count in sorted(self.buckets.items()):
            seen += count
            for p in (50, 95, 99):
                if seen * 100 >= p * total:
                    result.setdefault(f"p{p}", edge / 1000)
        return result


def pulse_position(index, rate, pulse_ms):
    """Seconds from start for one sender. Every pulse has the same integer size."""
    if not pulse_ms:
        return index / rate
    size, remainder = divmod(rate * pulse_ms, 1000)
    if size < 1 or remainder or 1000 % pulse_ms:
        raise ValueError("Use complete pulses and an integer request count per sender")
    return (index // size) * pulse_ms / 1000


async def drive(
    rate,
    seconds,
    connections,
    secret,
    spool,
    *,
    probe_port=None,
    observe=None,
    partition=None,
):
    target = ("127.0.0.1", probe_port) if probe_port else ("gateway", 8000)
    agent = AGENT
    if not probe_port and os.getenv("AG_DRIVER_STREAM") == "1":
        target = ("relay", 8000)
        agent = "10000000-0000-4000-8000-000000000013"
    pulse_ms = int(os.getenv("AG_DRIVER_PULSE_MS", "0")) if agent != AGENT else 0
    pulse_position(0, rate, pulse_ms)
    idle = deque()
    for i in range(0, connections, 100):
        idle.extend(
            await asyncio.gather(
                *(
                    asyncio.open_connection(*target)
                    for _ in range(min(connections - i, 100))
                )
            )
        )
    pending = set()
    codes, failures, writes, in_window = Counter(), Counter(), Counter(), Counter()
    lag, latency, receipt, scheduled_receipt = (Histogram() for _ in range(4))
    total = rate * seconds
    busy = missed = sent = 0

    async def response(reader, writer, key, amount, planned, issued):
        nonlocal busy
        try:
            async with asyncio.timeout(60):
                head = await reader.readuntil(b"\r\n\r\n")
                status = int(head.split()[1])
                length = int(head.lower().split(b"content-length: ")[1].split(b"\r")[0])
                raw = await reader.readexactly(length)
            received = clock()
            if status == 202:
                action = UUID(json.loads(raw)["action_id"])
                spool.write(
                    f"{key}\t{action}\t{amount}\t{planned - start:.9f}\t{issued - start:.9f}\n".encode()
                )
                receipt.add(received - issued)
                scheduled_receipt.add(received - planned)
            if status == 503 and b"retry-after: 1\r\n" in head.lower():
                busy += 1
            codes[status] += 1
            if received < start + seconds:
                in_window[status] += 1
            latency.add(received - issued)
            idle.append((reader, writer))
        except (
            OSError,
            EOFError,
            ValueError,
            TimeoutError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
        ) as exc:
            failures[type(exc).__name__] += 1
            writer.close()

    epoch = time.time()
    start = clock()
    slot, stride, shift = 0, 1, 0.0
    if partition:
        pipe, slot, stride = partition
        pipe.send("ready")
        start = pipe.recv()
        shift = 0 if pulse_ms else slot / (rate * stride)
    observer = asyncio.create_task(observe(start)) if observe else None
    i = 0
    while i < total:
        if pulse_ms:
            # Boundaries are fixed to the original start. Slow pulses never
            # reset the schedule, extend the window or suppress a missed slot.
            planned = start + pulse_position(i, rate, pulse_ms)
            delay = planned - clock()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            due = min(total, i + rate * pulse_ms // 1000)
        else:
            due = min(total, int((clock() - start - shift) * rate) + 1)
        while i < due:
            if not pulse_ms:
                planned = start + i / rate + shift
            amount = 1 + (i * stride + slot) % 100
            i += 1
            if not idle:
                missed += 1
                continue
            reader, writer = idle.popleft()
            key = str(uuid4())
            packet = sign(key, amount, secret, agent).replace(
                b"Connection: close", b"Connection: keep-alive"
            )
            issued = clock()
            lag.add(issued - planned)
            try:
                writer.write(packet)
            except (OSError, RuntimeError) as exc:
                failures[type(exc).__name__] += 1
                writer.close()
                missed += 1
                continue
            sent += 1
            writes[int(issued - start)] += 1
            task = asyncio.create_task(
                response(reader, writer, key, amount, planned, issued)
            )
            pending.add(task)
            task.add_done_callback(pending.discard)
        delay = start + pulse_position(i, rate, pulse_ms) + shift - clock()
        await asyncio.sleep(0 if i >= total - rate * 0.002 else max(0, delay))
    if pending:
        await asyncio.gather(*pending)
    if observer:
        await observer
    for _, writer in idle:
        writer.close()
    await asyncio.sleep(max(0, start + seconds - clock()))
    return {
        **(
            {
                "raw_hist": {
                    "scheduler_lag_ms": lag,
                    "response_ms": latency,
                    "receipt_ms": receipt,
                    "scheduled_receipt_ms": scheduled_receipt,
                }
            }
            if partition
            else {}
        ),
        "started_at": epoch,
        "start_clock": start,
        "scheduled": total,
        "sent": sent,
        "missed": missed,
        "writes_per_second": [writes[k] for k in range(seconds)],
        "written_late": sum(v for k, v in writes.items() if k >= seconds),
        "http": dict(codes),
        "overload_503": busy,
        "transport_errors": dict(failures),
        "scheduler_lag_ms": lag.report(),
        "response_ms": latency.report(),
        "receipt_ms": receipt.report(),
        "scheduled_receipt_ms": scheduled_receipt.report(),
        "accepted_per_s": round(in_window[202] / seconds, 2),
        "accepted_in_window": in_window[202],
        "responses_in_window": in_window.total(),
    }
