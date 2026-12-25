import hmac
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select

from app.core.security import CHAOS_ORIGIN
from app.engine.batch import Admissions
from app.main import app, identify
from app.models import ActionRequest
from app.seed import AGENTS


@pytest.fixture
async def api(sessions, monkeypatch):
    state = app.state
    monkeypatch.setattr(state, "sessions", sessions, raising=False)
    monkeypatch.setattr(
        state, "keys", {AGENTS[0]: ("ACTIONGATE_DEMO_KEY_1", b"test")}, raising=False
    )
    monkeypatch.setattr(state, "redis", AsyncMock(), raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        yield client
    async with sessions() as db:
        assert await db.scalar(select(ActionRequest)) is None


def signed():
    raw = json.dumps(
        {
            "method": "POST",
            "target_url": CHAOS_ORIGIN + "/api/refunds",
            "body": {"amount": 80, "currency": "USD"},
            "idempotency_key": "demo",
        }
    ).encode()
    stamp = str(int(time.time()))
    return raw, {
        "X-Agent-Id": str(AGENTS[0]),
        "X-Timestamp": stamp,
        "X-Signature-256": hmac.digest(b"test", stamp.encode() + b"." + raw, "sha256").hex(),
        "Idempotency-Key": "demo",
        "Content-Type": "application/json",
    }


async def test_quota_and_redis_failure_prevent_admission(api):
    raw, headers = signed()
    app.state.redis.eval.return_value = 17
    response = await api.post("/v1/execute", headers=headers, content=raw)
    assert response.status_code == 429 and response.headers["Retry-After"] == "17"
    assert response.json()["code"] == "rate_limited"
    app.state.redis.eval.side_effect = RedisConnectionError("private connection details")
    response = await api.post("/v1/execute", headers=headers, content=raw)
    assert response.status_code == 503 and response.json()["code"] == "unavailable"
    assert "private" not in response.text


async def test_ambiguous_or_mismatched_keys_rejected_before_quota(api):
    raw, headers = signed()
    for values in (
        list(headers.items()) + [("Idempotency-Key", "demo")],
        headers | {"Idempotency-Key": "modified"},
    ):
        response = await api.post("/v1/execute", headers=values, content=raw)
        assert response.status_code == 422 and response.json()["code"] == "invalid_request"
    app.state.redis.eval.assert_not_called()


async def test_overload_does_not_consume_quota_or_issue_receipt(api, monkeypatch):
    admissions = Admissions(identify)
    monkeypatch.setattr(app.state, "admissions", admissions, raising=False)
    admissions.saturated.add(str(AGENTS[0]).encode())
    raw, headers = signed()
    response = await api.post("/v1/execute", headers=headers, content=raw)
    assert response.status_code == 503 and response.headers["Retry-After"] == "1"
    assert response.json()["code"] == "unavailable" and "action_id" not in response.json()
    app.state.redis.eval.assert_not_called()
    admissions.saturated.clear()
    app.state.redis.eval.return_value = 12
    response = await api.post("/v1/execute", headers=headers, content=raw)
    assert response.status_code == 429
