"""Regression coverage for the grouped admission and dispatch transactions."""

import asyncio
import hmac
import json
import time
from unittest.mock import AsyncMock

import httpx
from sqlalchemy import select

from app.engine.batch import Admissions
from app.engine.retry import TARGET, Settings
from app.main import app, identify
from app.models import ActionRequest, ApprovalTask, Dispatch
from app.seed import AGENTS
from app.worker import claim_many


async def test_mixed_admissions_and_first_claim(sessions, monkeypatch):
    state = app.state
    for name, value in {
        "sessions": sessions,
        "keys": {AGENTS[0]: ("ACTIONGATE_DEMO_KEY_1", b"test")},
        "redis": AsyncMock(),
        "admissions": Admissions(identify),
    }.items():
        monkeypatch.setattr(state, name, value, raising=False)
    state.redis.eval.return_value = 0

    async def submit(key, amount, method="POST"):
        raw = json.dumps(
            {
                "method": method,
                "target_url": TARGET,
                "body": {"amount": amount, "currency": "USD"},
                "idempotency_key": key,
            }
        ).encode()
        stamp = str(int(time.time()))
        return await client.post(
            "/v1/execute",
            content=raw,
            headers={
                "X-Agent-Id": str(AGENTS[0]),
                "X-Timestamp": stamp,
                "X-Signature-256": hmac.digest(
                    b"test", stamp.encode() + b"." + raw, "sha256"
                ).hex(),
                "Idempotency-Key": key,
                "Content-Type": "application/json",
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        responses = await asyncio.gather(
            submit("a", 80.0),
            submit("a", 80),
            submit("a", 70),
            submit("b", 60),
            submit("review", 150),
            submit("deny", 10, "DELETE"),
            submit("invalid", -1),
        )
        assert [r.status_code for r in responses] == [202, 409, 409, 202, 202, 403, 422]
        assert responses[1].json()["code"] == "in_flight"
        assert responses[2].json()["code"] == "payload_mismatch"
        assert responses[4].json()["status"] == "awaiting_approval"
    jobs = await claim_many(sessions, None, Settings(hosted_retention=123), 10)
    assert sorted(j.body["amount"] for j in jobs) == [60, 80]
    assert await claim_many(sessions, None, Settings(), 10) == []
    async with sessions() as db:
        actions = {a.idempotency_key: a for a in await db.scalars(select(ActionRequest))}
        assert len(actions) == 4
        assert (await db.scalars(select(ApprovalTask))).one().action_id == actions["review"].id
        assert actions["deny"].status == "rejected"
        assert set(await db.scalars(select(Dispatch.id))) == {j.dispatch_id for j in jobs}
        for key in ["a", "b"]:
            row = actions[key]
            assert row.status == "executing" and row.version == 2
            assert (row.retry_until - row.first_sent_at).total_seconds() == 123
