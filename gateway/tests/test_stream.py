"""Validate the lease boundary even when the relay dies or repeats a write."""

import asyncio
import hmac
import json
import time
from unittest.mock import AsyncMock, MagicMock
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


async def test_outbox_rolls_back_and_repeats_the_same_events_after_redis_error(control, sessions):
    from app.events import channel, sse_packet

    grant = await submit(control, packet("events-1"), packet("events-2"))
    ids = [it["id"] for it in grant["items"]]
    payload = {"token": grant["token"], "items": [[uid, 200, 100, 80] for uid in ids]}
    assert (await control.post("/_stream/finish", json=payload)).json() == {"saved": 2}

    redis = MagicMock()
    pipe = redis.pipeline.return_value.__aenter__.return_value
    pipe.publish = MagicMock()
    pipe.execute = AsyncMock(side_effect=[ConnectionError("interrupted"), None])
    with pytest.raises(ConnectionError, match="interrupted"):
        await stream.publish_stream(sessions, redis)
    first = list(pipe.publish.call_args_list)
    assert len(first) == 2
    pipe.publish.reset_mock()
    await stream.publish_stream(sessions, redis)
    assert pipe.publish.call_args_list == first
    frames = []
    for call in first:
        topic, data = call.args
        assert topic == channel(ENVIRONMENT)
        raw = sse_packet(data.encode())
        frames.extend(
            json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")
        )
    assert len({e["event_id"] for e in frames}) == len(frames) == 6
    for uid in ids:
        assert [(e["version"], e["status"]) for e in frames if e["action_id"] == uid] == [
            (1, "queued"),
            (2, "executing"),
            (3, "succeeded"),
        ]
    await stream.publish_stream(sessions, redis)
    assert pipe.execute.await_count == 2


@pytest.mark.parametrize(
    ("amount", "currency", "result"),
    [(2, "USD", "matched"), (1, "USD", "mismatch"), (2, "EUR", "mismatch")],
)
async def test_journal_inspection_is_read_only_and_checks_amount_and_unit(amount, currency, result):
    from app.stream_inspect import inspect_effect

    key = uuid4()

    def receive(request):
        assert request.method == "GET"
        if request.url.path == "/stats":
            return httpx.Response(200, json={"effects": 1})
        assert request.url.path == "/effects"
        return httpx.Response(200, text=f"{key.hex}\t2\tUSD\n")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(receive), base_url="http://receiver"
    ) as client:
        assert await inspect_effect(client, key, amount, currency) == result
        assert await inspect_effect(client, uuid4(), amount, currency) == "not_observed"


async def test_incomplete_journal_is_not_mistaken_for_a_missing_effect():
    from app.stream_inspect import inspect_effect

    def receive(request):
        if request.url.path == "/stats":
            return httpx.Response(200, json={"effects": 1})
        return httpx.Response(200, content=b"")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(receive), base_url="http://receiver"
    ) as client:
        with pytest.raises(ValueError, match="incomplete"):
            await inspect_effect(client, uuid4(), 1, "USD")
