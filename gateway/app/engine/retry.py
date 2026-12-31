"""Retry policy for the one trusted POST /api/refunds operation."""

import asyncio
import logging
import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from math import ceil
from uuid import UUID

import aiohttp
import httpx

from app.core.security import CHAOS_ORIGIN

REFUNDS = "/api/refunds"
TARGET = CHAOS_ORIGIN + REFUNDS
LEASE = timedelta(seconds=30)
CAPABILITY_VERSION = 2


@dataclass(frozen=True)
class Settings:
    attempts: int = 3
    base_ms: int = 500
    cap_ms: int = 10000
    hosted_retention: int = 0

    def __post_init__(self):
        if not (
            1 <= self.attempts <= 20
            and 0 < self.base_ms <= self.cap_ms <= 300000
            and 0 <= self.hosted_retention <= 86400
        ):
            raise ValueError("Invalid retry settings")

    @classmethod
    def load(cls):
        return cls(
            *(
                int(os.getenv(key, default))
                for key, default in (
                    ("AG_MAX_ATTEMPTS", "3"),
                    ("AG_BACKOFF_MS", "500"),
                    ("AG_BACKOFF_CAP_MS", "10000"),
                    ("AG_HOSTED_RETENTION_SECONDS", "0"),
                )
            )
        )

    def retention(self, sandbox):
        # The internal simulator creates sandbox environments with one day of key retention.
        return 86400 if sandbox else self.hosted_retention


@dataclass(frozen=True)
class Job:
    dispatch_id: UUID
    version: int
    upstream_key: UUID
    body: dict
    environment_id: UUID
    attempt: int
    scenario: str | None
    cached_only: bool
    retry_until: datetime | None
    target: str = TARGET
    stream: bool = False


@dataclass(frozen=True)
class Result:
    status: str
    outcome: str
    code: int | None = None
    body: dict | None = None
    retry_after: int = 0


UNKNOWN = Result("outcome_unknown", "uncertain")


async def stop_uncertain_retry(db, action):
    # The state machine routes a due job through executing. Only re-evaluate
    # eligibility here, never add a second attempt without a network call.
    action.status = "executing"
    action.version += 1
    await db.flush()
    action.status = "outcome_unknown"
    action.version += 1


def retry_after(value: str) -> int:
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        return int(value)
    try:
        date = parsedate_to_datetime(value)
        return max(0, ceil((date - datetime.now(UTC)).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return 0


def next_time(settings, now, number, result, deadline, scenario):
    if number >= settings.attempts or result.outcome not in {"uncertain", "retryable_failure"}:
        return None
    ceiling = min(settings.cap_ms, settings.base_ms * 2 ** (number - 1))
    delay = max(random.uniform(0, ceiling) / 1000, result.retry_after)
    # Send the initial five faults together before probing the breaker.
    if scenario == "circuit_trip":
        delay = max(delay, 2)
    due = now + timedelta(seconds=delay)
    if result.outcome == "uncertain" and (not deadline or due >= deadline):
        return None
    return due


def fault(scenario, attempt):
    if scenario == "unavailable":
        return "unavailable"
    if attempt > 1 or scenario in ("success", "high_refund"):
        return "success"
    return "unavailable" if scenario == "circuit_trip" else scenario


async def send(client: httpx.AsyncClient | aiohttp.ClientSession, job: Job) -> Result:
    headers = {
        "X-Chaos-Environment": str(job.environment_id),
        "X-Chaos-Attempt": str(job.attempt),
        "Idempotency-Key": str(job.upstream_key),
    }
    if job.scenario:
        headers["X-Chaos-Scenario"] = fault(job.scenario, job.attempt)
    if job.cached_only:
        # Even after a simulator restart a lost reply must never cause a new refund.
        headers["X-Chaos-Cached-Only"] = "true"
    try:
        async with asyncio.timeout(15):
            if isinstance(client, aiohttp.ClientSession):
                async with client.post(
                    REFUNDS, json=job.body, headers=headers, allow_redirects=False
                ) as reply:
                    try:
                        data = await reply.json(content_type=None)
                    except (ValueError, UnicodeError):
                        data = None
                    return interpret(job, reply.status, data, reply.headers.get("Retry-After", "0"))
            response = await client.post(REFUNDS, json=job.body, headers=headers)
    except (
        aiohttp.ClientConnectorError,
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.PoolTimeout,
    ):
        return UNKNOWN if job.cached_only else Result("dlq", "retryable_failure")
    except (aiohttp.ClientError, httpx.HTTPError, TimeoutError) as exc:
        logging.warning("Refund transport uncertain (%s)", type(exc).__name__)
        return UNKNOWN
    code = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    return interpret(job, code, body, response.headers.get("Retry-After", "0"))


def interpret(job, code, body, delay_header):
    if 200 <= code < 300 and body == {"refunded": job.body["amount"]}:
        return Result("succeeded", "success", code, body)
    if job.cached_only:
        return Result("outcome_unknown", "uncertain", code)
    if code in {400, 401, 403, 404, 409, 422}:
        return Result("failed_fast", "permanent_failure", code, {"detail": "refund_rejected"})
    if code == 429 or (code, body) in (
        (503, {"detail": "confirmed_unavailable"}),
        (504, {"detail": "timeout_before_commit"}),
    ):
        delay = retry_after(delay_header) if code == 429 else 0
        return Result(
            "dlq",
            "retryable_failure",
            code,
            {"detail": "rate_limit"} if code == 429 else body,
            delay,
        )
    return Result("outcome_unknown", "uncertain", code)
