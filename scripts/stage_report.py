"""Audit and summarize the Step 1 recordings. Reproduction is opt-in and serial."""

import argparse
import csv
import json
import subprocess
import sys
from pathlib import Path
from statistics import median

from scripts.sustained import evaluate

ORDERS = (
    ("split", "full", "view0", "view1", "view10", "full4", "split4", "control"),
    ("control", "view10", "view1", "view0", "full", "split", "split4", "full4"),
    ("view1", "view0", "split", "control", "full", "view10", "full4", "split4"),
)


def settings(case):
    stream = case == "view10stream"
    return {
        "stream_only": stream,
        "stage": "split" if case.startswith("split") else "full",
        "drivers": 4 if case.endswith("4") else 1,
        "rate": 1200 if case.startswith("view") else 5000,
        "viewers": int(case[4:].removesuffix("stream"))
        if case.startswith("view")
        else 0,
        "connections": 512 if case.startswith("view") else 4096,
        "paired": not case.endswith("4"),
        "no_timers": case == "control",
    }


def reproduce(folder):
    folder.mkdir(parents=True, exist_ok=False)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.target_probe",
            "--out",
            str(folder / "s1-direct.json"),
        ],
        check=True,
    )
    schedule = [(i, case) for i, order in enumerate(ORDERS, 1) for case in order]
    schedule.extend((i, "view10stream") for i in range(1, 4))
    for i, case in schedule:
        run_case(folder, i, case)

    subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.probe",
            "--rates",
            "6000",
            "--seconds",
            "8",
            "--connections",
            "512",
            "--repeats",
            "3",
            "--out",
            str(folder / "s1-generator.json"),
        ],
        check=True,
    )
    run_case(folder, 4, "view10")


def run_case(folder, i, case):
    cmd = [
        sys.executable,
        "-m",
        "scripts.stages",
        "--out",
        str(folder / f"s1-{i}-{case}.json"),
    ]
    for key, value in settings(case).items():
        flag = "--" + key.replace("_", "-")
        if isinstance(value, bool):
            if value:
                cmd.append(flag)
        else:
            cmd.extend([flag, str(value)])
    result = subprocess.run(cmd, check=False)
    # A strict product failure is evidence. Keep it and continue independent stacks.
    if result.returncode not in (0, 2) or not (folder / f"s1-{i}-{case}.json").exists():
        result.check_returncode()
        raise RuntimeError(f"No recording for {case}")


def check(run, case, previous):
    expected = settings(case)
    config = run["settings"]
    phases = run["commits"]
    final = run["final"]
    status = run["http"]
    split = expected["stage"] == "split"
    recorded = (run["reconciled"], run["within_budget"])
    evaluate(run)
    ok = (
        run["stage"] == expected["stage"]
        and run.get("driver_count", 1) == expected["drivers"]
        and run["console"]["viewers"] == expected["viewers"]
        and run["console"].get("stream_only", False) == expected["stream_only"]
        and run["connections"] == expected["connections"]
        and run["rate"] == expected["rate"]
        and run["seconds"] == 12
        and run["previous"] == previous
        and run["scheduled"] == run["rate"] * run["seconds"]
        and config["timers"] != expected["no_timers"]
        and config["gate_workers"] == split
        and config["profiling"]
        and (
            config["processes"],
            config["replicas"],
            config["lanes"],
            config["pending"],
            config["buffers_mb"],
        )
        == (4, 4, 48, 192, 1024)
        and config["rpm"] == 72 * run["rate"]
        and set(run["durability"].values()) == {"on"}
        and run["scheduled"] == run["sent"] + run["missed"]
        and sum(run["writes_per_second"]) + run["written_late"]
        == run["sent"]
        == sum(status.values())
        and recorded == (run["reconciled"], run["within_budget"])
        and final["stored"] == run["receipts"] == final["accepted"]
        and final["completed"] == phases["succeeded"]["n"]
        and (run["reconciled"] or (not run["within_budget"] and "outcomes" in run))
        and final["accepted"] == status.get("202", 0) > 0
        and status.get("503", 0) == run["overload_503"]
        and all(
            phases[label]["n"] == final["accepted"] for label in ("admitted", "started")
        )
        and phases["admitted"]["in_window"] == run["window"]["stored"]
        and phases["succeeded"]["in_window"] == run["window"]["completed"]
    )
    if "outcomes" in run:
        confirmed = sum(x["n"] for x in run["outcomes"] if x["status"] == "succeeded")
        ok = (
            ok
            and confirmed == final["completed"]
            and sum(x["n"] for x in run["outcomes"]) == final["accepted"]
            and sum(x["destination_effects"] for x in run["outcomes"]) == run["effects"]
        )
    if split:
        ok = (
            ok
            and phases["started"]["in_window"] == phases["succeeded"]["in_window"] == 0
            and (
                run["before_release"]["backlog"]
                == run["before_release"]["unpublished"]
                == final["accepted"]
            )
        )
    if expected["drivers"] > 1:
        ok = ok and sum(r["sent"] for r in run["drivers"]) == run["sent"]
    if not ok:
        raise ValueError(
            f"Unverified accounting or settings for {case} after {previous} actions"
        )


def driver_ok(run):
    return (
        not run["missed"]
        and not run["written_late"]
        and run["scheduler_lag_ms"]["p99"] <= 100
    )


def insert_cost(statements, stored):
    # The profile is truncated to the top 15 query ids. Require coverage before normalizing.
    writes = [row for row in statements if row["relation"] == "insert"]
    calls = sum(row["calls"] for row in writes)
    rows = sum(row["rows"] for row in writes)
    ms = sum(row["total_ms"] for row in writes)
    if not calls or not rows or rows != stored:
        return {}
    return {
        "insert_ms_per_row": ms / rows,
        "insert_ms_per_batch": ms / calls,
        "insert_rows_per_batch": rows / calls,
    }


def metrics(run):
    g = run["traffic_timers"]
    w = run.get("drain_timers", g)
    split = run["stage"] == "split"
    views = run["console"]
    span = run["seconds"]
    data = {
        "unconfirmed": run["final"]["accepted"] - run["final"]["completed"],
        "deadlocks": run.get("deadlocks"),
        "sent": run["sent"],
        "missed": run["missed"],
        "late": run["written_late"],
        "scheduler_p99_ms": run["scheduler_lag_ms"]["p99"],
        "http_202": run["http"]["202"],
        "http_503": run["http"].get("503", 0),
        "admitted_per_s": run["window"]["stored"] / span,
        "receipt_p95_ms": run["receipt_ms"]["p95"],
        "scheduled_receipt_p95_ms": run["scheduled_receipt_ms"]["p95"],
        "worker_start_per_s": run["commits"]["started"].get(
            "from_release_per_s", run["commits"]["started"]["in_window"] / span
        ),
        "completed_per_s": run["commits"]["succeeded"].get(
            "from_release_per_s", run["completed_per_s"]
        ),
        "middle_80_per_s": run["commits"]["succeeded"]["middle_80_per_s"],
        "drain_s": run.get("release_to_empty_s", run["drain_s"]),
        "upstream_mean_ms": run["mean_upstream_ms"],
        "peak_outbox": run["peak_unpublished"],
        "wal_per_action": (
            run["wal"]["bytes"]
            + run.get("admission_db", {}).get("wal", {}).get("bytes", 0)
        )
        / run["final"]["stored"],
    }
    data.update(
        insert_cost(run.get("admission_db", run)["statements"], run["final"]["stored"])
    )
    if not split:
        data.update(
            queue_mean_ms=1000 * run["mean_queue_seconds"],
            completion_p95_ms=run["completion_ms"]["p95"],
            cutoff_backlog=run["window"]["backlog"],
        )
    for table, role in ((g, "gateway"), (w, "worker")):
        for name, value in table.items():
            if name.startswith(role + "."):
                data[name + ".mean_ms"] = value["mean_ms"]
        if role == "gateway" and "gateway.validate" in g:
            data["batch_size"] = (
                g["gateway.validate"]["items"] / g["gateway.validate"]["calls"]
            )
        if role == "worker" and "worker.claim" in w:
            cycles = w["worker.cycle"]["calls"]
            data["jobs_per_claim"] = (
                w["worker.claim"]["items"] / w["worker.claim"]["calls"]
            )
            for phase in ("claim", "finish"):
                data[phase + "_per_cycle_ms"] = (
                    w["worker." + phase]["total_ms"] / cycles
                )
    for role in ("gateway", "client", "worker", "postgres", "redis", "chaos-upstream"):
        for label in ("resources", "drain_resources") if split else ("resources",):
            for metric, value in run[label].get(role, {}).items():
                data[f"{label}.{role}.{metric}"] = value
    for section in ("traffic_waits", "drain_waits"):
        if section not in run:
            continue
        waits = run[section]["active_sessions"]
        for role in ("gateway", "worker"):
            states = {k: v for k, v in waits.items() if k.startswith(f"stage_{role}.")}
            if states:
                for group in ("Lock.", "IO.WAL", "LWLock.WAL"):
                    data[f"{section}.{role}.{group.rstrip('.')}_pct"] = (
                        100
                        * sum(
                            v
                            for k, v in states.items()
                            if k.split(".", 1)[1].startswith(group)
                        )
                        / sum(states.values())
                    )
    if views["viewers"]:
        data.update(
            viewer_frames=sum(views["frames_at_stop"]) / views["viewers"],
            snapshot_count=views["snapshots"],
            viewer_errors=sum(views["errors"].values()),
            event_age_p95_ms=views["event_age_ms"].get("p95"),
            snapshot_p95_ms=views["snapshot_ms"].get("p95"),
        )
    return data


def summarize(rows):
    prepared = [metrics(r) for r in rows]
    out = {
        "runs": len(rows),
        "reconciled": sum(r["reconciled"] for r in rows),
        "valid_driver": sum(driver_ok(r) for r in rows),
        "passed": sum(r["within_budget"] for r in rows)
        if rows[0]["stage"] == "full"
        else None,
    }
    for key in sorted(set.intersection(*(set(r) for r in prepared))):
        values = [r[key] for r in prepared]
        if None not in values:
            out[key] = {
                "median": round(median(values), 3),
                "min": round(min(values), 3),
                "max": round(max(values), 3),
            }
    return out


def export_windows(rows, path):
    # Flat diagnostics for spreadsheet review. Each row represents one complete window.
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(
            output,
            fieldnames=list(dict.fromkeys(k for row in rows for k in row)),
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(rows)


def window_row(case, repetition, run):
    values = metrics(run)
    columns = (
        "insert_ms_per_row",
        "insert_ms_per_batch",
        "insert_rows_per_batch",
        "sent",
        "missed",
        "late",
        "scheduler_p99_ms",
        "http_202",
        "http_503",
        "admitted_per_s",
        "worker_start_per_s",
        "completed_per_s",
        "receipt_p95_ms",
        "scheduled_receipt_p95_ms",
        "completion_p95_ms",
        "drain_s",
        "unconfirmed",
        "deadlocks",
        "peak_outbox",
        "batch_size",
        "gateway.before_identify.mean_ms",
        "gateway.identify.mean_ms",
        "gateway.identify.checkout.mean_ms",
        "gateway.validate.mean_ms",
        "gateway.quota_redis.mean_ms",
        "gateway.store.mean_ms",
        "gateway.store.insert.sql.mean_ms",
        "gateway.admission.tx_exit.mean_ms",
        "jobs_per_claim",
        "worker.cycle.mean_ms",
        "claim_per_cycle_ms",
        "worker.call.mean_ms",
        "worker.done_to_flush.mean_ms",
        "finish_per_cycle_ms",
        "worker.publish.mean_ms",
        "viewer_frames",
        "event_age_p95_ms",
        "snapshot_p95_ms",
        "viewer_errors",
    )
    return {
        "case": case,
        "repeat": repetition,
        "prior": run["previous"],
        "rate": run["rate"],
        "generator_ok": driver_ok(run),
        "reconciled": run["reconciled"],
        "budget": run["within_budget"] if run["stage"] == "full" else "",
        **{
            k: round(values[k], 3) if values.get(k) is not None else "" for k in columns
        },
    }


def report(folder, csv_path=None):
    windows = []
    result = {}
    probe = json.loads((folder / "s1-generator.json").read_text(encoding="utf-8"))
    if len(probe) != 3 or any(
        (r["rate"], r["seconds"], r["connections"]) != (6000, 8, 512)
        or r["scheduled"] != 48000
        or r["sent"] + r["missed"] != 48000
        or r["clean"] != (driver_ok(r) and r["http"].get("202") == 48000)
        for r in probe
    ):
        raise ValueError("Invalid generator calibration")
    result["generator"] = {
        "clean": sum(r["clean"] for r in probe),
        "missed": sum(r["missed"] for r in probe),
        "late": sum(r["written_late"] for r in probe),
        "worst_p99_ms": max(r["scheduler_lag_ms"]["p99"] for r in probe),
    }
    direct = json.loads((folder / "s1-direct.json").read_text(encoding="utf-8"))
    if len(direct) != 6:
        raise ValueError("Expected three direct runs per target configuration")
    for count in (1, 4):
        rows = [r for r in direct if r["processes"] == count]
        if len(rows) != 3 or any(
            not r["reconciled"]
            or r["rate"] != 5000
            or r["scheduled"] != 60000
            or r["seconds"] != 12
            or len(r["effects"]) != count
            or sum(r["effects"]) != r["sent"]
            or r["sent"] + r["missed"] != r["scheduled"]
            or r["http"] != {"200": r["sent"]}
            or r["all_on_time"] != (not r["late"] and not r["missed"])
            or not 0 <= r["within_window"] <= r["sent"]
            or r["per_s"] != round(r["within_window"] / r["seconds"], 2)
            for r in rows
        ):
            raise ValueError("Invalid direct target run")
        values = {
            "per_s": [r["per_s"] for r in rows],
            "missed": [r["missed"] for r in rows],
            "p95_ms": [r["response_ms"]["p95"] for r in rows],
            "cores": [r["resources"]["chaos-upstream"]["mean_cores"] for r in rows],
            "cpu_ms_per_response": [
                1000 * r["resources"]["chaos-upstream"]["mean_cores"] / r["per_s"]
                for r in rows
            ],
        }
        result["target" + str(count)] = {
            k: {
                "median": round(median(v), 3),
                "min": round(min(v), 3),
                "max": round(max(v), 3),
            }
            for k, v in values.items()
        }
        result["target" + str(count)]["valid_driver"] = sum(
            r["all_on_time"] and r["lag_ms"]["p99"] <= 100 for r in rows
        )
    for case in (*ORDERS[0], "view10stream"):
        sets = []
        for i in range(1, 5 if case == "view10" else 4):
            path = folder / f"s1-{i}-{case}.json"
            rows = json.loads(path.read_text(encoding="utf-8"))
            if len(rows) != (
                2 if settings(case)["paired"] and rows and rows[0]["reconciled"] else 1
            ):
                raise ValueError(f"Incomplete run {path}")
            check(rows[0], case, 0)
            if len(rows) > 1:
                check(rows[1], case, rows[0]["final"]["stored"])
            windows.extend(window_row(case, i, r) for r in rows)
            sets.append(rows)
        result[case] = {"fresh": summarize([pair[0] for pair in sets])}
        history = [pair[1] for pair in sets if len(pair) > 1]
        if history:
            result[case]["history"] = summarize(history)
    if csv_path:
        export_windows(windows, csv_path)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--csv", type=Path)
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run all disposable workloads into a new directory",
    )
    args = parser.parse_args()
    if args.run:
        reproduce(args.folder)
    print(json.dumps(report(args.folder, args.csv), indent=2))
