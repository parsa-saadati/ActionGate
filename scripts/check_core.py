"""Run the signed HTTP acceptance test in a disposable, two-worker Compose project."""

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import yaml
from jsonschema import Draft202012Validator, FormatChecker

from examples.python_sdk_client import ActionGate
from scripts.check_phase3 import ORIGIN, exercise_phase3

ROOT = Path(__file__).resolve().parents[1]
DEMO = "10000000-0000-4000-8000-000000000001"
TARGET = "http://chaos-upstream:8000/api/refunds"
CONTROL = f"/_control/environments/{DEMO}"
SPEC = yaml.safe_load((ROOT / "contracts/openapi.yaml").read_text(encoding="utf-8"))


def check(response, status, schema="Error"):
    assert response.status_code == status, (response.status_code, response.text)
    data = response.json()
    Draft202012Validator(
        {"components": SPEC["components"], "$ref": f"#/components/schemas/{schema}"},
        format_checker=FormatChecker(),
    ).validate(data)
    return data


def until(read, matches):
    deadline = time.monotonic() + 6
    while True:
        value = read()
        if matches(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"Unexpected final observation: {value}")
        time.sleep(0.05)


def exercise(api, chaos, keys):
    agents = [
        ActionGate(api, f"10000000-0000-4000-8000-00000000001{i}", keys[i - 1])
        for i in (1, 2)
    ]

    def submit(key="same", amount=80, *, target=TARGET, method="POST", tamper=False):
        raw = json.dumps(
            {
                "target_url": target,
                "method": method,
                "idempotency_key": key,
                "body": {"amount": amount, "currency": "USD"},
            }
        ).encode()
        headers = agents[0].headers(raw) | {
            "Idempotency-Key": key,
            "Content-Type": "application/json",
        }
        return api.post(
            "/v1/execute", headers=headers, content=raw + (b" " if tamper else b"")
        )

    def read(uid, agent=0):
        path = f"/v1/actions/{uid}"
        return api.get(path, headers=agents[agent].headers(("GET." + path).encode()))

    def wait_for(uid, status):
        result = until(
            lambda: check(read(uid), 200, "Action"),
            lambda data: data["status"] == status,
        )
        assert result["action_id"] == uid
        return result

    def plan(**changes):
        return (
            chaos.put(CONTROL, json={"supports_idempotency": True, **changes})
            .raise_for_status()
            .json()
        )

    def stats():
        return chaos.get(CONTROL).raise_for_status().json()

    assert check(submit(tamper=True), 401)["code"] == "unauthorized"
    assert check(submit(target=TARGET + "/other"), 403)["code"] == "target_forbidden"
    assert check(submit(amount=0), 422)["code"] == "invalid_request"
    assert check(submit("denied", method="DELETE"), 403)["code"] == "policy_denied"
    assert (
        check(submit("pending", 101), 202, "Receipt")["status"] == "awaiting_approval"
    )
    assert plan(hold_response=True)["calls"] == 0
    barrier = Barrier(5)

    def simultaneous(_):
        barrier.wait(timeout=5)
        return submit()

    with ThreadPoolExecutor(max_workers=5) as pool:
        replies = list(pool.map(simultaneous, range(5)))
    assert sorted(r.status_code for r in replies) == [202, 409, 409, 409, 409]
    receipt = check(next(r for r in replies if r.status_code == 202), 202, "Receipt")
    assert receipt["status"] == "queued"
    uid = receipt["action_id"]
    for response in replies:
        if response.status_code == 409:
            conflict = check(response, 409)
            assert conflict["code"] == "in_flight" and conflict["action_id"] == uid
    held = until(stats, lambda data: data["calls"] == 1)
    assert held["operations"] == 1 and held["plan"]["hold_response"]
    executing = check(read(uid), 200, "Action")
    assert executing["status"] == "executing" and not executing["attempts"]
    assert check(read(uid, 1), 404)["code"] == "not_found"
    assert check(submit(), 409)["code"] == "in_flight"
    mismatch = check(submit(amount=81), 409)
    assert mismatch["code"] == "payload_mismatch" and mismatch["action_id"] == uid
    print(
        "5 simultaneous POSTs: 202 + 4 in_flight; executing before release; mismatch OK"
    )
    plan()
    success = wait_for(uid, "succeeded")
    assert success["response_body"] == {"refunded": 80} and success["version"] == 3
    assert (
        len(success["attempts"]) == 1 and success["attempts"][0]["outcome"] == "success"
    )
    cached = submit()
    assert check(cached, 200, "Action") == success
    assert check(submit(amount=80.0), 200, "Action") == success
    assert cached.headers["X-ActionGate-Deduplicated"] == "true"
    assert check(submit(amount=81), 409)["code"] == "payload_mismatch"
    assert stats()["calls"] == 1
    print("Same action after release, cached 200, 1 upstream call and 1 operation")
    plan(outcomes=["invalid", "lost_response"])
    rejected = check(submit("invalid"), 202, "Receipt")
    assert wait_for(rejected["action_id"], "failed_fast")["response_status_code"] == 422
    lost = check(submit("lost"), 202, "Receipt")
    unknown = wait_for(lost["action_id"], "outcome_unknown")
    assert unknown["attempts"][0]["outcome"] == "uncertain"
    assert check(submit("lost"), 409)["code"] == "outcome_unknown"
    final = stats()
    assert final["calls"] == 3 and final["operations"] == 2
    print("Signature, target, policy, agent scope, 422 and lost response checks passed")


@contextmanager
def temporary_stack(
    *,
    replicas=2,
    lanes=1,
    processes=1,
    rpm=100,
    pending=8192,
    access_log=True,
    buffers_mb=128,
    measurement=False,
    profiling=True,
    sim_keys=None,
    stages=False,
    gate_workers=False,
    timers=True,
    batch_size=64,
    wait_ms=0,
    pipeline=False,
):
    name = "agcheck_" + uuid4().hex
    keys = [uuid4().hex, uuid4().hex]
    env = dict(
        os.environ,
        POSTGRES_PORT="0",
        AG_DB_BUFFERS_MB=str(buffers_mb),
        REDIS_PORT="0",
        CHAOS_PORT="0",
        GATEWAY_PORT="0",
        ACTIONGATE_DEMO_KEY_1=keys[0],
        ACTIONGATE_DEMO_KEY_2=keys[1],
        CHAOS_TOKEN=uuid4().hex,
        POSTGRES_PASSWORD=uuid4().hex,
        AG_ORIGIN=ORIGIN,
        SANDBOX_ENABLED="true",
        SANDBOX_SECONDS="7200",
        SANDBOX_RPM="500",
        AG_MAX_ATTEMPTS="3",
        AG_BACKOFF_MS="150",
        AG_BACKOFF_CAP_MS="500",
        AG_HOSTED_RETENTION_SECONDS="0",
        AG_INITIAL_RPM=str(rpm),
        CHAOS_MAX_KEYS=str(max(10000, sim_keys if sim_keys is not None else rpm)),
        AG_GATE_WORKERS=str(int(gate_workers)),
        AG_TIMERS=str(int(timers)),
        AG_PROFILE_LIBRARY="pg_stat_statements" if profiling else "",
        AG_PROFILE_TIMING="on" if profiling else "off",
        AG_WORKER_CONCURRENCY=str(lanes),
        AG_API_PROCESSES=str(processes),
        AG_BATCH_SIZE=str(batch_size),
        AG_BATCH_WAIT_MS=str(wait_ms),
        AG_WORKER_PIPELINE=str(int(pipeline)),
        AG_PENDING_LIMIT=str(pending),
        AG_ACCESS_LOG=str(access_log).lower(),
        AG_WEBHOOK_URL="",
        AG_WEBHOOK_KEY="",
        AG_WEBHOOK_TOKEN="",
    )

    overlay = ["-f", "scripts/measure.compose.yml"] if measurement else []

    if stages:
        overlay.extend(["-f", "scripts/stages.compose.yml"])

    def compose(*args, capture=False, input_text=None):
        return subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                "docker-compose.yml",
                *overlay,
                "-p",
                name,
                *args,
            ],
            cwd=ROOT,
            env=env,
            check=True,
            text=True,
            input=input_text,
            stdout=subprocess.PIPE if capture else None,
        ).stdout

    def url(service):
        return "http://" + compose("port", service, "8000", capture=True).strip()

    try:
        compose(
            "up",
            "--build",
            "--wait",
            "--wait-timeout",
            "120",
            "--scale",
            f"worker={replicas}",
        )
        with (
            httpx.Client(base_url=url("gateway"), trust_env=False, timeout=6) as api,
            httpx.Client(
                base_url=url("chaos-upstream"),
                trust_env=False,
                headers={"X-Chaos-Token": env["CHAOS_TOKEN"]},
            ) as chaos,
        ):
            yield compose, api, chaos, keys
    except Exception:
        compose("logs", "--tail", "30", "gateway", "worker", "gateway-init")
        raise
    finally:
        compose("down", "--volumes", "--rmi", "local", "--timeout", "3")


if __name__ == "__main__":
    with temporary_stack() as (compose, api, chaos, keys):
        exercise(api, chaos, keys)
        exercise_phase3(compose, api, chaos, SPEC)
        subprocess.run(
            [
                "uv",
                "run",
                "--locked",
                "--project",
                "examples",
                "examples/check_live.py",
            ],
            cwd=ROOT,
            check=True,
            env={
                **os.environ,
                "AG_URL": str(api.base_url).rstrip("/"),
                "AG_AGENT_ID": "10000000-0000-4000-8000-000000000011",
                "AG_SECRET": keys[0],
                "AG_TARGET": TARGET,
            },
        )
