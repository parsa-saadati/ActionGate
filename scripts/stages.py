"""Isolate admission and drain, or run the full service with live console viewers."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

from scripts.check_core import temporary_stack
from scripts.profile_stack import summary
from scripts.sustained import window


def aggregate(logs, start, seconds):
    data = {}
    decoder = json.JSONDecoder()
    for payload in logs.split("AG_STAGE ")[1:]:
        (role, a, b, rows), _ = decoder.raw_decode(payload)
        if not (a >= start and b <= start + seconds):
            continue
        for key, (n, total, peak, items) in rows.items():
            dest = data.setdefault(role + "." + key, [0, 0, 0, 0])
            dest[0] += n
            dest[1] += total
            dest[2] = max(dest[2], peak)
            dest[3] += items
    return {
        name: {
            "calls": n,
            "total_ms": round(total, 3),
            "mean_ms": round(total / n, 4),
            "max_ms": round(peak, 3),
            "items": items,
        }
        for name, (n, total, peak, items) in data.items()
    }


def enrich(result, points, start, compose, args, stage):
    logs = compose(
        "logs", "--no-color", "--no-log-prefix", "gateway", "worker", capture=True
    )
    # Compose logs span both windows of a paired test.
    result["stack_refund_transport_errors"] = dict(
        Counter(re.findall(r"Refund transport uncertain \(([a-zA-Z0-9_]+)\)", logs))
    )
    result["sql_errors"] = []
    for payload in logs.split("AG_SQLSTATE ")[1:]:
        (role, at, section, code), _ = json.JSONDecoder().raw_decode(payload)
        if at >= start:
            result["sql_errors"].append(
                {
                    "role": role,
                    "second": round(at - start, 3),
                    "section": section,
                    "state": code,
                }
            )
    result["stage"] = stage
    result["driver_count"] = args.drivers
    result["traffic_timers"] = aggregate(logs, start, args.seconds)
    if stage == "split":
        release = result.pop("release_epoch")
        drain = result["release_to_empty_s"]
        result["drain_timers"] = aggregate(logs, release, drain)
        result["drain_resources"] = summary(points, release, drain)
        for block, n, seconds, label in (
            (
                "resources",
                result["window"]["stored"],
                args.seconds,
                "cpu_ms_per_admission",
            ),
            (
                "drain_resources",
                result["final"]["completed"],
                drain,
                "cpu_ms_per_completed",
            ),
        ):
            if n:
                for service in result[block].values():
                    service[label] = round(
                        service["mean_cores"] * seconds * 1000 / n, 4
                    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["split", "full"], required=True)
    parser.add_argument("--rate", type=int, default=5000)
    parser.add_argument("--seconds", type=int, default=12)
    parser.add_argument("--connections", type=int, default=4096)
    parser.add_argument("--replicas", type=int, default=4)
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--lanes", type=int, default=48)
    parser.add_argument("--pending", type=int, default=192)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--wait-ms", type=int, default=0)
    parser.add_argument("--pipeline", action="store_true")
    parser.add_argument("--viewers", type=int, choices=[0, 1, 10], default=0)
    parser.add_argument("--stream-only", action="store_true")
    parser.add_argument("--no-timers", action="store_true")
    parser.add_argument("--drivers", type=int, choices=[1, 4], default=1)
    parser.add_argument("--paired", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.observer = "light"
    args.no_profile = False
    args.drain = 120
    if not (
        1 <= args.rate <= 6000
        and 5 <= args.seconds <= 600
        and args.rate * args.seconds * (1 + int(args.paired)) <= 1_000_000
        and 1 <= args.processes <= 8
        and 1 <= args.lanes <= 128
        and 1 <= args.pending <= 8192
        and 1 <= args.batch_size <= 128
        and 0 <= args.wait_ms <= 15
        and 32 <= args.connections <= 4096
        and 1 <= args.replicas <= 8
        and args.rate % args.drivers == 0
        and args.connections % args.drivers == 0
        and (not args.stream_only or args.viewers)
        and not (args.viewers and args.stage == "split")
    ):
        parser.error("Invalid isolated workload")
    split = args.stage == "split"
    settings = {
        "replicas": args.replicas,
        "lanes": args.lanes,
        "processes": args.processes,
        "buffers_mb": 1024,
        "pending": args.pending,
        "batch_size": args.batch_size,
        "wait_ms": args.wait_ms,
        "pipeline": args.pipeline,
        "access_log": False,
        "rpm": args.rate * 72,
        "sim_keys": max(10000, args.rate * args.seconds * (1 + int(args.paired))),
        "measurement": True,
        "profiling": True,
        "stages": True,
        "gate_workers": split,
        "timers": not args.no_timers,
    }
    runs = []
    with temporary_stack(**settings) as (compose, api, chaos, _):
        previous = 0
        for i in range(1 + int(args.paired)):
            if i and split:
                compose("restart", "-t", "2", "worker")
            r = window(compose, api, chaos, settings, args, previous, stage=args.stage)
            runs.append(r)
            previous += r["final"]["stored"]
            args.out.write_text(
                json.dumps(runs, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            print(
                "STAGE",
                i,
                args.stage,
                r["http"],
                r["commits"],
                r["reconciled"],
                flush=True,
            )
            if not r["reconciled"] or not r["final"]["accepted"]:
                print(
                    "Stage failed reconciliation. Preserving this window.", flush=True
                )
                raise SystemExit(2)
            if not args.no_timers and (
                "gateway.validate" not in r["traffic_timers"]
                or (
                    "worker.claim" not in r.get("drain_timers", r["traffic_timers"])
                    and args.seconds >= 10
                )
            ):
                raise RuntimeError("Missing timer coverage")


if __name__ == "__main__":
    main()
