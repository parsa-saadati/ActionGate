"""Archive the missed schedule and prevent a pilot from qualifying as a soak."""

import json
from pathlib import Path

import pytest

from scripts.stream_check import evaluate, minutes
from scripts.stream_local import NAMES, generate, settings

ARCHIVE = Path(__file__).resolve().parents[2] / "docs" / "stream" / "results"


def load(name="stream-wide"):
    return json.loads((ARCHIVE / f"{name}.json").read_text(encoding="utf-8"))


def test_reconciled_short_window_requires_an_independent_long_run():
    ok = load()
    checks = evaluate(ok)
    assert (
        checks == ok["checks"] and checks["short_gate"] and not checks["sustained_5000"]
    )
    ok["http"] = {202: 300000}
    assert evaluate(ok) == checks
    failed = load("stream-first")
    actual = evaluate(failed)
    assert failed["missed"] == 1527 and actual["reconciled"]
    assert not actual["schedule"] and not actual["all_accepted"]
    assert not actual["short_gate"]
    assert {k for k in actual if actual[k] != failed["checks"][k]} == {
        "deadline",
        "reconciled",
    }


@pytest.mark.parametrize(
    "category",
    [
        "claims",
        "receiver_keys",
        "results",
        "successes",
        "distinct_upstream",
        "receipts",
        "joined",
    ],
)
def test_missing_link_fails_the_audit(category):
    r = load()
    r["audit"][category] -= 1
    assert not evaluate(r)["reconciled"]
    assert not evaluate(r)["short_gate"]


def test_outbox_latency_and_transport_are_independent_gates():
    r = load()
    r["receipt_ms"]["p95"] = 200
    r["samples"][0]["unpublished"] = 15001
    r["transport_errors"] = {"Timeout": 1}
    r["durability"]["fsync"] = "off"
    r["timeline"][-1]["completed"] -= 10000
    r["timeline"][-1]["backlog"] += 10000
    checks = evaluate(r)
    assert not any(
        checks[x]
        for x in (
            "latency",
            "publisher",
            "all_accepted",
            "durable",
            "deadline",
            "queue",
        )
    )


def test_private_launcher_keeps_independent_keys_across_runs(tmp_path):
    path = tmp_path / ".env.stream"
    generate(path, 18181, 100)
    cfg = settings(path)
    assert cfg["AG_ORIGIN"] == "http://127.0.0.1:18181"
    assert len({cfg[key] for key in NAMES}) == len(NAMES)
    with pytest.raises(FileExistsError):
        generate(path, 19000, 200)
    assert settings(path) == cfg
    path.write_text(path.read_text().replace("127.0.0.1", "other.invalid"))
    with pytest.raises(ValueError, match="origin"):
        settings(path)


def test_minutes_distinguish_uncommitted_traffic_from_committed_backlog():
    r = load("stream-soak")
    rows = list(minutes(r))
    assert len(rows) == 30
    end = r["timeline"][-1]
    assert sum(row["writes"] for row in rows) == r["sent"] == 9_000_000
    for col, source in (("committed", "stored"), ("completed", "completed")):
        assert sum(row[col] for row in rows) == end[source]
    assert rows[-1]["backlog_at_end"] == 124
    assert rows[-1]["cumulative_writes_minus_stored"] == r["http"]["503"] + 136
    assert min(row["min_writes_per_s"] for row in rows) == min(r["writes_per_second"])
    assert max(row["peak_unpublished"] for row in rows) == 7760
    assert not evaluate(r)["sustained_5000"]


def test_pulses_use_the_same_clock_for_the_entire_window():
    from scripts.load_driver import pulse_position

    positions = [pulse_position(i, 1250, 20) for i in range(1250)]
    assert positions == [i / 50 for i in range(50) for _ in range(25)]
    assert pulse_position(1250 * 1800 - 1, 1250, 20) == 1799.98
    assert pulse_position(1250 * 1800, 1250, 20) == 1800
    assert pulse_position(1, 1250, 0) == 0.0008
    with pytest.raises(ValueError):
        pulse_position(1, 1234, 20)


def test_all_accepted_but_late_traffic_is_not_sustained():
    r = load("stream-final")
    checks = evaluate(r)
    assert checks == r["checks"]
    assert r["http"] == {"202": 9_000_000}
    assert r["written_late"] == 11 and sum(r["writes_per_second"]) == 8_999_989
    assert checks["reconciled"] and checks["all_accepted"]
    assert not checks["schedule"] and not checks["sustained_5000"]


def test_saturation_of_a_paced_client_is_still_a_failure():
    # Filename denotes the attempted qualification. All issued requests
    # succeeded, but the client exhausted the available sockets.
    r = load("stream-qualified")
    checks = evaluate(r)
    assert checks == r["checks"] and r["pulse_ms"] == 20
    assert r["http"] == {"202": 8_979_287}
    assert r["missed"] == 20_713 and r["writes_per_second"][930] == 0
    assert not checks["schedule"] and not checks["sustained_5000"]
    assert checks["reconciled"]
