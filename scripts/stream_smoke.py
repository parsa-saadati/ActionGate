"""Acceptance suite for an isolated stack owned by scripts.stream_run."""

import json
from concurrent.futures import ThreadPoolExecutor

import httpx

from examples.python_sdk_client import ActionGate
from scripts.check_core import TARGET, check, until

AGENT = "10000000-0000-4000-8000-000000000013"


def smoke(compose, env):
    def addr(service):
        return "http://" + compose("port", service, "8000", capture=True).strip()

    def stats():
        return json.loads(
            compose(
                "exec",
                "-T",
                "worker",
                "python",
                "-c",
                "import httpx,os;print(httpx.get('http://stream-receiver:8000/stats',headers={'X-Chaos-Token':os.environ['STREAM_RECEIVER_TOKEN']},trust_env=False).text)",
                capture=True,
            )
        )

    def sql(query):
        return compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "actiongate",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            query,
            capture=True,
        ).strip()

    with httpx.Client(base_url=addr("relay"), timeout=15, trust_env=False) as api:
        user = ActionGate(api, AGENT, env["AG_STREAM_SECRET"])
        other = ActionGate(
            api, "10000000-0000-4000-8000-000000000012", env["ACTIONGATE_DEMO_KEY_2"]
        )

        def submit(key, amount=41, tamper=False, method="POST", target=TARGET):
            body = json.dumps(
                {
                    "method": method,
                    "body": {"amount": amount, "currency": "USD"},
                    "target_url": target,
                    "idempotency_key": key,
                }
            ).encode()
            return api.post(
                "/v1/execute",
                content=body + (b" " if tamper else b""),
                headers=user.headers(body)
                | {"Idempotency-Key": key, "Content-Type": "application/json"},
            )

        def get(uid, sender=user):
            path = f"/v1/actions/{uid}"
            return api.get(path, headers=sender.headers(("GET." + path).encode()))

        assert api.post("/_stream/finish").status_code == 404
        assert api.post(addr("gateway") + "/_stream/admit", json=[]).status_code == 401
        check(submit("bad-sig", tamper=True), 401)
        check(submit("bad-amount", -1), 422)
        check(
            submit("bad-target", target="http://not-allowed.invalid/api/refunds"), 403
        )
        check(submit("blocked", method="DELETE"), 403)
        with ThreadPoolExecutor(12) as pool:
            responses = list(pool.map(lambda i: submit("same"), range(24)))
        assert sum(r.status_code == 202 for r in responses) == 1
        assert all(r.status_code in (200, 202, 409) for r in responses)
        ids = {r.json()["action_id"] for r in responses}
        assert len(ids) == 1
        uid = ids.pop()
        saved = until(
            lambda: check(get(uid), 200, "Action"), lambda r: r["status"] == "succeeded"
        )
        assert saved["response_body"] == {"refunded": 41} and saved["version"] == 3
        assert len(saved["attempts"]) == 1
        check(get(uid, other), 404)
        assert check(submit("same", 42), 409)["code"] == "payload_mismatch"
        assert check(submit("same"), 200, "Action") == saved
        assert stats() == {"calls": 1, "effects": 1}
        print(
            "Signed contract, denial, scope, simultaneous keys and confirmed replay passed"
        )
        token = compose(
            "exec", "-T", "gateway", "python", "-m", "app.operator", capture=True
        ).strip()
        op = {"Cookie": "ag_session=" + token, "Origin": "http://127.0.0.1:18080"}
        review = submit("review", 151)
        assert (
            review.status_code == 202 and review.json()["status"] == "awaiting_approval"
        ), review.text
        task = api.get("/v1/approvals", headers=op).raise_for_status().json()[0]["id"]
        assert submit("review", 151).status_code == 409
        api.post(f"/v1/approvals/{task}/approve", headers=op).raise_for_status()
        until(
            lambda: get(review.json()["action_id"]).json(),
            lambda r: r["status"] == "succeeded",
        )
        assert stats() == {"calls": 2, "effects": 2}

        def read(path):
            return api.get(path, headers=op).raise_for_status().json()

        console = read("/v1/console")
        record = next(a for a in console["items"] if a["action_id"] == uid)
        assert [v["status"] for v in record["history"]] == [
            "queued",
            "executing",
            "succeeded",
        ]
        assert read("/v1/metrics")["total_actions"] == 3
        assert (
            read("/v1/console/traffic?minutes=1")["environment_id"]
            == console["environment_id"]
        )
        path = "/v1/actions?limit=1"
        seen = set()
        while True:
            page = read(path)
            fresh = page["items"][0]["action_id"]
            assert fresh not in seen
            seen.add(fresh)
            if not page["next_cursor"]:
                break
            path = "/v1/actions?limit=1&cursor=" + page["next_cursor"]
        assert len(seen) == 3 and uid in seen
        print(
            "Human approval through the same receiver, mixed pages and console history passed"
        )
        # Service outage before delivery cannot cause an automatic second POST.
        compose("stop", "stream-receiver")
        dropped = submit("lost")
        assert dropped.status_code == 202, dropped.text
        lost = dropped.json()["action_id"]
        until(lambda: get(lost).json(), lambda r: r["status"] == "outcome_unknown")
        compose("start", "stream-receiver")
        compose("restart", "relay")
        # Docker may reassign the ephemeral host port when the relay restarts.
        api.base_url = addr("relay")

        def health():
            try:
                return api.get("/health").status_code
            except httpx.HTTPError:
                return None

        until(health, lambda code: code == 200)
        assert check(submit("lost"), 409)["code"] == "outcome_unknown"
        assert check(submit("same"), 200, "Action") == saved
        assert stats() == {"calls": 0, "effects": 2}

        def inspect(action_id, ok):
            out = compose(
                "exec",
                "-T",
                "worker",
                "python",
                "-m",
                "app.stream_inspect",
                action_id,
                capture=True,
                check=ok,
            )
            return json.loads(out)

        confirmed = inspect(uid, True)
        missing = inspect(lost, False)
        assert confirmed["journal"] == "matched" and confirmed["status"] == "succeeded"
        assert (
            missing["journal"] == "not_observed"
            and missing["status"] == "outcome_unknown"
        )
        assert stats() == {"calls": 0, "effects": 2}
        # Suspend the agent through the same persistent control plane.
        sql(f"UPDATE agents SET is_active=false WHERE id='{AGENT}'")
        blocked = submit("disabled")
        check(blocked, 401)
        sql(f"UPDATE agents SET is_active=true,max_rpm=1 WHERE id='{AGENT}'")
        quota = submit("quota")
        check(quota, 429)
        assert int(quota.headers["Retry-After"]) > 0
        assert stats() == {"calls": 0, "effects": 2}
        print(
            "Outage, restart, unknown-outcome fence, durable effects, revocation and shared quota passed"
        )
