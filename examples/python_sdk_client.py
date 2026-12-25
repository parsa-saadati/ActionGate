"""Synchronous example client, with bounded polling of the asynchronous API."""

import hashlib
import hmac
import json
import os
import time
from uuid import UUID, uuid4

import httpx

DONE = {"succeeded", "failed_fast", "dlq", "rejected", "expired", "outcome_unknown"}


class ActionGate:
    def __init__(self, client: httpx.Client, agent_id: str, secret: str, clock=time.time):
        self.client = client
        self.agent_id = str(UUID(agent_id))
        if not secret:
            raise ValueError("Missing signing key")
        self.secret = secret.encode()
        self.clock = clock

    def headers(self, payload: bytes):
        ts = str(int(self.clock()))
        signature = hmac.new(self.secret, ts.encode() + b"." + payload, hashlib.sha256)
        return {
            "X-Agent-Id": self.agent_id,
            "X-Timestamp": ts,
            "X-Signature-256": signature.hexdigest(),
        }

    def get(self, action_id: str):
        path = f"/v1/actions/{UUID(action_id)}"
        result = (
            self.client.get(
                path, headers=self.headers(("GET." + path).encode()), follow_redirects=False
            )
            .raise_for_status()
            .json()
        )
        if result["action_id"] != action_id:
            raise ValueError("Action identifier mismatch")
        return result

    def execute(self, target_url: str, body: dict, *, key: str, method: str = "POST"):
        req = {"target_url": target_url, "method": method, "body": body, "idempotency_key": key}
        raw = json.dumps(req, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        response = self.client.post(
            "/v1/execute",
            content=raw,
            follow_redirects=False,
            headers=self.headers(raw)
            | {"Idempotency-Key": key, "Content-Type": "application/json"},
        )
        if response.status_code == 409:
            error = response.json()
            if error["code"] in ("in_flight", "outcome_unknown"):
                return self.get(error["action_id"])
        return response.raise_for_status().json()

    def follow(self, receipt: dict, *, polls: int = 5, interval: float = 1):
        for _ in range(polls):
            if receipt["status"] in DONE:
                break
            time.sleep(interval)
            receipt = self.get(receipt["action_id"])
        return receipt


def configured(client: httpx.Client) -> ActionGate:
    return ActionGate(client, os.environ["AG_AGENT_ID"], os.environ["AG_SECRET"])


if __name__ == "__main__":
    key = os.environ.get("AG_REQUEST_KEY") or str(uuid4())
    print("Request key", key, flush=True)
    with httpx.Client(base_url=os.environ["AG_URL"], timeout=10, trust_env=False) as client:
        gateway = configured(client)
        result = gateway.execute(
            os.environ["AG_TARGET"], {"amount": 80, "currency": "USD"}, key=key
        )
        print(gateway.follow(result))
