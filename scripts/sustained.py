"""Drive an isolated signed endpoint at a fixed arrival rate, then reconcile effects."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from scripts.check_core import CONTROL, ROOT, temporary_stack
from scripts.profile_stack import profile, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rate", type=int, default=5000)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--connections", type=int, default=4096)
    parser.add_argument("--pending", type=int, default=128)
    parser.add_argument("--buffers-mb", type=int, default=128)
    parser.add_argument("--drain", type=int, default=120)
    parser.add_argument("--replicas", type=int, default=4)
    parser.add_argument("--lanes", type=int, default=24)
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--access-log", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("sustained-result.json"))
    args = parser.parse_args()
    if not (
        1 <= args.rate <= 10000
        and 3 <= args.seconds <= 180
        and 1 <= args.connections <= 8192
        and 1 <= args.pending <= 8192
        and 32 <= args.buffers_mb <= 2048
        and 0 <= args.drain <= 900
        and args.rate * args.seconds <= 600000
        and 1 <= args.lanes <= 48
        and 1 <= args.processes <= 4
        and 1 <= args.replicas <= 8
    ):
        parser.error("Check rate, duration, pool size and workload limits")
    settings = {
        "access_log": args.access_log,
        "pending": args.pending,
        "buffers_mb": args.buffers_mb,
        "replicas": args.replicas,
        "lanes": args.lanes,
        "processes": args.processes,
        "rpm": args.rate * args.seconds,
    }
    with temporary_stack(**settings) as (compose, api, chaos, _):
        print(f"Starting {args.rate}/s for {args.seconds}s", flush=True)
        with profile(compose) as points:
            raw = compose(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--volume",
                f"{ROOT / 'scripts'}:/app/scripts:ro",
                "gateway",
                "python",
                "-m",
                "scripts.sustained_client",
                *map(str, (args.rate, args.seconds, args.connections, args.drain)),
                capture=True,
            )
        result = json.loads(raw)
        result["resources"] = summary(points, result.pop("started_at"), args.seconds)
        upstream = chaos.get(CONTROL).raise_for_status().json()
        result.update(
            measured_at=datetime.now(UTC).isoformat(timespec="seconds"),
            settings=settings,
            rate=args.rate,
            seconds=args.seconds,
            connections=args.connections,
            drain_limit_s=args.drain,
            upstream_calls=upstream["calls"],
            upstream_operations=upstream["operations"],
            healthy=api.get("/health").status_code == 200,
        )
    final = result["final"]
    result["reconciled"] = bool(
        result["healthy"]
        and not result["transport_errors"]
        and not result["receipt_mismatches"]
        and not result["invalid_attempts"]
        and not result["invalid_dispatches"]
        and not result["invalid_events"]
        and not final["unpublished"]
        and final["stored"]
        == final["accepted"]
        == final["completed"]
        == result["upstream_calls"]
        == result["upstream_operations"]
        == result["finished_dispatches"]
        == result["attempts"]
        and result["events"] == 3 * final["stored"]
        and final["responses"] == result["sent"]
    )
    result["all_accepted"] = (
        result["reconciled"] and final["accepted"] == result["scheduled"]
    )
    # A growing queue can eventually drain even when the arrival rate is unsustainable.
    result["kept_up"] = (
        result["all_accepted"]
        and result["window"]["completed"] >= 0.99 * result["scheduled"]
        and result["scheduler_lag_ms"]["p99"] <= 100
    )
    tail = [
        p["backlog"]
        for p in result["samples"]
        if args.seconds * 0.5 <= p["seconds"] <= args.seconds + 0.5
    ]
    result["tail_backlog_change"] = tail[-1] - tail[0] if tail else None
    result["peak_unpublished"] = max(p["unpublished"] for p in result["samples"])
    # One second of expected event production at the offered rate. Draining
    # a large outbox after the load stops must not mask a stalled relay.
    result["outbox_within_budget"] = result["peak_unpublished"] <= 3 * args.rate
    result["within_budget"] = (
        result["kept_up"]
        and result["outbox_within_budget"]
        and result["receipt_ms"]["p95"] < 200
        and not result["written_late"]
        and len(tail) >= 2
        and tail[-1] - tail[0] <= args.rate * 0.2
        and result["window"]["backlog"] <= args.rate * 0.5
    )
    args.out.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                k: v
                for k, v in result.items()
                if k not in ("samples", "writes_per_second")
            },
            indent=2,
        )
    )
    if not result["within_budget"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
