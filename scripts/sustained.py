"""Drive an isolated signed endpoint at a fixed arrival rate, then reconcile effects."""

import argparse
import json
from contextlib import nullcontext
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
    parser.add_argument("--observer", choices=("light", "full", "off"), default="light")
    parser.add_argument(
        "--paired", action="store_true", help="Repeat with history on the same stack"
    )
    parser.add_argument("--no-profile", action="store_true")
    args = parser.parse_args()
    capacity = args.rate * args.seconds * (2 if args.paired else 1)
    if not (
        1 <= args.rate <= 10000
        and 3 <= args.seconds <= 1800
        and 1 <= args.connections <= 8192
        and 1 <= args.pending <= 8192
        and 32 <= args.buffers_mb <= 2048
        and 0 <= args.drain <= 900
        and capacity <= 1_000_000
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
        "rpm": args.rate * 72,
        "sim_keys": max(10000, capacity),
        "measurement": True,
        "profiling": not args.no_profile,
    }

    with temporary_stack(**settings) as (compose, api, chaos, _):
        result = window(compose, api, chaos, settings, args, 0)
        if args.paired and result["all_accepted"]:
            result["history_run"] = window(
                compose, api, chaos, settings, args, result["scheduled"]
            )
    args.out.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if not result["within_budget"] or (
        args.paired and not result.get("history_run", {}).get("within_budget")
    ):
        raise SystemExit(1)


def window(compose, api, chaos, settings, args, previous, *, stage=None):
    print(f"Starting {args.rate}/s for {args.seconds}s, history {previous}", flush=True)
    with nullcontext([]) if args.no_profile else profile(compose) as points:
        raw = compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--volume",
            *([f"{ROOT / 'scripts'}:/app/scripts:ro", "--volume"] if not stage else []),
            "/tmp",
            "-e",
            "CHAOS_TOKEN",
            *(
                [
                    "-e",
                    f"AG_DRIVERS={args.drivers}",
                    "-e",
                    f"AG_STREAM_ONLY={int(args.stream_only)}",
                ]
                if stage
                else []
            ),
            "gateway",
            "python",
            "-m",
            "scripts.sustained_client",
            *map(
                str,
                (
                    args.rate,
                    args.seconds,
                    args.connections,
                    args.drain,
                    args.observer,
                    previous,
                    int(settings["profiling"]),
                    settings["rpm"],
                ),
            ),
            *([stage, str(args.replicas), str(args.viewers)] if stage else []),
            capture=True,
        )
    result = json.loads(raw)
    start = result.pop("started_at")
    result["resources"] = summary(points, start, args.seconds)
    if stage:
        from scripts.stages import enrich

        enrich(result, points, start, compose, args, stage)
    for service in result["resources"].values():
        if result["completed_per_s"]:
            service["cpu_ms_per_completed"] = round(
                1000 * service["mean_cores"] / result["completed_per_s"], 4
            )
    upstream = chaos.get(CONTROL).raise_for_status().json()
    result.update(
        measured_at=datetime.now(UTC).isoformat(timespec="seconds"),
        settings=settings,
        rate=args.rate,
        seconds=args.seconds,
        connections=args.connections,
        observer=args.observer,
        previous=previous,
        drain_limit_s=args.drain,
        upstream_calls=upstream["calls"] - previous,
        upstream_operations=upstream["operations"] - previous,
        healthy=api.get("/health").status_code == 200,
    )
    evaluate(result)
    print(
        json.dumps(
            {
                k: result[k]
                for k in (
                    "previous",
                    "reconciled",
                    "within_budget",
                    "http",
                    "missed",
                    "written_late",
                    "receipt_ms",
                    "completed_per_s",
                    "effect_mismatches",
                    "window",
                )
            }
        ),
        flush=True,
    )
    return result


def evaluate(result):
    final = result["final"]
    result["reconciled"] = bool(
        result["healthy"]
        and not result["transport_errors"]
        and not result["receipt_mismatches"]
        and not result["effect_mismatches"]
        and not result["invalid_attempts"]
        and not result["invalid_dispatches"]
        and not result["invalid_events"]
        and not result["invalid_timestamps"]
        and not final["unpublished"]
        and final["stored"]
        == final["accepted"]
        == final["completed"]
        == result["upstream_calls"]
        == result["upstream_operations"]
        == result["effects"]
        == result["receipts"]
        == result["finished_dispatches"]
        == result["attempts"]
        and result["timed_commits"] == 2 * final["stored"]
        and result["events"] == 3 * final["stored"]
        and final["responses"] == result["sent"]
    )
    result["all_accepted"] = (
        result["reconciled"]
        and not result["missed"]
        and final["accepted"] == result["scheduled"]
    )
    result["kept_up"] = (
        result["all_accepted"]
        and result["window"]["completed"] >= 0.99 * result["scheduled"]
        and result["scheduler_lag_ms"]["p99"] <= 100
    )
    tail = [
        p["backlog"]
        for p in result["timeline"]
        if p["seconds"] >= result["seconds"] * 0.5
    ]
    result["tail_backlog_change"] = tail[-1] - tail[0]
    peak = max((p["unpublished"] for p in result["samples"]), default=None)
    result["peak_unpublished"] = peak
    result["outbox_within_budget"] = (
        len(result["samples"]) == result["seconds"]
        and peak is not None
        and peak <= 3 * result["rate"]
    )
    result["within_budget"] = (
        result["kept_up"]
        and result["outbox_within_budget"]
        and result["receipt_ms"]["p95"] < 200
        and not result["written_late"]
        and len(tail) >= 2
        and tail[-1] - tail[0] <= result["rate"] * 0.2
        and result["window"]["backlog"] <= result["rate"] * 0.5
    )


if __name__ == "__main__":
    main()
