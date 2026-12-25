import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest

import mcp_tool_wrapper as wrapper
from python_sdk_client import ActionGate

ROOT = Path(__file__).resolve().parents[2] / "contracts/fixtures"
V = json.loads((ROOT / "signing.json").read_text())
CASE = json.loads((ROOT / "scenarios.json").read_text())["scenarios"][0]
REQ = CASE["request"]


def test_sdk_signatures_and_polling():
    seen = []

    def mock(req):
        seen.append(req.method)
        if req.method == "POST":
            assert req.content.decode() == V["raw_body"]
            assert req.headers["Idempotency-Key"] == REQ["idempotency_key"]
            assert req.headers["X-Signature-256"] == V["execute_signature"]
            return httpx.Response(202, json=CASE["receipt"]["body"])
        assert req.headers["X-Signature-256"] == V["get_signature"]
        return httpx.Response(200, json=CASE["action"])

    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(mock)
    ) as client:
        api = ActionGate(client, V["agent_id"], V["test_secret"], lambda: int(V["timestamp"]))
        result = api.execute(REQ["target_url"], REQ["body"], key=REQ["idempotency_key"])
        assert api.follow(result, interval=0) == CASE["action"]
    assert seen == ["POST", "GET"]


def test_conflict_never_resubmits():
    def mock(req):
        return httpx.Response(409, json={"code": "payload_mismatch"})

    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(mock)
    ) as client:
        api = ActionGate(client, V["agent_id"], V["test_secret"])
        with pytest.raises(httpx.HTTPStatusError):
            api.execute(REQ["target_url"], REQ["body"], key="duplicate")


def test_tool_boundaries(monkeypatch):
    monkeypatch.setenv("AG_AGENT_ID", V["agent_id"])
    monkeypatch.setenv("AG_SECRET", V["test_secret"])
    monkeypatch.setenv("AG_TARGET", REQ["target_url"])

    def mock(req):
        if req.method == "POST":
            assert json.loads(req.content)["target_url"] == REQ["target_url"]
            return httpx.Response(202, json=CASE["receipt"]["body"])
        return httpx.Response(200, json=CASE["action"])

    monkeypatch.setattr(
        wrapper,
        "client",
        lambda: httpx.Client(
            base_url="https://example.invalid", transport=httpx.MockTransport(mock)
        ),
    )
    uid = UUID(CASE["action"]["action_id"])
    assert wrapper.refund(150, uid) == wrapper.action_status(uid) == CASE["action"]
