"""Validate the lease boundary even when the relay dies or repeats a write."""

import asyncio
import hmac
import json
import time
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, text

from app import stream
from app.core.security import CHAOS_ORIGIN
from app.engine.retry import TARGET
from app.main import app
from app.models import Agent, StreamAction, StreamResult
from app.seed import ENVIRONMENT, STREAM_AGENT


@pytest.fixture
async def control(sessions, monkeypatch):
    async with sessions.begin() as db:
        db.add(
            Agent(
                id=STREAM_AGENT,
                environment_id=ENVIRONMENT,
                name="stream",
                key_ref="env:AG_STREAM_SECRET",
                max_rpm=600,
                allowed_targets=[CHAOS_ORIGIN],
            )
        )
    monkeypatch.setenv("AG_STREAM_TOKEN", "control")
    redis = AsyncMock()
    redis.eval.return_value = 0
    for name, value in {
        "sessions": sessions,
        "redis": redis,
        "keys": {STREAM_AGENT: ("AG_STREAM_SECRET", b"test")},
    }.items():
        monkeypatch.setattr(app.state, name, value, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
        headers={"X-Stream-Token": "control"},
    ) as client:
        yield client


def packet(key, amount=80):
    body = json.dumps(
        {
            "method": "POST",
            "target_url": TARGET,
            "body": {"currency": "USD", "amount": amount},
            "idempotency_key": key,
        }
    )
    stamp = str(int(time.time()))
    return [stamp, hmac.digest(b"test", f"{stamp}.{body}".encode(), "sha256").hex(), key, body]


async def submit(client, *rows):
    return (await client.post("/_stream/admit", json=rows)).raise_for_status().json()


async def test_duplicate_groups_only_issue_one_dispatch(control, sessions):
    groups = await asyncio.gather(*(submit(control, packet("x")) for _ in range(6)))
    assert sorted(g["items"][0]["code"] for g in groups) == [202] + [409] * 5
    (grant,) = [g for g in groups if g["token"]]
    original = grant["items"][0]
    assert {g["items"][0]["id"] for g in groups} == {original["id"]}
    assert all("up" not in g["items"][0] for g in groups if not g["token"])
    payload = {"token": grant["token"], "items": [[original["id"], 200, 500, 80]]}
    for count in [1, 0]:
        r = await control.post("/_stream/finish", json=payload)
        assert r.json() == {"saved": count}
    duplicate = await submit(control, packet("x"), packet("x", 81))
    assert duplicate["items"][0]["body"]["response_body"] == {"refunded": 80}
    assert duplicate["items"][1]["error"] == "payload_mismatch"
    async with sessions() as db:
        assert (await db.scalars(select(StreamResult))).one().status == "succeeded"


async def test_incomplete_claim_does_not_consume_lease(control, sessions):
    grant = await submit(control, packet("one"), packet("two"))
    token = UUID(grant["token"])
    ids = [UUID(it["id"]) for it in grant["items"]]
    async with sessions.begin() as db:
        with pytest.raises(ValueError, match="Mismatched"):
            await stream.save(db, token, ids[::-1], [200, 200], [1, 1], [80, 80])
        assert await stream.save(db, uuid4(), ids, [200, 200], [1, 1], [80, 80]) == 0
        assert await stream.save(db, token, ids, [200, 200], [1, 1], [80, 79]) == 2
    result = await submit(control, packet("two"))
    assert result["items"][0]["error"] == "outcome_unknown"
    assert result["token"] == ""


async def test_orphan_claim_is_never_resent(control, sessions):
    grant = await submit(control, packet("lost"))
    async with sessions.begin() as db:
        await db.execute(text("UPDATE stream_leases SET created_at=now()-interval '1 minute'"))
    await stream.sweep(sessions)
    msg = grant["items"][0]
    replay = await submit(control, packet("lost"))
    assert replay["items"] == [{"id": msg["id"], "code": 409, "error": "outcome_unknown"}]
    late = await control.post(
        "/_stream/finish", json={"token": grant["token"], "items": [[msg["id"], 200, 50, 80]]}
    )
    assert late.json() == {"saved": 0}
    async with sessions() as db:
        assert (await db.scalars(select(StreamResult))).one().status == "outcome_unknown"


async def test_invalid_item_does_not_poison_neighbors(control, sessions):
    bad = packet("forged")
    bad[3] += " "
    g = await submit(
        control, bad, packet("valid"), packet("invalid", 0), packet("valid"), packet("high", 170)
    )
    assert [it["code"] for it in g["items"]] == [401, 202, 422, 409, 202]
    assert g["items"][-1]["status"] == "awaiting_approval"
    assert sum("up" in it for it in g["items"]) == 1
    async with sessions() as db:
        rows = (await db.scalars(select(StreamAction))).all()
        assert {a.key: a.compact for a in rows} == {"valid": True, "high": False}
    replay = await submit(control, packet("high", 10))
    assert replay["items"][0]["error"] == "payload_mismatch"


async def test_injected_admission_rollback_does_not_grant(control, sessions):
    async with sessions.begin() as db:
        await db.execute(text("ALTER TABLE stream_leases ADD CONSTRAINT stop_test CHECK(false)"))
    with pytest.raises(Exception, match="stop_test"):
        await submit(control, packet("rollback"))
    async with sessions() as db:
        assert not (await db.scalars(select(StreamAction))).all()
