"""Exercise an already started local ActionGate Compose project."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def compose(*args):
    return subprocess.check_output(
        ["docker", "compose", *args], cwd=ROOT, text=True, encoding="utf-8"
    ).strip()


def main():
    # Resolve Compose overrides (.env, shell variables) without logging credentials.
    port = compose("port", "chaos-upstream", "8000").rsplit(":", 1)[1]
    config = json.loads(compose("config", "--format", "json", "chaos-upstream"))
    token = config["services"]["chaos-upstream"]["environment"]["CHAOS_TOKEN"]

    postgres = compose(
        "exec",
        "-T",
        "postgres",
        "sh",
        "-ec",
        'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" '
        '-d "$POSTGRES_DB" -Atc "SELECT current_setting(\'server_version_num\')::integer / 10000"',
    )
    if postgres != "16":
        raise RuntimeError("Expected PostgreSQL 16")
    if compose("exec", "-T", "redis", "redis-cli", "ping") != "PONG":
        raise RuntimeError("Redis did not respond")
    print("PostgreSQL 16: OK | Redis: PONG", flush=True)

    result = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            "chaos-upstream",
            "--locked",
            "pytest",
            "-q",
            "chaos-upstream/tests",
            "--compose",
        ],
        check=False,
        cwd=ROOT,
        env={**os.environ, "CHAOS_PORT": port, "CHAOS_TOKEN": token},
    )
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
