"""Recompute capacity and correctness gates from unmodified local stage recordings."""

import argparse
import csv
import json
from pathlib import Path

from scripts.stage_report import driver_ok
from scripts.sustained import evaluate


def audit(run, prior):
    final, window = run["final"], run["window"]
    commits, cfg = run["commits"], run["settings"]
    marked = run["reconciled"], run["within_budget"]
    evaluate(run)
    checks = {
        "flags": marked == (run["reconciled"], run["within_budget"]),
        "durability": all(
            run["durability"].get(k) == "on"
            for k in (
                "fsync",
                "synchronous_commit",
                "full_page_writes",
                "track_commit_timestamp",
            )
        ),
        "history": run["previous"] == prior,
        "traffic": run["rate"] * run["seconds"]
        == run["scheduled"]
        == run["sent"] + run["missed"],
        "responses": sum(run["http"].values())
        == run["sent"]
        == final["responses"]
        == sum(run["writes_per_second"]) + run["written_late"],
        "receipts": final["accepted"]
        == run["http"].get("202", 0)
        == commits["admitted"]["n"]
        == run["receipts"],
        "finish": commits["succeeded"]["n"] == final["completed"],
        "deadline": commits["succeeded"]["in_window"] == window["completed"]
        and commits["admitted"]["in_window"] == window["stored"]
        and window["backlog"] == window["stored"] - window["completed"],
        "timeline": len(run["timeline"]) == run["seconds"]
        and all(
            run["timeline"][-1][k] == window[k]
            for k in ("stored", "completed", "backlog")
        ),
        "isolation": cfg["gate_workers"] == (run["stage"] == "split"),
        "driver_count": run["driver_count"] == 1
        or (
            run["driver_count"] == len(run["drivers"]) == 4
            and all(
                sum(d[k] for d in run["drivers"]) == run[k]
                for k in ("sent", "missed", "written_late")
            )
        ),
    }
    if run["stage"] == "split":
        checks["barrier"] = (
            window["completed"] == 0
            and run["before_release"]["backlog"] == final["accepted"]
            and commits["started"]["in_window"] == 0
        )
    if not all(checks.values()):
        raise ValueError(
            "Inconsistent recording for "
            + ", ".join(key for key, valid in checks.items() if not valid)
        )
    console = run["console"]
    viewers = console["viewers"]
    feed_ok = not viewers or (
        len(console["frames_at_stop"]) == viewers
        and min(console["frames_at_stop"]) > 0
        and (console.get("stream_only", False) or console["snapshots"] > 0)
        and not console["errors"]
    )
    safe = (
        run["reconciled"]
        and run["deadlocks"] == 0
        and not run["sql_errors"]
        and final["backlog"] == 0
        and run["receipts"] > 0
        and feed_ok
        and commits["started"]["n"] == final["completed"]
    )
    full = run["stage"] == "full"
    return {
        "prior": prior,
        "seconds": run["seconds"],
        "rate": run["rate"],
        "stage": run["stage"],
        "drivers": run["driver_count"],
        "api": cfg["processes"],
        "workers": cfg["replicas"],
        "lanes": cfg["lanes"],
        "batch": cfg.get("batch_size", 64),
        "wait_ms": cfg.get("wait_ms", 0),
        "overlap": cfg.get("pipeline"),
        "connections": run["connections"],
        "pending": cfg["pending"],
        "timers": cfg["timers"],
        "viewers": viewers,
        "stream": console.get("feed_mode") if viewers else "",
        "sent": run["sent"],
        "missed": run["missed"],
        "late": run["written_late"],
        "scheduler_p99_ms": run["scheduler_lag_ms"]["p99"],
        "http_202": final["accepted"],
        "http_503": run["http"].get("503", 0),
        "receipt_p95_ms": run["receipt_ms"]["p95"],
        "stored_in_window": window["stored"],
        "completed_in_window": window["completed"],
        "completed_per_s": round(window["completed"] / run["seconds"], 2)
        if full
        else "",
        "drain_per_s": commits["succeeded"].get("from_release_per_s", ""),
        "cutoff_backlog": window["backlog"],
        "peak_outbox": run["peak_unpublished"],
        "final_success": final["completed"],
        "effects": run["effects"],
        "deadlocks": run["deadlocks"],
        "unconfirmed": final["accepted"] - final["completed"],
        "event_p95_ms": console["event_age_ms"].get("p95", ""),
        "schedule_ok": driver_ok(run),
        "reconciled": run["reconciled"],
        "safety_ok": safe,
        "budget": run["within_budget"] if full else "",
        "qualified": full
        and safe
        and driver_ok(run)
        and run["within_budget"]
        and run["seconds"] >= 60,
    }


def inspect(files):
    rows = []
    for path in files:
        prior = 0
        runs = json.loads(path.read_text(encoding="utf-8"))
        if not 1 <= len(runs) <= 2:
            raise ValueError(f"Expected one run or a pair in {path}")
        for run in runs:
            row = audit(run, prior)
            rows.append({"recording": path.name, **row})
            prior += run["final"]["stored"]
    return rows


def rate_summary(rows):
    """Distinguish a single qualifying window from consistent repeat measurements."""
    eligible = [r for r in rows if r["stage"] == "full" and r["seconds"] >= 60]
    passed = sorted({r["rate"] for r in eligible if r["qualified"]})
    repeated = []
    for rate in passed:
        at_rate = [r for r in eligible if r["rate"] == rate]
        if len(at_rate) >= 2 and all(r["qualified"] for r in at_rate):
            repeated.append(rate)
    return passed, repeated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--csv", type=Path)
    parser.add_argument(
        "--require-rate",
        type=int,
        help="Require a passing full window at this exact rate",
    )
    args = parser.parse_args()
    rows = inspect(sorted(args.folder.glob("*.json")))
    if not rows:
        parser.error("No recordings in folder")
    if args.csv:
        with args.csv.open("w", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(
                output, fieldnames=list(rows[0]), lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(rows)
    passed, repeated = rate_summary(rows)
    unsafe = [(r["recording"], r["prior"]) for r in rows if not r["safety_ok"]]
    print(
        json.dumps(
            {
                "windows": len(rows),
                "safety_failures": unsafe,
                "passing_rates_at_least_60s": passed,
                "all_windows_passed_at_least_twice": repeated,
                "target_30min": any(
                    r["qualified"] and r["rate"] == 5000 and r["seconds"] >= 1800
                    for r in rows
                ),
            }
        )
    )
    if unsafe:
        raise SystemExit(2)
    if args.require_rate is not None and args.require_rate not in passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
