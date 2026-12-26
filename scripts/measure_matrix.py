"""Reproduce the measurement controls serially or summarize an existing recording."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from statistics import median

from scripts.sustained import evaluate

ORDERS = (
    ("full", "light", "off", "plain"),
    ("plain", "off", "light", "full"),
    ("light", "plain", "full", "off"),
)
BASE = [
    "--rate",
    "1200",
    "--seconds",
    "12",
    "--connections",
    "512",
    "--pending",
    "512",
    "--processes",
    "3",
    "--replicas",
    "4",
    "--lanes",
    "48",
    "--buffers-mb",
    "1024",
    "--paired",
    "--drain",
    "30",
]


def read_pair(path, mode):
    first = json.loads(path.read_text(encoding="utf-8"))
    pair = [first, first.pop("history_run")]
    for i, run in enumerate(pair):
        flags = {
            key: run[key] for key in ("within_budget", "reconciled", "all_accepted")
        }
        evaluate(run)
        valid = (
            all(run[key] == value for key, value in flags.items())
            and run["observer"] == ("light" if mode == "plain" else mode)
            and run["settings"]["profiling"] == (mode != "plain")
            and run["previous"] == 14400 * i
            and (run["rate"], run["seconds"], run["connections"]) == (1200, 12, 512)
            and run["scheduled"] == run["sent"] + run["missed"] == 14400
            and sum(run["writes_per_second"]) + run["written_late"] == run["sent"]
            and run["http"].get("202", 0) == run["final"]["accepted"]
            and run["reconciled"]
            and run["all_accepted"]
            and run["timeline"][-1]["completed"] == run["window"]["completed"]
            and len(run["samples"]) == (0 if mode == "off" else 12)
            and set(run["durability"].values()) == {"on"}
        )
        if not valid:
            raise ValueError(f"{path}, window {i + 1} is not a comparable run")
    return pair


def summary(runs):
    def stats(values, worst=max):
        return [round(median(values), 3), round(worst(values), 3)]

    return {
        "observer_sql_ms_per_window": stats(
            [sum(s["sql_ms"] for s in r["samples"]) for r in runs]
        )
        if runs[0]["samples"]
        else None,
        "receipt_p95_ms": stats([r["receipt_ms"]["p95"] for r in runs]),
        "scheduled_receipt_p95_ms": stats(
            [r["scheduled_receipt_ms"]["p95"] for r in runs]
        ),
        "completion_p95_ms": stats([r["completion_ms"]["p95"] for r in runs]),
        "completed_per_s": stats([r["completed_per_s"] for r in runs], min),
        "drain_s": stats([r["drain_s"] for r in runs]),
        "wal_bytes": stats([r["wal"]["bytes"] for r in runs]),
        "table_growth_bytes": stats([r["table_bytes"] for r in runs]),
        "seq_actions": stats(
            [r["database"]["action_requests"]["seq_tup_read"] for r in runs]
        ),
        "passed": sum(r["within_budget"] for r in runs) if runs[0]["samples"] else None,
        "services": {
            name: {
                field: stats([r["resources"][name][field] for r in runs])
                for field in ("cpu_ms_per_completed", "peak_sample_mib")
            }
            for name in runs[0]["resources"]
        },
    }


def matrix(folder, execute=False):
    results = {mode: [] for mode in ORDERS[0]}
    controls = None
    if execute:
        folder.mkdir(parents=True, exist_ok=False)
    for i, order in enumerate(ORDERS, 1):
        for mode in order:
            path = folder / f"s0-{i}-{mode}.json"
            if execute:
                flags = ["--no-profile"] if mode == "plain" else ["--observer", mode]
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "scripts.sustained",
                        *BASE,
                        *flags,
                        "--out",
                        str(path),
                    ],
                    stdout=sys.stderr,
                    check=False,
                )
                # The CLI returns 1 for a measured budget failure, including observer=off.
                if proc.returncode not in (0, 1) or not path.is_file():
                    raise RuntimeError(f"No valid recording at {path}")
            pair = read_pair(path, mode)
            for run in pair:
                settings = run["settings"].copy()
                del settings["profiling"]
                if controls is None:
                    controls = settings
                if settings != controls:
                    raise ValueError(f"Different stack settings in {path}")
            results[mode].append(pair)
    return {
        phase: {
            mode: summary([pair[index] for pair in pairs])
            for mode, pairs in results.items()
        }
        for index, phase in enumerate(("fresh", "history"))
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument(
        "--run", action="store_true", help="Run 12 disposable stacks in a new directory"
    )
    args = parser.parse_args()
    print(json.dumps(matrix(args.folder, args.run), indent=2))
