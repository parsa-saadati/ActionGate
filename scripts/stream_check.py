"""Recompute gates from the complete measurement, without running any services."""

import argparse
import csv
import json
from pathlib import Path


def evaluate(r):
    rate, seconds = r["rate"], r["seconds"]
    n = rate * seconds
    t = r["timeline"]
    end = t[-1]
    samples = r["samples"]
    a = r["audit"]
    codes = {str(k): v for k, v in r["http"].items()}
    accepted = codes.get("202", 0)
    checks = {
        "durable": all(
            r["durability"].get(k) == "on"
            for k in (
                "synchronous_commit",
                "fsync",
                "full_page_writes",
                "track_commit_timestamp",
            )
        ),
        "schedule": r["scheduled"] == r["sent"] == sum(r["writes_per_second"]) == n
        and len(r["writes_per_second"]) == seconds
        and r["missed"] == r["written_late"] == 0
        and r["scheduler_lag_ms"]["p99"] <= 100
        and len(r["drivers"]) == 4
        and all(
            sum(x[k] for x in r["drivers"]) == r[k]
            for k in ("sent", "missed", "written_late")
        ),
        "all_accepted": codes == {"202": n} and not r["transport_errors"],
        "latency": 0 < r["receipt_ms"].get("p95", 0) < 200,
        "reconciled": accepted > 0
        and not any(r["final"].values())
        and a["uncertain"] == a["fallback_actions"] == a["mismatches"] == 0
        and all(
            a[k] == accepted
            for k in (
                "receipts",
                "receiver_keys",
                "reservations",
                "claims",
                "results",
                "successes",
                "joined",
                "distinct_upstream",
            )
        )
        and r["receiver"]["effects"] == r["receiver"]["calls"] == accepted,
        "deadline": len(t) == seconds
        and all(
            row["seconds"] == i + 1
            and 0 <= row["completed"] <= row["stored"] <= accepted
            and row["backlog"] == row["stored"] - row["completed"]
            and (
                i == 0
                or (
                    row["stored"] >= t[i - 1]["stored"]
                    and row["completed"] >= t[i - 1]["completed"]
                )
            )
            for i, row in enumerate(t)
        )
        and end["completed"] >= 0.99 * n,
        "queue": end["backlog"] <= rate * 0.5
        and end["backlog"] - t[seconds // 2 - 1]["backlog"] <= rate * 0.2,
        "publisher": len(samples) == seconds
        and all(
            0 <= s["unpublished"] <= rate * 3 and abs(s["at"] - i - 1) < 1
            for i, s in enumerate(samples)
        ),
    }
    passed = all(checks.values())
    return {
        **checks,
        "short_gate": passed and seconds >= 60,
        "sustained_5000": passed and rate == 5000 and seconds >= 1800,
    }


def summary(r):
    return {
        "rate": r["rate"],
        "seconds": r["seconds"],
        "pulse_ms": r.get("pulse_ms", 0),
        "connections": r["connections"],
        "http": r["http"],
        "missed": r["missed"],
        "late": r["written_late"],
        "p95_ms": r["receipt_ms"].get("p95"),
        "scheduler_p99_ms": r["scheduler_lag_ms"]["p99"],
        "window": r["timeline"][-1],
        "peak_unpublished": max(x["unpublished"] for x in r["samples"]),
        "audit": r["audit"],
        "checks": evaluate(r),
    }


def minutes(data):
    previous = {"stored": 0, "completed": 0}
    written = 0
    for start in range(0, data["seconds"], 60):
        stop = min(start + 60, data["seconds"])
        end = data["timeline"][stop - 1]
        sample = data["samples"][start:stop]
        writes = data["writes_per_second"][start:stop]
        written += sum(writes)
        yield {
            "second": stop,
            "seconds_in_bucket": stop - start,
            "writes": sum(writes),
            "min_writes_per_s": min(writes),
            "max_writes_per_s": max(writes),
            "cumulative_writes_minus_stored": written - end["stored"],
            "committed": end["stored"] - previous["stored"],
            "completed": end["completed"] - previous["completed"],
            "backlog_at_end": end["backlog"],
            "peak_committed_backlog": max(
                r["backlog"] for r in data["timeline"][start:stop]
            ),
            "peak_leased": max(r["pending"] for r in sample),
            "peak_unpublished": max(r["unpublished"] for r in sample),
        }
        previous = end


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("files", nargs="+", type=Path)
    p.add_argument("--require-sustained", action="store_true")
    p.add_argument("--minutes", type=Path, help="Export per-minute committed activity")
    args = p.parse_args()
    table = []
    sustained = False
    for path in args.files:
        data = json.loads(path.read_text(encoding="utf-8"))
        out = summary(data)
        if data["checks"] != out["checks"]:
            raise SystemExit(f"Gate mismatch in {path}")
        print(path.name, json.dumps(out))
        sustained |= out["checks"]["sustained_5000"]
        table.extend({"recording": path.name, **row} for row in minutes(data))
    if args.minutes:
        with args.minutes.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(table[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(table)
    if args.require_sustained and not sustained:
        raise SystemExit(1)
