import json
from uuid import UUID

import pytest

from scripts.load_driver import Histogram
from scripts.parallel_load import merge
from scripts.stage_report import driver_ok, insert_cost, settings
from scripts.stages import aggregate
from scripts.target_probe import owner


def test_combine_only_whole_samples_from_the_measured_stage():
    def point(start, end, values):
        return "AG_STAGE " + json.dumps(["worker", start, end, {"claim": values}])

    logs = "\n".join(
        [
            "irrelevant log",
            point(0.7, 1.3, [2, 42, 37, 96]),
            point(1.3, 1.9, [2, 12, 8, 90]),
            point(1.5, 2, [1, 3, 3, 40]),
            point(1.9, 2.4, [1, 45, 45, 46]),
        ]
    )
    result = aggregate(logs, 1, 1)
    assert result == {
        "worker.claim": {
            "calls": 3,
            "items": 130,
            "mean_ms": 5,
            "max_ms": 8,
            "total_ms": 15,
        }
    }


def test_adjacent_process_frames_are_both_counted():
    packet = 'AG_STAGE ["gateway",1.0,1.5,{"store":[2,8,6,2]}]'
    result = aggregate(packet + packet + "\n", 0, 2)
    assert result["gateway.store"]["calls"] == 4
    assert result["gateway.store"]["mean_ms"] == 4


def test_single_environment_has_stable_ownership_and_balanced_probe_keys():
    keys = [UUID(int=(1 << 90) + i) for i in range(400)]
    for count in (1, 4):
        owners = [owner(key, count) for key in keys]
        assert owners == [owner(UUID(str(key)), count) for key in keys]
        assert all(owners.count(i) == 400 // count for i in range(count))


def test_parallel_merge_uses_global_histograms_and_counts_late_writes():
    def row(count, ms):
        hist = Histogram()
        for _ in range(count):
            hist.add(ms / 1000)
        return {
            "start_clock": 10,
            "scheduled": count,
            "sent": count,
            "missed": 0,
            "written_late": 1,
            "overload_503": 0,
            "accepted_in_window": count - 1,
            "responses_in_window": count - 1,
            "http": {202: count},
            "transport_errors": {},
            "writes_per_second": [count - 1],
            "scheduler_lag_ms": hist.report(),
            "raw_hist": {
                name: hist
                for name in (
                    "scheduler_lag_ms",
                    "receipt_ms",
                    "response_ms",
                    "scheduled_receipt_ms",
                )
            },
        }

    rows = [row(100, 2), row(1, 90), row(1, 70), row(1, 60)]
    combined = merge(rows, 1, 10, 20)
    assert combined["receipt_ms"]["p95"] == 2
    assert combined["receipt_ms"]["p99"] == 70
    assert combined["sent"] == 103 and combined["http"] == {202: 103}
    assert combined["written_late"] == 4 and combined["writes_per_second"] == [99]
    with pytest.raises(RuntimeError, match="clock"):
        merge(rows, 1, 11, 20)


def test_insert_cost_requires_complete_statement_coverage():
    statements = [
        {"relation": "insert", "rows": 20, "calls": 2, "total_ms": 10},
        {"relation": "insert", "rows": 80, "calls": 2, "total_ms": 30},
        {"relation": "actions", "rows": 500, "calls": 1, "total_ms": 500},
    ]
    assert insert_cost(statements, 101) == {}
    assert insert_cost(statements, 100) == {
        "insert_ms_per_row": 0.4,
        "insert_ms_per_batch": 10,
        "insert_rows_per_batch": 25,
    }


def test_controls_keep_the_same_arrival_and_connection_budget():
    for stage in ("split", "full"):
        baseline = settings(stage)
        multiple = settings(stage + "4")
        assert baseline["rate"] == multiple["rate"] == 5000
        assert baseline["connections"] == multiple["connections"] == 4096
    assert settings("view10") | {"stream_only": True} == settings("view10stream")


def test_scheduling_failure_is_separate_from_refund_accounting():
    row = {"missed": 0, "written_late": 0, "scheduler_lag_ms": {"p99": 100}}
    assert driver_ok(row)
    for problem in (
        {"missed": 1},
        {"written_late": 1},
        {"scheduler_lag_ms": {"p99": 101}},
    ):
        assert not driver_ok(row | problem)
