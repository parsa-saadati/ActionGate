"""One operator-provisioned HTTPS event receiver. Visitor scopes cannot select it."""

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5


@dataclass(frozen=True)
class Endpoint:
    url: str
    host: str
    agent_id: UUID

    @property
    def origin(self):
        return "https://" + self.host


def configured():
    url = os.getenv("AG_WEBHOOK_URL", "")
    if not url:
        return None
    if not re.fullmatch(r"https://[a-z0-9.-]+/[a-zA-Z0-9._~/-]*", url):
        raise ValueError("Use an HTTPS hostname and a fixed path without credentials or queries")
    parts = urlsplit(url)
    if (
        not parts.hostname
        or "." not in parts.hostname
        or any(p in {"..", "."} for p in parts.path.split("/"))
        or "//" in parts.path
        or any(not part or len(part) > 63 for part in parts.hostname.split("."))
    ):
        raise ValueError("Invalid webhook host or path")
    return Endpoint(url, parts.hostname, uuid5(NAMESPACE_URL, "actiongate:webhook:" + url))


def credential(name):
    value = os.getenv(name, "")
    if len(value) < 32 or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError(f"{name} must contain at least 32 non-space ASCII characters")
    return value


def validate_body(body):
    # Reject text that PostgreSQL JSONB cannot represent before sharing a transaction.
    import json

    encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > 65536 or b"\\u0000" in encoded:
        raise ValueError("Unsupported event body")
    return body
