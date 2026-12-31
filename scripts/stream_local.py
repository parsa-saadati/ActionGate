"""Start a private stream profile with unique credentials and loopback-only ports."""

import argparse
import os
import re
import secrets
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ROOT / ".env.stream"
NAMES = (
    "POSTGRES_PASSWORD",
    "CHAOS_TOKEN",
    "ACTIONGATE_DEMO_KEY_1",
    "ACTIONGATE_DEMO_KEY_2",
    "AG_STREAM_TOKEN",
    "AG_STREAM_SECRET",
    "STREAM_RECEIVER_TOKEN",
)


def generate(file, port, rpm):
    settings = {
        "AG_PRIVATE_PROJECT": "agstreamlocal" + secrets.token_hex(6),
        "AG_ORIGIN": f"http://127.0.0.1:{port}",
        "AG_RELAY_PORT": str(port),
        "AG_INITIAL_RPM": str(rpm),
        "SANDBOX_ENABLED": "true",
        **{
            k: "0"
            for k in ("GATEWAY_PORT", "POSTGRES_PORT", "REDIS_PORT", "CHAOS_PORT")
        },
        **{k: secrets.token_hex(32) for k in NAMES},
    }
    # Exclusive creation also protects credentials when two launchers race.
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as writer:
        for key, value in settings.items():
            writer.write(f"{key}={value}\n")


def settings(file):
    pairs = [
        line.split("=", 1)
        for line in file.read_text(encoding="ascii").splitlines()
        if line
    ]
    values = dict(pairs)
    if len(pairs) != len(values) or not re.fullmatch(
        "agstreamlocal[0-9a-f]{12}", values.get("AG_PRIVATE_PROJECT", "")
    ):
        raise ValueError("Not a generated local configuration")
    if len({values[k] for k in NAMES}) != len(NAMES) or not all(
        re.fullmatch("[a-f0-9]{64}", values[k]) for k in NAMES
    ):
        raise ValueError("Missing or repeated local key")
    port = int(values["AG_RELAY_PORT"])
    if not 1024 <= port <= 65535 or values["AG_ORIGIN"] != f"http://127.0.0.1:{port}":
        raise ValueError("Local origin mismatch")
    return values


def example(cfg):
    import httpx

    from examples.python_sdk_client import ActionGate

    with httpx.Client(base_url=cfg["AG_ORIGIN"], timeout=10, trust_env=False) as client:
        gateway = ActionGate(
            client, "10000000-0000-4000-8000-000000000013", cfg["AG_STREAM_SECRET"]
        )
        key = "local-" + uuid4().hex

        def send():
            return gateway.execute(
                "http://chaos-upstream:8000/api/refunds",
                {"amount": 27, "currency": "USD"},
                key=key,
            )

        action = gateway.follow(send(), polls=15, interval=0.2)
        if action["status"] != "succeeded":
            raise RuntimeError(
                f"Observed {action['status']} for {action['action_id']}. Check the console."
            )
        saved = send()
        if action["action_id"] != saved["action_id"] or saved["response_body"] != {
            "refunded": 27
        }:
            raise RuntimeError("Saved response does not match")
        print(
            f"Refund 27 USD confirmed by the simulator. Repeating the key returned action {action['action_id']}."
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["start", "stop", "example", "status", "operator-cookie", "inspect"],
    )
    parser.add_argument("action_id", nargs="?", type=UUID, help="For inspect only")
    parser.add_argument("--port", type=int, help="First start only, default 18081")
    parser.add_argument(
        "--rpm", type=int, help="Initial shared quota per minute, default 100"
    )
    args = parser.parse_args()
    if (args.command == "inspect") != (args.action_id is not None):
        parser.error("Only inspect takes a required action ID")
    if (
        args.port is not None
        and not 1024 <= args.port <= 65535
        or args.rpm is not None
        and not 1 <= args.rpm <= 1000000
    ):
        parser.error("Invalid local port or RPM")
    if not PRIVATE.exists():
        if args.command != "start":
            parser.error("Start the local profile first")
        generate(PRIVATE, args.port or 18081, args.rpm or 100)
    elif args.port or args.rpm:
        parser.error(
            "Port and RPM flags apply only on first start. Existing settings were retained."
        )
    cfg = settings(PRIVATE)
    if args.command == "example":
        return example(cfg)
    cmd = [
        "docker",
        "compose",
        "--env-file",
        str(PRIVATE),
        "-p",
        cfg["AG_PRIVATE_PROJECT"],
        "-f",
        "docker-compose.yml",
        "-f",
        "compose.stream.yml",
    ]
    actions = {
        "inspect": [
            "exec",
            "-T",
            "worker",
            "python",
            "-m",
            "app.stream_inspect",
            str(args.action_id),
        ],
        "start": ["up", "-d", "--build", "--wait", "--wait-timeout", "180"],
        "stop": ["down"],
        "status": ["ps"],
        "operator-cookie": ["exec", "-T", "gateway", "python", "-m", "app.operator"],
    }
    env = os.environ.copy()
    for key in list(env):
        if key in cfg or key.startswith("AG_WEBHOOK"):
            del env[key]
    result = subprocess.run(cmd + actions[args.command], cwd=ROOT, env=env, check=False)
    if result.returncode or args.command == "inspect":
        raise SystemExit(result.returncode)
    if args.command not in {"stop", "operator-cookie"}:
        print(cfg["AG_ORIGIN"])


if __name__ == "__main__":
    main()
