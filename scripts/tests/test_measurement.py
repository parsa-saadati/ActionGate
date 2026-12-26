import asyncio
import io
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import burst_client, load_driver
from scripts.bench_audit import timeline
from scripts.sustained import evaluate


def test_histogram_nearest_rank_and_resolution():
    histogram = load_driver.Histogram()
    assert histogram.report() == {}
    for value in [0.000039] * 95 + [1.00011] * 4 + [61.1]:
        histogram.add(value)
    assert histogram.report() == {"p50": 0.04, "p95": 0.04, "p99": 1001, "max": 61100}
    assert len(histogram.buckets) == 3


def test_cutoff_excludes_drain_and_preserves_silent_seconds():
    points = timeline({0: (20, 14), 2: (1, 4), 3: (0, 3)}, 3)
    assert [p["backlog"] for p in points] == [6, 6, 3]
    assert points[-1]["completed"] == 18


def sample():
    return {
        "rate": 100,
        "seconds": 3,
        "scheduled": 300,
        "sent": 300,
        "missed": 0,
        "written_late": 0,
        "healthy": True,
        "transport_errors": {},
        "receipt_mismatches": 0,
        "effect_mismatches": 0,
        "invalid_attempts": 0,
        "invalid_dispatches": 0,
        "invalid_events": 0,
        "invalid_timestamps": 0,
        "receipts": 300,
        "effects": 300,
        "attempts": 300,
        "events": 900,
        "timed_commits": 600,
        "upstream_calls": 300,
        "upstream_operations": 300,
        "finished_dispatches": 300,
        "final": {
            "unpublished": 0,
            "stored": 300,
            "accepted": 300,
            "completed": 300,
            "responses": 300,
        },
        "window": {"completed": 298, "backlog": 2},
        "receipt_ms": {"p95": 120},
        "scheduler_lag_ms": {"p99": 2},
        "samples": [{"unpublished": 5} for _ in range(3)],
        "timeline": timeline({0: (100, 99), 1: (100, 100), 2: (100, 99)}, 3),
    }


@pytest.mark.parametrize(
    "field",
    [
        "receipt_mismatches",
        "effect_mismatches",
        "invalid_timestamps",
        "invalid_dispatches",
        "invalid_attempts",
        "invalid_events",
    ],
)
def test_any_key_or_event_failure_overrides_equal_totals(field):
    data = sample()
    evaluate(data)
    assert data["within_budget"]
    data[field] = 1
    evaluate(data)
    assert not data["reconciled"] and not data["within_budget"]


@pytest.mark.parametrize(
    "patch",
    [
        {"window": {"completed": 270, "backlog": 30}},
        {"samples": []},
        {"samples": [{"unpublished": 0}]},
        {"samples": [{"unpublished": 301}] * 3},
        {"written_late": 1},
        {"scheduler_lag_ms": {"p99": 101}},
        {"receipt_ms": {"p95": 200}},
    ],
)
def test_final_success_does_not_hide_bad_measurement(patch):
    data = sample() | patch
    evaluate(data)
    assert data["reconciled"] and not data["within_budget"]


def test_clean_subset_does_not_certify_an_overloaded_run():
    data = sample()
    data.update(scheduled=301, sent=301, http={"202": 300, "503": 1}, overload_503=1)
    data["final"]["responses"] = 301
    evaluate(data)
    assert data["reconciled"]
    assert not data["all_accepted"] and not data["within_budget"]


def test_client_cannot_replace_missed_arrivals_with_successes():
    data = sample() | {"scheduled": 301, "missed": 1}
    evaluate(data)
    assert data["reconciled"] and not data["within_budget"]


@pytest.mark.asyncio
async def test_signing_stays_fresh_across_five_minutes(monkeypatch):
    stamps = []
    now = 0
    real_sleep = asyncio.sleep

    async def sleep(delay):
        nonlocal now
        now += max(0, delay)
        await real_sleep(0)

    class Socket:
        def write(self, packet):
            stamps.append(int(packet.split(b"X-Timestamp: ")[1].split(b"\r")[0]))
            self.body = json.dumps(
                {"action_id": str(uuid4()), "status": "queued"}
            ).encode()

        async def readuntil(self, _):
            return f"HTTP/1.1 202 Accepted\r\nContent-Length: {len(self.body)}\r\n\r\n".encode()

        async def readexactly(self, n):
            return self.body[:n]

        def close(self):
            pass

    async def connect(*_):
        conn = Socket()
        return conn, conn

    monkeypatch.setattr(load_driver, "clock", lambda: now)
    monkeypatch.setattr(burst_client, "time", SimpleNamespace(time=lambda: now + 1000))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    spool = io.BytesIO()
    result = await load_driver.drive(1, 305, 1, b"test", spool)
    assert result["sent"] == 305 and result["missed"] == 0
    assert stamps == list(range(1000, 1305))
    assert len(spool.getvalue().splitlines()) == 305
