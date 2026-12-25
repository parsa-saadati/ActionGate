"""Pure request checks and a DNS-pinned destination for the future execution worker."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import socket
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import rfc8785
from pydantic import BaseModel, ConfigDict, Field

CHAOS_ORIGIN = "http://chaos-upstream:8000"
KEY = r"^[A-Za-z0-9._:-]{1,128}$"


@dataclass(frozen=True)
class AgentIdentity:
    environment_id: UUID
    agent_id: UUID
    secret: bytes = field(repr=False)
    allowed_targets: tuple[str, ...]
    max_rpm: int
    active: bool = True


class Execute(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target_url: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    body: dict
    headers: dict[Annotated[str, Field(pattern=r"^[a-z0-9-]+$")], str] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, pattern=KEY)


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _headers(headers: Mapping[str, str]) -> dict[str, str]:
    pairs = headers.multi_items() if hasattr(headers, "multi_items") else headers.items()
    return _unique((name.lower(), value) for name, value in pairs)


def _verify(agent: AgentIdentity, headers: dict[str, str], payload: bytes, now: int | None):
    stamp = headers.get("x-timestamp", "")
    supplied = headers.get("x-signature-256", "")
    if (
        not agent.active
        or not agent.secret
        or headers.get("x-agent-id") != str(agent.agent_id)
        or not re.fullmatch(r"[0-9]{1,12}", stamp)
        or abs((int(time.time()) if now is None else now) - int(stamp)) > 300
        or not re.fullmatch("[0-9a-f]{64}", supplied)
    ):
        raise PermissionError("unauthorized")
    expected = hmac.digest(agent.secret, stamp.encode("ascii") + b"." + payload, hashlib.sha256)
    if not hmac.compare_digest(expected, bytes.fromhex(supplied)):
        raise PermissionError("unauthorized")


def verify_execute(agent, headers, raw, *, now=None, allowed_headers=frozenset()) -> dict:
    return verify_and_hash(agent, headers, raw, now=now, allowed_headers=allowed_headers)[0]


def verify_and_hash(
    agent: AgentIdentity,
    headers: Mapping[str, str],
    raw: bytes,
    *,
    now: int | None = None,
    allowed_headers: frozenset[str] = frozenset(),
) -> tuple[dict, str]:
    fields = _headers(headers)
    _verify(agent, fields, raw, now)
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    request = Execute.model_validate(obj)
    key = request.idempotency_key
    if key != fields.get("idempotency-key") or (
        key is None and (request.method != "GET" or "idempotency_key" in obj)
    ):
        raise ValueError("invalid_request")
    for name, value in request.headers.items():
        if (
            name not in allowed_headers
            or name
            in {
                "authorization",
                "cookie",
                "proxy-authorization",
                "host",
                "content-length",
                "connection",
                "transfer-encoding",
                "idempotency-key",
                "x-timestamp",
                "x-signature-256",
                "x-agent-id",
            }
            or name.startswith("x-chaos-")
            or not value.isascii()
            or not value.isprintable()
        ):
            raise ValueError("invalid_request")
    result = request.model_dump(exclude_none=True)
    return result, hashlib.sha256(rfc8785.dumps(result)).hexdigest()


def verify_action_read(
    agent: AgentIdentity, headers: Mapping[str, str], action_id: UUID, *, now: int | None = None
) -> None:
    _verify(agent, _headers(headers), f"GET./v1/actions/{action_id}".encode(), now)


async def _resolve(host: str, port: int) -> list[str]:
    results = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [result[4][0] for result in results]


@dataclass(frozen=True)
class Destination:
    origin: str
    address: str
    port: int
    host: str
    path: str


async def authorize_target(
    agent: AgentIdentity,
    target: str,
    *,
    sandbox: bool = False,
    resolve: Callable[[str, int], Awaitable[list[str]]] = _resolve,
) -> Destination:
    """Connect only to address:port, preserving host for TLS and Host; never redirect."""
    if not target.isascii() or re.search(r"[\x00-\x20\x7f\\#]", target):
        raise PermissionError("target_forbidden")
    try:
        url = urlsplit(target)
        host = url.hostname or ""
        port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    except ValueError as exc:
        raise PermissionError("target_forbidden") from exc
    origin = f"{url.scheme}://{url.netloc}"
    if (
        not agent.active
        or origin not in agent.allowed_targets
        or url.scheme not in ("http", "https")
        or not host
        or not port
        or "@" in url.netloc
        or "%" in url.netloc
        or url.netloc.endswith(":")
        or url.path.startswith("//")
    ):
        raise PermissionError("target_forbidden")
    if origin == CHAOS_ORIGIN:
        if target != CHAOS_ORIGIN + "/api/refunds":
            raise PermissionError("target_forbidden")
        return Destination(origin, host, port, host, url.path)
    if sandbox:
        raise PermissionError("target_forbidden")
    answers = await resolve(host, port)
    if not answers:
        raise PermissionError("target_forbidden")
    for address in answers:
        ip = ipaddress.ip_address(address)
        if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
            raise PermissionError("target_forbidden")
    path = (url.path or "/") + ("?" + url.query if url.query else "")
    return Destination(origin, answers[0], port, host, path)
