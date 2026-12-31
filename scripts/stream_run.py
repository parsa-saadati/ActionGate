"""Run signed traffic ONLY in a fresh disposable local Compose project."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from scripts.stream_check import evaluate, summary

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--rate", type=int, default=5000)
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument("--connections", type=int, default=24576)
    p.add_argument(
        "--pulse-ms",
        type=int,
        default=0,
        choices=(0, 20),
        help="Release one independently signed request per slot (0), or equal 20 ms groups",
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path)
    mode.add_argument("--smoke", action="store_true")
    p.add_argument("--preflight", type=Path)
    args = p.parse_args()
    n = args.rate * args.seconds
    if (args.out and args.out.exists()) or not (
        4 <= args.rate <= 6000
        and 5 <= args.seconds <= 1800
        and 128 <= args.connections <= 24576
        and not args.connections % 4
        and not args.rate % 4
        and not (args.rate * args.pulse_ms) % 4000
        and n <= 9_000_000
    ):
        p.error("Use a new output path and a supported local workload")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
    profile = {
        "name": "split-delivery",
        "admission_groups": 20,
        "delivery_workers": 16,
        "pending": 24576,
        "batch_wait_ms": 22,
        "http_slots": 512,
        "delivery_groups": 192,
        "database_buffers_mb": 3072,
        "wal_compression": "lz4",
        "wal_init_zero": "off",
        "receiver_group_ms": 10,
    }
    need = 3 * 1024**3 + 3500 * n
    if n > 1_000_000:
        if not args.preflight:
            p.error("Supply the passing short recording via --preflight")
        pre = json.loads(args.preflight.read_text(encoding="utf-8"))
        if (
            not evaluate(pre)["short_gate"]
            or pre.get("profile") != profile
            or pre["rate"] != args.rate
            or pre["connections"] != args.connections
            or pre.get("pulse_ms", 0) != args.pulse_ms
        ):
            p.error("A matching passing short run is required")
        need = max(
            need,
            int(
                2
                * n
                * (pre["db_bytes"] + pre["spool_bytes"] * 2 + 31 * pre["scheduled"])
                / pre["scheduled"]
            )
            + 5 * 1024**3,
        )
    free = shutil.disk_usage(ROOT).free
    if free < need:
        p.error("Insufficient host disk space")
    print(f"Host free {free} bytes. Estimated budget {need} bytes.", flush=True)
    project = "agstream" + secrets.token_hex(8)
    env = dict(os.environ)
    for name in (
        "AG_STREAM_TOKEN",
        "AG_STREAM_SECRET",
        "STREAM_RECEIVER_TOKEN",
        "POSTGRES_PASSWORD",
        "CHAOS_TOKEN",
        "ACTIONGATE_DEMO_KEY_1",
        "ACTIONGATE_DEMO_KEY_2",
    ):
        env[name] = secrets.token_hex(32)
    for name in (
        "GATEWAY_PORT",
        "AG_RELAY_PORT",
        "REDIS_PORT",
        "POSTGRES_PORT",
        "CHAOS_PORT",
    ):
        env[name] = "0"
    env.update(
        AG_INITIAL_RPM=str(args.rate * 72),
        AG_DRIVER_PULSE_MS=str(args.pulse_ms),
        AG_STREAM_PENDING=str(profile["pending"]),
        AG_STREAM_WAIT_MS=str(profile["batch_wait_ms"]),
        AG_STREAM_HTTP_SLOTS=str(profile["http_slots"]),
        AG_STREAM_GROUPS=str(profile["delivery_groups"]),
        AG_WEBHOOK_URL="",
        POSTGRES_USER="actiongate",
        POSTGRES_DB="actiongate",
    )

    def compose(*cmd, capture=False, check=True):
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                project,
                "-f",
                "docker-compose.yml",
                "-f",
                "compose.stream.yml",
                "-f",
                "scripts/stream.measure.yml",
                *cmd,
            ],
            env=env,
            cwd=ROOT,
            check=check,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE if capture else None,
        ).stdout

    try:
        compose("up", "--build", "-d", "--wait", "--wait-timeout", "180")
        if args.smoke:
            from scripts.stream_smoke import smoke

            return smoke(compose, env)
        space = compose(
            "exec",
            "-T",
            "postgres",
            "df",
            "-Pk",
            "/var/lib/postgresql/data",
            capture=True,
        )
        docker_free = int(space.splitlines()[-1].split()[3]) * 1024
        if docker_free < need:
            raise RuntimeError("Insufficient Docker disk space")
        out = compose(
            "run",
            "--rm",
            "-T",
            "--no-deps",
            "-v",
            "/tmp",
            "-e",
            "STREAM_RECEIVER_TOKEN",
            "stream-driver",
            "python",
            "-m",
            "scripts.stream_client",
            str(args.rate),
            str(args.seconds),
            str(args.connections),
            capture=True,
        )
        data = json.loads(out)
        if data["pulse_ms"] != args.pulse_ms:
            raise RuntimeError("Driver pace mismatch")
        if data["durability"]["wal_init_zero"] != profile["wal_init_zero"]:
            raise RuntimeError("WAL configuration mismatch")
        data["profile"] = profile
        data["preflight"] = {
            "host_free": free,
            "docker_free": docker_free,
            "budget": need,
        }
        args.out.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(summary(data)), flush=True)
        if not data["checks"]["short_gate"]:
            sys.exit(1)
    except Exception:
        compose(
            "logs",
            "--tail",
            "10",
            "gateway",
            "relay",
            "worker",
            "stream-receiver",
            check=False,
        )
        raise
    finally:
        compose("down", "--volumes", "--rmi", "local", "--timeout", "4")


if __name__ == "__main__":
    main()
