import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from main import Environment, Plan, Refund

FIXTURE = Path(__file__).resolve().parents[2] / "contracts/fixtures/scenarios.json"
CASES = {s["name"]: s for s in json.loads(FIXTURE.read_text(encoding="utf-8"))["scenarios"]}
REFUND = CASES["allowed"]["request"]["body"]
URL = "/api/refunds"


def counts(client, path):
    result = client.get(path).raise_for_status().json()
    return result["calls"], result["operations"]


def test_missing_cached_result_does_not_repeat_refund(client, configure):
    path, headers = configure(supports_idempotency=True)
    headers.update({"Idempotency-Key": "lost", "X-Chaos-Cached-Only": "true"})
    assert client.post(URL, json=REFUND, headers=headers).status_code == 412
    assert counts(client, path) == (1, 0)


@pytest.mark.parametrize("name", ["unconfirmed", "retry_with_key"])
def test_response_lost_after_commit(name, client, configure):
    case = CASES[name]
    capability = case["capability"]
    assert capability["path"] == URL
    path, headers = configure(
        outcomes=["lost_response"],
        supports_idempotency=capability["supports_idempotency"],
        retention_seconds=capability.get("retention_seconds", 86400),
    )
    if capability["supports_idempotency"]:
        headers[capability["key_header"]] = case["request"]["idempotency_key"]

    with pytest.raises(httpx.RemoteProtocolError):
        client.post(URL, json=case["request"]["body"], headers=headers)
    assert counts(client, path) == (1, 1)
    if name == "retry_with_key":
        result = client.post(URL, json=case["request"]["body"], headers=headers)
        assert result.headers["X-Chaos-Deduplicated"] == "true"
        assert result.json() == case["action"]["response_body"]
    assert counts(client, path) == (len(case["work_items"]), 1)


def test_fault_sequence_and_retry_after(client, configure):
    path, headers = configure(
        outcomes=["rate_limit", "unavailable", "invalid"], retry_after_seconds=7
    )
    for status in (429, 503, 422, 200):
        response = client.post(URL, headers=headers, json=REFUND)
        assert response.status_code == status
        if status == 429:
            assert response.headers["Retry-After"] == "7"
    assert counts(client, path) == (4, 1)


def test_timeout_before_commit(client, configure):
    path, headers = configure(outcomes=["timeout"], timeout_ms=500)
    with pytest.raises(httpx.ReadTimeout):
        client.post(URL, headers=headers, json=REFUND, timeout=httpx.Timeout(5, read=0.1))
    assert counts(client, path) == (1, 0)
    assert client.post(URL, headers=headers, json=REFUND).status_code == 200
    assert counts(client, path) == (2, 1)


def test_concurrent_same_key(client, configure):
    path, headers = configure(supports_idempotency=True)
    headers["Idempotency-Key"] = "concurrent"
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: client.post(URL, headers=headers, json=REFUND), range(5)))
    assert all(r.status_code == 200 and r.json() == {"refunded": 80} for r in results)
    assert sum("X-Chaos-Deduplicated" in r.headers for r in results) == 4
    assert counts(client, path) == (5, 1)
    changed = client.post(URL, headers=headers, json={**REFUND, "amount": 81})
    assert changed.status_code == 409
    assert counts(client, path) == (6, 1)


def test_no_key_support_counts_each_effect(client, configure):
    path, headers = configure()
    headers["Idempotency-Key"] = "ignored"
    for _ in range(2):
        client.post(URL, headers=headers, json=REFUND).raise_for_status()
    assert counts(client, path) == (2, 2)


def test_environments_isolate_keys_and_faults(client, configure):
    a, left = configure(outcomes=["unavailable"], repeat=True, supports_idempotency=True)
    b, right = configure(supports_idempotency=True)
    left["Idempotency-Key"] = right["Idempotency-Key"] = "shared"
    for _ in range(5):
        assert client.post(URL, headers=left, json=REFUND).status_code == 503
    client.post(URL, headers=right, json=REFUND).raise_for_status()
    assert counts(client, a) == (5, 0)
    assert counts(client, b) == (1, 1)
    client.put(a, json={"supports_idempotency": True}).raise_for_status()
    client.post(URL, headers=left, json=REFUND).raise_for_status()
    assert counts(client, a) == (6, 1)
    assert client.delete(a).status_code == 204
    assert client.get(a).status_code == 404
    assert client.post(URL, headers=left, json=REFUND).status_code == 404
    assert counts(client, b) == (1, 1)


def test_reconfiguration_preserves_cache(client, configure):
    path, headers = configure(supports_idempotency=True)
    headers["Idempotency-Key"] = "saved"
    client.post(URL, headers=headers, json=REFUND).raise_for_status()
    assert client.put(path, json={"supports_idempotency": False}).status_code == 409
    plan = {"outcomes": ["unavailable"], "supports_idempotency": True}
    client.put(path, json=plan).raise_for_status()
    assert client.post(URL, headers=headers, json=REFUND).status_code == 200
    headers["Idempotency-Key"] = "new"
    assert client.post(URL, headers=headers, json=REFUND).status_code == 503
    client.put(path, json=plan).raise_for_status()
    assert client.post(URL, headers=headers, json=REFUND).status_code == 200
    assert counts(client, path) == (4, 2)


def test_reject_invalid_or_missing_context(client, configure):
    path, headers = configure(supports_idempotency=True)
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get(path, headers={"X-Chaos-Token": "invalid"}).status_code == 401
    assert client.post(URL, json=REFUND).status_code == 422
    assert client.post(URL, headers=headers, json=REFUND).status_code == 422
    headers["Idempotency-Key"] = "abc"
    assert client.post(URL, headers=headers, json={"amount": -1}).status_code == 422
    assert client.put(path, json={"outcomes": ["unknown"]}).status_code == 422
    assert client.put(path, json={"timeout_ms": 60000}).status_code == 422
    assert client.put(path, json={"target_url": "https://example.invalid"}).status_code == 422
    assert counts(client, path) == (0, 0)


def test_authorization_required(server):
    url, _ = server
    with httpx.Client(base_url=url, trust_env=False) as anon:
        assert anon.get("/health").status_code == 200
        assert anon.put(f"/_control/environments/{uuid4()}", json={}).status_code == 401
        assert anon.post(URL, json=REFUND).status_code == 401


def test_key_retention_boundary(monkeypatch):
    env = Environment(Plan(supports_idempotency=True, retention_seconds=10))
    times = iter([100, 109, 110])
    monkeypatch.setattr("main.monotonic", lambda: next(times))
    for expected in [1, 1, 2]:
        env.record(Refund(**REFUND), "test")
        assert env.operations == expected
