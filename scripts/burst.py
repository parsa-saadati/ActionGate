"""Measure concurrent signed requests against a disposable, isolated Compose project."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from scripts.check_core import CONTROL, temporary_stack


def write_report(result, path):
    template = Path(__file__).with_name("burst_report.html").read_text(encoding="utf-8")
    raw = json.dumps(result, sort_keys=True).replace("<", "\\u003c")
    path.write_text(template.replace("/*RESULT*/", raw), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=5000)
    parser.add_argument(
        "--duplicates",
        type=int,
        default=0,
        help="Number of requests that reuse earlier keys",
    )
    parser.add_argument(
        "--rpm", type=int, help="Initial quota, defaults to request count"
    )
    parser.add_argument("--replicas", type=int, default=4)
    parser.add_argument("--lanes", type=int, default=6)
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--out", type=Path, default=Path("burst-result.json"))
    args = parser.parse_args()
    n = args.requests
    unique = n - args.duplicates
    rpm = n if args.rpm is None else args.rpm
    if not (1 <= unique <= n <= 10000 and rpm > 0):
        parser.error(
            "Use 1..10000 requests, at least one unique key and a positive quota"
        )
    if unique < n and rpm < n:
        parser.error(
            "Run duplicate and quota experiments separately for deterministic totals"
        )
    if not (
        1 <= args.replicas <= 8 and 1 <= args.lanes <= 12 and 1 <= args.processes <= 4
    ):
        parser.error("Use 1..8 replicas, 1..12 lanes and 1..4 API processes")
    if 15 * args.processes + args.replicas * (args.lanes + 2) > 94:
        parser.error("Reduce the connection budget for the default PostgreSQL instance")
    settings = {
        "replicas": args.replicas,
        "lanes": args.lanes,
        "processes": args.processes,
        "rpm": rpm,
    }
    script = Path(__file__).with_name("burst_client.py").read_text(encoding="utf-8")
    with temporary_stack(**settings) as (compose, api, chaos, _):
        print(f"Starting {n} signed requests with {unique} keys", flush=True)
        raw = compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "gateway",
            "python",
            "-",
            str(n),
            str(unique),
            str(rpm),
            input_text=script,
            capture=True,
        )
        result = json.loads(raw)
        stats = chaos.get(CONTROL).raise_for_status().json()
        result.update(
            measured_at=datetime.now(UTC).isoformat(timespec="seconds"),
            requests=n,
            unique_keys=unique,
            settings=settings,
            upstream_calls=stats["calls"],
            upstream_operations=stats["operations"],
            healthy=api.get("/health").status_code == 200,
        )
        result["verified"] = bool(
            result["verified"]
            and result["healthy"]
            and stats["calls"] == stats["operations"] == result["actions"]
        )
    args.out.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    write_report(result, args.out.with_suffix(".report.html"))
    print(json.dumps({k: v for k, v in result.items() if k != "samples"}, indent=2))
    if not result["verified"]:
        raise SystemExit("Reconciliation failed. Inspect the result file.")


if __name__ == "__main__":
    main()
