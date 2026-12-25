"""Exercise signed intake, reviewer decision and an actual TLS receiver on loopback."""

import asyncio
import hmac
import json
import shutil
import ssl
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.core.security import Destination
from app.core.webhook import configured
from app.engine import webhook
from app.engine.policy import PolicyEngine
from app.engine.review import review
from app.main import app
from app.models import ActionRequest, ApprovalTask
from app.seed import ENVIRONMENT, seed
from app.worker import run_once

URL = "https://receiver.example/events"
KEY = b"k" * 40


@pytest.mark.parametrize(
    "target",
    [
        "http://receiver.example/events",
        "https://bad@receiver.example/x",
        "https://receiver.example/../x",
        "https://receiver.example/x?secret=1",
    ],
)
def test_endpoint_is_fixed_https(monkeypatch, target):
    monkeypatch.setenv("AG_WEBHOOK_URL", target)
    with pytest.raises(ValueError):
        configured()


def request(uid, target, key, body):
    raw = json.dumps(
        {"method": "POST", "target_url": target, "idempotency_key": key, "body": body}
    ).encode()
    stamp = str(int(time.time()))
    return dict(
        content=raw,
        headers={
            "X-Agent-Id": str(uid),
            "Idempotency-Key": key,
            "X-Timestamp": stamp,
            "X-Signature-256": hmac.digest(KEY, stamp.encode() + b"." + raw, "sha256").hex(),
        },
    )


async def test_delivery_is_scoped_signed_reviewed_and_tls_verified(
    sessions, engine, monkeypatch, tmp_path
):
    openssl = shutil.which("openssl") or "C:/Program Files/Git/usr/bin/openssl.exe"
    if not Path(openssl).is_file():
        pytest.skip("OpenSSL command required for the local receiver")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=receiver.example",
            "-addext",
            "subjectAltName=DNS:receiver.example",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        capture_output=True,
        check=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    messages = []

    async def receive(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in head[1:] if line)}
        body = json.loads(await reader.readexactly(int(headers["content-length"])))
        messages.append((head[0], headers, body))
        writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    monkeypatch.setenv("AG_WEBHOOK_URL", URL)
    monkeypatch.setenv("AG_WEBHOOK_TOKEN", "t" * 36)
    uid = configured().agent_id
    async with engine.begin() as conn:
        await seed(conn)
    redis = AsyncMock()
    redis.eval.return_value = 0
    for name, value in (
        ("redis", redis),
        ("sessions", sessions),
        ("keys", {uid: ("AG_WEBHOOK_KEY", KEY)}),
    ):
        monkeypatch.setattr(app.state, name, value, raising=False)
    event = {"order_id": "ORD-8042", "event": "shipment.ready", "items": [1, 2]}
    assert (
        PolicyEngine([]).evaluate({"target_url": URL, "method": "POST", "body": event}).effect
        == "DENY"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as api:

        async def submit(url=URL, key="shipment-8042", body=event):
            return await api.post("/v1/execute", **request(uid, url, key, body))

        results = await asyncio.gather(
            submit(),
            submit(),
            submit(URL + "/other"),
            submit(body={}),
            submit(key="invalid", body={"note": "\x00"}),
        )
        assert sorted(r.status_code for r in results) == [202, 403, 409, 409, 422]
        winner = next(r.json() for r in results if r.status_code == 202)
        assert winner["status"] == "awaiting_approval"
        assert not await run_once(sessions, api)
        async with sessions.begin() as db:
            task = await db.scalar(select(ApprovalTask))
            await review(db, ENVIRONMENT, task.id, "test-operator", True, None)
        server = await asyncio.start_server(receive, "127.0.0.1", 0, ssl=ctx)
        async with server:
            # Restrict the test replacement to DNS selection and the temporary test CA.
            pinned = Destination(
                "https://receiver.example",
                "127.0.0.1",
                server.sockets[0].getsockname()[1],
                "receiver.example",
                "/events",
            )
            monkeypatch.setattr(webhook, "authorize_target", AsyncMock(return_value=pinned))
            client = httpx.AsyncClient
            monkeypatch.setattr(
                webhook.httpx,
                "AsyncClient",
                lambda **kw: client(verify=ssl.create_default_context(cafile=str(cert)), **kw),
            )
            assert await run_once(sessions, api)
            saved = await submit()
            assert saved.status_code == 200 and saved.json()["response_body"] == {"delivered": True}
        async with sessions() as db:
            row = await db.scalar(select(ActionRequest))
            assert row.status == "succeeded" and str(row.id) == winner["action_id"]
            assert len(messages) == 1
            path, headers, body = messages[0]
            assert path == "POST /events HTTP/1.1" and body == event
            assert headers["authorization"] == "Bearer " + "t" * 36
            assert headers["host"] == "receiver.example"
            assert headers["idempotency-key"] == str(row.upstream_key)
            assert not any(h.startswith("x-chaos") for h in headers)
