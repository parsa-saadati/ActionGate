"""Concurrency, authorization and durable completion at the console boundary."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.core.sandbox import credential
from app.engine.idempotency import Decision, admit
from app.engine.retry import TARGET
from app.events import publish, sse_packet
from app.main import app
from app.models import ActionRequest, ExecutionAttempt, Session
from app.seed import AGENTS, ENVIRONMENT, POLICIES
from app.worker import claim, run_once


@pytest.fixture
async def submitted(sessions):
    async with sessions.begin() as db:
        db.add(
            Session(
                environment_id=ENVIRONMENT,
                identity_ref="observer",
                role="operator",
                credential_ref=credential("observer"),
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        result = await admit(
            db,
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            header_key="queued",
            request={
                "method": "POST",
                "target_url": TARGET,
                "idempotency_key": "queued",
                "body": {"amount": 31, "currency": "USD"},
            },
            decision=Decision("ALLOW"),
        )
        return result.action.id


@pytest.mark.parametrize("route", ["/v1/actions", "/v1/console"])
async def test_snapshot_under_exclusive_action_lock_and_revocation(
    sessions, submitted, route, monkeypatch
):
    redis = AsyncMock()
    redis.eval.side_effect = lambda *args: ["closed", 0, 0] if "read" in args else 0
    monkeypatch.setattr(app.state, "redis", redis, raising=False)
    monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
        cookies={"ag_session": "observer"},
    ) as client:
        async with sessions.begin() as writer:
            await writer.execute(select(ActionRequest).with_for_update())
            reply = await asyncio.wait_for(client.get(route), 2)
            assert reply.status_code == 200
            row = reply.json()["items"][0]
            assert row["action_id"] == str(submitted)
            assert row["status"] == "queued" and not row["attempts"]
            if route == "/v1/console":
                assert [e["status"] for e in row["history"]] == ["queued"]
        async with sessions.begin() as db:
            await db.execute(update(Session).values(revoked_at=datetime.now(UTC)))
        assert (await client.get(route)).status_code == 401


@pytest.mark.parametrize(
    ("code", "failures", "executions"),
    [("40P01", 1, 2), ("40001", 2, 3), ("40P01", 5, 3), ("23514", 1, 1)],
)
async def test_retry_only_result_transaction(sessions, submitted, code, failures, executions):
    # Sequence changes survive rollback so the trigger counts actual SQL attempts.
    async with sessions.begin() as db:
        await db.execute(text("CREATE SEQUENCE save_count"))
        await db.execute(
            text(f"""
            CREATE FUNCTION fail_save() RETURNS trigger LANGUAGE plpgsql
            SET search_path FROM CURRENT AS $$
            BEGIN
              IF nextval('save_count') <= {failures} THEN
                 RAISE EXCEPTION 'test transaction abort' USING ERRCODE = '{code}';
              END IF;
              RETURN NEW;
            END $$""")
        )
        await db.execute(
            text("""
            CREATE TRIGGER abort_save BEFORE INSERT ON execution_attempts
            FOR EACH ROW EXECUTE FUNCTION fail_save()""")
        )
    refund = AsyncMock(return_value=httpx.Response(200, json={"refunded": 31}))
    async with httpx.AsyncClient(
        base_url="http://chaos-upstream:8000", transport=httpx.MockTransport(refund)
    ) as client:
        if executions <= failures:
            with pytest.raises(DBAPIError):
                await run_once(sessions, client)
        else:
            assert await run_once(sessions, client)
    refund.assert_awaited_once()
    async with sessions() as db:
        assert await db.scalar(text("SELECT last_value FROM save_count")) == executions
        saved = executions > failures
        action = await db.get(ActionRequest, submitted)
        assert action.status == ("succeeded" if saved else "executing")
        assert len((await db.scalars(select(ExecutionAttempt))).all()) == int(saved)


async def test_full_stream_and_latest_notification(sessions, submitted):
    await claim(sessions)
    pipe = MagicMock()
    pipe.execute = AsyncMock()
    redis = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipe
    await publish(sessions, redis)
    pipe.publish.assert_called_once()
    raw = pipe.publish.call_args.args[1].encode()
    for latest, expected in [(False, [1, 2]), (True, [2])]:
        frames = sse_packet(raw, latest=latest)
        records = [
            json.loads(line[6:]) for line in frames.splitlines() if line.startswith("data: ")
        ]
        assert [r["version"] for r in records] == expected
        assert all(r["action_id"] == str(submitted) for r in records)
        assert all("id: " + r["event_id"] + "\n" in frames for r in records)
    assert sse_packet(raw.splitlines()[0]).count("data: ") == 1


async def test_console_keeps_older_review_and_aggregates_all_pages(
    sessions, submitted, monkeypatch
):
    redis = AsyncMock()
    redis.eval.side_effect = lambda *args: ["closed", 0, 0] if "read" in args else 0
    monkeypatch.setattr(app.state, "redis", redis, raising=False)
    monkeypatch.setattr(app.state, "sessions", sessions, raising=False)
    async with sessions.begin() as db:
        review = await admit(
            db,
            environment_id=ENVIRONMENT,
            agent_id=AGENTS[0],
            header_key="review",
            request={
                "method": "POST",
                "target_url": TARGET,
                "idempotency_key": "review",
                "body": {"amount": 150, "currency": "USD"},
            },
            decision=Decision("REQUIRE_APPROVAL", POLICIES[0], 1, 60),
        )
    async with sessions.begin() as db:
        await db.execute(
            text("""
          INSERT INTO action_requests(environment_id,agent_id,idempotency_key,payload_sha256,
                request,policy_decision,status)
          SELECT environment_id,agent_id,'page-'||i,payload_sha256,
                 request || jsonb_build_object('idempotency_key','page-'||i),'ALLOW','queued'
          FROM action_requests CROSS JOIN generate_series(1,250) i
          WHERE id=:uid"""),
            {"uid": submitted},
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
        cookies={"ag_session": "observer"},
    ) as client:
        first = (await client.get("/v1/console", params={"focus": str(submitted)})).json()
        assert len(first["items"]) == 250
        assert {r["action_id"] for r in first["related"]} == {str(submitted), str(review.action.id)}
        assert first["next_cursor"] == first["items"][-1]["action_id"]
        last = (await client.get("/v1/console", params={"cursor": first["next_cursor"]})).json()
        assert len(last["items"]) == 2 and last["next_cursor"] is None
        for minutes in [1, 15, 60, 360]:
            res = await client.get("/v1/console/traffic", params={"minutes": minutes})
            assert res.status_code == 200
            data = res.json()
            assert data["pending"] == 1 and len(data["buckets"]) == 60
            assert sum(sum(b) for b in data["buckets"]) == 252
        assert (await client.get("/v1/console/traffic?minutes=0")).status_code == 422
        client.cookies.clear()
        assert (await client.get("/v1/console/traffic")).status_code == 401
