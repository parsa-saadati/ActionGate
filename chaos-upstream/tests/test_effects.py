"""Exercise the private benchmark hook without exposing it in normal deployments."""

import asyncio
from uuid import uuid4

import httpx

from main import Environment, Plan, Refund, create_app


def test_effect_export_is_opt_in_and_authenticated(monkeypatch):
    asyncio.run(check_export(monkeypatch))


async def check_export(monkeypatch):
    demo = uuid4()

    def session():
        transport = httpx.ASGITransport(app=create_app(token, demo))
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    path = f"/_control/environments/{demo}/effects"
    token = uuid4().hex
    headers = {"X-Chaos-Token": token}
    monkeypatch.delenv("CHAOS_BENCHMARK", raising=False)
    async with session() as client:
        assert (await client.get(path, headers=headers)).status_code == 404

    monkeypatch.setenv("CHAOS_BENCHMARK", "1")
    async with session() as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=headers)).text == ""
        for key in ("first", "first", "second"):
            reply = await client.post(
                "/api/refunds",
                json={"amount": 28, "currency": "USD"},
                headers=headers | {"X-Chaos-Environment": str(demo), "Idempotency-Key": key},
            )
            assert reply.status_code == 200
        assert (
            await client.get(path, headers=headers)
        ).text == "first\t28\tUSD\t1\nsecond\t28\tUSD\t1\n"


def test_lost_reply_and_replayed_effect_distinguished_from_cached_response():
    env = Environment(Plan(supports_idempotency=True), effects={})
    refund = Refund(amount=4, currency="USD")
    env.record(refund, "key", fault="lost_response")
    env.record(refund, "key")
    assert env.effects == {"key": (refund, 1)}
    env.cache.clear()
    env.record(refund, "key")
    assert env.effects == {"key": (refund, 2)}
