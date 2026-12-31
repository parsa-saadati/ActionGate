"""Archive the missed schedule and prevent a pilot from qualifying as a soak."""

import json
from pathlib import Path

import pytest

from scripts.stream_check import evaluate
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
