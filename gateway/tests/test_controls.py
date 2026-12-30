import asyncio
import hmac
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from dotenv import dotenv_values
from redis.asyncio import Redis

from app.core.limits import consume, consume_batch
from app.core.security import (
    CHAOS_ORIGIN,
    AgentIdentity,
    authorize_target,
    verify_action_read,
    verify_execute,
)
from app.engine.policy import PolicyEngine, Rule, parse_rule
from app.seed import POLICIES, RULES

ROOT = Path(__file__).resolve().parents[2]
V = json.loads((ROOT / "contracts/fixtures/signing.json").read_text())
NOW = int(V["timestamp"])
PUBLIC = "https://payments.example"
AGENT = AgentIdentity(
    uuid4(), UUID(V["agent_id"]), V["test_secret"].encode(), (CHAOS_ORIGIN, PUBLIC), 5
)
RAW = V["raw_body"].encode()
REQ = json.loads(RAW)
HEADERS = {
    "X-Agent-Id": V["agent_id"],
    "X-Timestamp": V["timestamp"],
    "X-Signature-256": V["execute_signature"],
    "Idempotency-Key": REQ["idempotency_key"],
}


def test_verified_bytes_and_path():
    for offset in (-300, 300):
        assert verify_execute(AGENT, HEADERS, RAW, now=NOW + offset) == REQ | {"headers": {}}
    with pytest.raises(PermissionError):
        verify_execute(AGENT, HEADERS, RAW + b" ", now=NOW)
    with pytest.raises(ValueError):
        verify_execute(AGENT, HEADERS | {"Idempotency-Key": "other"}, RAW, now=NOW)
    read = HEADERS | {"X-Signature-256": V["get_signature"]}
    verify_action_read(AGENT, read, UUID(V["get_path"].split("/")[-1]), now=NOW)
    with pytest.raises(PermissionError):
        verify_action_read(AGENT, read, uuid4(), now=NOW)


@pytest.mark.parametrize("offset", [-301, 301])
def test_clock_skew(offset):
    with pytest.raises(PermissionError):
        verify_execute(AGENT, HEADERS, RAW, now=NOW + offset)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"method":"PUT",' + RAW[1:],
        json.dumps(REQ | {"headers": {"x-chaos-token": "user"}}).encode(),
    ],
)
def test_reject_ambiguous_request(raw):
    sig = hmac.digest(AGENT.secret, V["timestamp"].encode() + b"." + raw, "sha256").hex()
    with pytest.raises(ValueError):
        verify_execute(AGENT, HEADERS | {"X-Signature-256": sig}, raw, now=NOW)


async def test_dns_and_sandbox():
    async def resolve(host, port):
        assert (host, port) == ("payments.example", 443)
        return ["1.1.1.1"]

    target = await authorize_target(AGENT, PUBLIC + "/pay?q=abc", resolve=resolve)
    assert (target.address, target.path) == ("1.1.1.1", "/pay?q=abc")
    for url in (
        PUBLIC + ".else/pay",
        PUBLIC + ":8443/pay",
        PUBLIC + "@other/pay",
        CHAOS_ORIGIN + "/health",
    ):
        with pytest.raises(PermissionError):
            await authorize_target(AGENT, url, resolve=resolve)
    with pytest.raises(PermissionError):
        await authorize_target(AGENT, PUBLIC + "/pay", sandbox=True, resolve=resolve)
    assert (await authorize_target(AGENT, REQ["target_url"], sandbox=True)).host == "chaos-upstream"


@pytest.mark.parametrize(
    "ip", ["127.0.0.1", "169.254.169.254", "10.0.0.3", "::1", "fc00::1", "224.0.0.1"]
)
async def test_forbidden_dns(ip):
    async def resolve(*args):
        return ["1.1.1.1", ip]

    with pytest.raises(PermissionError):
        await authorize_target(AGENT, PUBLIC, resolve=resolve)


async def test_redis_sliding_window():
    port = os.getenv("REDIS_PORT") or dotenv_values(ROOT / ".env").get("REDIS_PORT") or 56379
    env, other, agent, second = uuid4(), uuid4(), uuid4(), uuid4()
    async with Redis(host="127.0.0.1", port=int(port)) as redis:
        try:
            results = await asyncio.gather(*(consume(redis, env, 4, agent, 3) for _ in range(12)))
            assert results.count(0) == 3
            assert all(0 <= time <= 60 for time in results)
            assert await consume(redis, env, 4, second, 3) == 0
            assert await consume(redis, env, 4, second, 3) > 0
            assert await consume(redis, other, 4, agent, 3) == 0
            partial = await consume_batch(redis, other, 4, agent, 3, 7)
            assert partial[:2] == [0, 0] and all(0 < wait <= 60 for wait in partial[2:])
            shared = await consume_batch(redis, other, 4, second, 3, 2)
            assert shared[0] == 0 and 0 < shared[1] <= 60
            key = f"ag:{{{env}}}:rpm"
            assert 0 < await redis.ttl(key) <= 60
            await redis.zadd(key, {"expired": 0})
            assert await consume(redis, env, 5) == 0
            assert await redis.zcard(key) == 5
            # A compact multi-member ZADD must still charge every key independently.
            full = await consume_batch(redis, env, 133, second, 129, 128)
            assert full == [0] * 128
            assert await redis.zcard(key) == 133
            assert await redis.zcard(f"{key}:{second}") == 129
            assert await consume(redis, env, 133) > 0
        finally:
            for uid in (env, other):
                prefix = f"ag:{{{uid}}}:rpm"
                await redis.delete(prefix, f"{prefix}:{agent}", f"{prefix}:{second}")


def test_rules_and_dry_run():
    engine = PolicyEngine(
        [
            (uid, 1, Rule.model_validate(rule))
            for uid, rule in reversed(list(zip(POLICIES, RULES, strict=True)))
        ]
    )
    assert engine.dry_run(REQ) == {
        "effect": "REQUIRE_APPROVAL",
        "matched_policy_id": str(POLICIES[0]),
        "approval_ttl_minutes": 60,
    }
    assert engine.evaluate(REQ | {"body": {"amount": 100}}).effect == "ALLOW"
    for body in ({}, {"amount": True}, {"amount": "150"}):
        with pytest.raises(ValueError):
            engine.evaluate(REQ | {"body": body})
    assert PolicyEngine([]).dry_run(REQ | {"method": "DELETE"}) == {"effect": "DENY"}
    assert parse_rule(json.dumps(RULES[0]), format="json").effect == "REQUIRE_APPROVAL"


def test_revision_priority_and_wildcards():
    rule = parse_rule("""
name: example
priority: 1
match: {method: POST, target_pattern: '*refunds?x=*', conditions: []}
effect: DENY
""")
    uid = POLICIES[0]
    req = REQ | {"target_url": REQ["target_url"] + "?x=3"}
    assert PolicyEngine([(uid, 1, rule)]).evaluate(req).effect == "DENY"
    assert PolicyEngine([(uid, 1, rule)]).evaluate(REQ).effect == "ALLOW"
    newer = rule.model_copy(update={"is_active": False})
    assert PolicyEngine([(uid, 2, newer), (uid, 1, rule)]).evaluate(req).effect == "ALLOW"
    with pytest.raises(ValueError):
        parse_rule("name: A\nname: B")
