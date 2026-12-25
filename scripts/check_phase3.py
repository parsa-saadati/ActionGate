"""Exercise browser sessions against the disposable check_core stack only."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime

import httpx
from jsonschema import Draft202012Validator, FormatChecker

ORIGIN = "https://actiongate.test"


def exercise_phase3(compose, api, chaos, spec):
    def validate(schema, data):
        Draft202012Validator(
            {
                "components": spec["components"],
                "$ref": f"#/components/schemas/{schema}",
            },
            format_checker=FormatChecker(),
        ).validate(data)
        return data

    def sql(statement):
        return compose(
            "exec",
            "-T",
            "postgres",
            "sh",
            "-ec",
            'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "$1"',
            "psql",
            statement,
            capture=True,
        ).strip()

    def until(read, condition):
        deadline = time.monotonic() + 9
        while True:
            result = read()
            if condition(result):
                return result
            if time.monotonic() > deadline:
                raise AssertionError(f"Deadline exceeded: {result}")
            time.sleep(0.2)

    def visit(stack):
        c = stack.enter_context(
            httpx.Client(
                base_url=api.base_url.join("/v1/"),
                headers={"Origin": ORIGIN},
                trust_env=False,
                timeout=8,
            )
        )
        r = c.post("sandbox/session").raise_for_status()
        assert r.status_code == 201
        for flag in ["HttpOnly", "Secure", "SameSite=Lax"]:
            assert flag in r.headers["set-cookie"]
        # The test network uses HTTP loopback. Keep the actual Secure flag intact.
        c.headers["Cookie"] = "ag_session=" + r.cookies["ag_session"]
        data = validate("Session", r.json())
        assert c.get("sandbox/session").json() == data
        return c, data["environment_id"]

    def scenario(c, name, key=None):
        headers = {"Idempotency-Key": key} if key else {}
        r = c.post("chaos/run-scenario", headers=headers, json={"scenario": name})
        assert r.status_code == 202, (r.status_code, r.text)
        return r.json()["action_ids"][0]

    def read(c, uid, status):
        return until(
            lambda: validate(
                "Action", c.get("actions/" + uid).raise_for_status().json()
            ),
            lambda row: row["status"] == status,
        )

    def stats(uid):
        return chaos.get("/_control/environments/" + uid).raise_for_status().json()

    def frames(lines, action, status):
        versions = []
        for line in lines:
            if line.startswith("data:"):
                event = validate("Event", json.loads(line[5:]))
                assert event["action_id"] == action
                versions.append(event["version"])
                if event["status"] == status:
                    return versions
        raise AssertionError("Stream closed early")

    assert api.get("/v1/metrics").status_code == 401
    assert (
        api.post(
            "/v1/sandbox/session", headers={"Origin": "https://other.test"}
        ).status_code
        == 403
    )
    operator = compose(
        "exec", "-T", "gateway", "python", "-m", "app.operator", capture=True
    ).strip()
    headers = {"Cookie": "ag_session=" + operator, "Origin": ORIGIN}
    pending = api.get("/v1/approvals", headers=headers).raise_for_status().json()
    assert len(pending) == 1
    assert (
        api.post(
            "/v1/chaos/run-scenario", headers=headers, json={"scenario": "success"}
        ).status_code
        == 403
    )
    task = pending[0]["id"]
    result = api.post(
        f"/v1/approvals/{task}/approve", headers=headers
    ).raise_for_status()
    assert validate("Approval", result.json())["reviewer_name"] == "local-operator"
    until(
        lambda: api.get(
            "/v1/actions/" + pending[0]["action_id"], headers=headers
        ).json(),
        lambda row: row["status"] == "succeeded",
    )

    with ExitStack() as stack:
        a, env_a = visit(stack)
        b, env_b = visit(stack)
        assert env_a != env_b
        assert (
            a.post(
                "chaos/run-scenario",
                json={"scenario": "success", "environment_id": env_b},
            ).status_code
            == 422
        )
        assert (
            a.post(
                "chaos/run-scenario",
                json={"scenario": "success"},
                headers={"Origin": "https://other.test"},
            ).status_code
            == 403
        )
        with a.stream("GET", "actions/stream") as feed:
            lines = feed.raise_for_status().iter_lines()
            assert next(lines) == ": connected"
            other = scenario(b, "high_refund", "identical")
            action = scenario(a, "high_refund", "identical")
            assert other != action
            duplicate = a.post(
                "chaos/run-scenario",
                json={"scenario": "high_refund"},
                headers={"Idempotency-Key": "identical"},
            )
            assert (
                duplicate.status_code == 409 and duplicate.json()["action_id"] == action
            )
            assert b.get("actions/" + action).status_code == 404
            task = validate("Approval", a.get("approvals").json()[0])["id"]
            path = f"approvals/{task}/"
            assert b.post(path + "approve").status_code == 404
            assert b.post(path + "reject").status_code == 404
            assert (
                a.post(path + "approve", json={"reviewer_name": "fake"}).status_code
                == 422
            )
            with ThreadPoolExecutor(max_workers=2) as pool:
                reviews = list(
                    pool.map(
                        lambda _: a.post(path + "approve", json={"note": "ok"}),
                        range(2),
                    )
                )
            assert sorted(r.status_code for r in reviews) == [200, 409]
            assert a.post(path + "reject").status_code == 409
            assert frames(lines, action, "succeeded") == [1, 2, 3, 4]
            assert len(read(a, action, "succeeded")["attempts"]) == 1
            assert stats(env_a)["calls"] == 1
        other_task = b.get("approvals").json()[0]["id"]
        assert b.post(f"approvals/{other_task}/reject").json()["status"] == "rejected"
        assert not read(b, other, "rejected")["attempts"]
        expiring = scenario(b, "high_refund")
        expired_id = b.get("approvals").json()[0]["id"]
        sql(f"UPDATE approval_tasks SET expires_at=now() WHERE id='{expired_id}'")
        assert b.post(f"approvals/{expired_id}/approve").status_code == 409
        assert not read(b, expiring, "expired")["attempts"]
        timer = scenario(b, "high_refund")
        sql(f"UPDATE approval_tasks SET expires_at=now() WHERE action_id='{timer}'")
        assert not read(b, timer, "expired")["attempts"]
        assert chaos.get("/_control/environments/" + env_b).status_code == 404
        print(
            "Operator and visitor review, expiry, SSE and cross-session boundaries passed"
        )

        rule = {
            "name": "test",
            "priority": 0,
            "match": {"method": "POST", "target_pattern": "*", "conditions": []},
            "effect": "DENY",
        }
        policy = validate(
            "Policy", a.post("policies", json=rule).raise_for_status().json()
        )
        path = "policies/" + policy["id"]
        assert b.patch(path, json={"is_active": False}).status_code == 404
        payload = {
            "target_url": "http://chaos-upstream:8000/api/refunds",
            "method": "POST",
            "body": {"amount": 80, "currency": "USD"},
        }
        assert a.post("policies/dry-run", json=payload).json()["effect"] == "DENY"
        assert b.post("policies/dry-run", json=payload).json()["effect"] == "ALLOW"
        assert (
            a.get("metrics").json()["total_actions"] == 1 and stats(env_a)["calls"] == 1
        )
        assert (
            a.post("chaos/run-scenario", json={"scenario": "success"}).status_code
            == 403
        )
        assert a.patch(path, json={"effect": "REQUIRE_APPROVAL"}).status_code == 422
        a.patch(path, json={"is_active": False}).raise_for_status()
        assert len(a.get("policies").json()) == 4
        before = stats(env_a)
        lost = read(a, scenario(a, "lost_response"), "succeeded")
        assert [x["outcome"] for x in lost["attempts"]] == ["uncertain", "success"]
        after = stats(env_a)
        assert (
            after["calls"] == before["calls"] + 2
            and after["operations"] == before["operations"] + 1
        )
        throttle = read(a, scenario(a, "rate_limit"), "succeeded")["attempts"]
        assert throttle[0]["upstream_status_code"] == 429
        times = [datetime.fromisoformat(x["started_at"]) for x in throttle]
        assert (times[1] - times[0]).total_seconds() >= 1
        assert times[1] >= datetime.fromisoformat(throttle[0]["next_retry_at"])
        assert len(read(a, scenario(a, "timeout"), "succeeded")["attempts"]) == 2
        unavailable = read(a, scenario(a, "unavailable"), "dlq")
        assert len(unavailable["attempts"]) == 3
        letters = a.get("dlq").json()
        assert (
            len(letters) == 1
            and validate("DeadLetter", letters[0])["action_id"]
            == unavailable["action_id"]
        )
        assert b.get("dlq").json() == []
        replay_path = f"dlq/{letters[0]['id']}/replay"

        def replay(c, key, body):
            return c.post(replay_path, json=body, headers={"Idempotency-Key": key})

        assert replay(b, "foreign", {}).status_code == 404
        assert replay(a, "invalid", {"method": "DELETE"}).status_code == 422
        assert (
            replay(a, "invalid", {"body": {"amount": 0, "currency": "USD"}}).status_code
            == 422
        )
        assert (
            replay(a, unavailable["request"]["idempotency_key"], {}).status_code == 409
        )
        edited = {"body": {"amount": 150, "currency": "USD"}}
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: replay(a, "edited", edited), range(2)))
        assert sorted(r.status_code for r in replies) == [202, 409]
        child = next(r.json() for r in replies if r.status_code == 202)["action_id"]
        assert (
            next(r.json() for r in replies if r.status_code == 409)["action_id"]
            == child
        )
        assert replay(a, "another", {}).status_code == 409
        assert (
            read(a, child, "awaiting_approval")["replay_of"] == unavailable["action_id"]
        )
        task = a.get("approvals").json()[0]["id"]
        a.post(f"approvals/{task}/approve").raise_for_status()
        assert read(a, child, "succeeded")["response_body"] == {"refunded": 150}
        assert a.get("dlq").json() == []
        assert replay(a, "edited", edited).json()["action_id"] == child
        assert replay(a, "closed", {}).status_code == 409
        assert read(a, unavailable["action_id"], "dlq") == unavailable
        print(
            "Replay isolation, concurrent deduplication, new approval and closure passed"
        )
        first = a.get("actions?limit=1").json()
        second = a.get(
            "actions", params={"limit": 1, "cursor": first["next_cursor"]}
        ).json()
        assert second["items"][0]["action_id"] != first["items"][0]["action_id"]
        print(
            "Policy revision, dry run, Retry-After, timeout, lost response and DLQ passed"
        )

        a.post("circuits/chaos-upstream/reset").raise_for_status()
        scenario(a, "circuit_trip")
        until(
            lambda: validate("Circuit", a.get("circuits").json()[0]),
            lambda row: row["state"] == "open",
        )
        previous = stats(env_a)["calls"]
        blocked = scenario(a, "success")
        assert b.get("circuits").json()[0]["state"] == "closed"
        read(b, scenario(b, "success"), "succeeded")
        assert (
            stats(env_a)["calls"] == previous
            and not read(a, blocked, "queued")["attempts"]
        )
        assert a.post("circuits/chaos-upstream/reset").json()["state"] == "closed"
        read(a, blocked, "succeeded")
        # Drain the previous scenario before opening a fresh subscription. Frames
        # sent before the expiry transaction can still be buffered by the client.
        until(
            lambda: a.get("actions").json()["items"],
            lambda rows: all(
                row["status"] not in {"queued", "executing"} for row in rows
            ),
        )
        until(lambda: sql("SELECT count(*) FROM event_outbox"), lambda n: n == "0")
        with a.stream("GET", "actions/stream") as feed:
            lines = feed.raise_for_status().iter_lines()
            assert next(lines) == ": connected"
            sql(f"UPDATE environments SET expires_at=now() WHERE id='{env_a}'")
            assert a.get("actions").status_code == 401
            deadline = time.monotonic() + 5
            for line in lines:
                assert time.monotonic() < deadline and not line.startswith("data:")
        until(
            lambda: chaos.get("/_control/environments/" + env_a).status_code,
            lambda s: s == 404,
        )
        until(
            lambda: sql(f"SELECT count(*) FROM environments WHERE id='{env_a}'"),
            lambda n: n == "0",
        )
        assert b.get("metrics").status_code == 200
        assert b.delete("sandbox/session").status_code == 204
        assert b.get("metrics").status_code == 401
        until(
            lambda: chaos.get("/_control/environments/" + env_b).status_code,
            lambda s: s == 404,
        )
        print(
            "Circuit separation, reset, stream termination, expiry and cleanup passed"
        )
