"""Internal, single-process refund simulator. No outbound network calls."""

import asyncio
import os
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import Receive, Scope, Send

Outcome = Literal["success", "rate_limit", "unavailable", "invalid", "timeout", "lost_response"]
MAX_ENVIRONMENTS = 256
MAX_KEYS = int(os.getenv("CHAOS_MAX_KEYS", "10000"))
if not 1 <= MAX_KEYS <= 1_000_000:
    raise ValueError("CHAOS_MAX_KEYS must be between 1 and 1000000")


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    outcomes: list[Outcome] = Field(default=["success"], min_length=1, max_length=100)
    repeat: bool = False
    hold_response: bool = False
    first_attempt_only: bool = False
    retry_after_seconds: int = Field(default=2, ge=1, le=300)
    timeout_ms: int = Field(default=2000, ge=1, le=30_000)
    supports_idempotency: bool = False
    retention_seconds: int = Field(default=86400, ge=1, le=86400)


class Refund(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    amount: int = Field(gt=0, le=9_007_199_254_740_991)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


@dataclass
class Environment:
    plan: Plan
    release: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    operations: int = 0
    cursor: int = 0
    cache: OrderedDict[str, tuple[float, Refund]] = field(default_factory=OrderedDict)

    def next_outcome(self) -> Outcome:
        outcomes = self.plan.outcomes
        if not self.plan.repeat and self.cursor >= len(outcomes):
            return "success"
        outcome = outcomes[self.cursor % len(outcomes)]
        self.cursor += 1
        return outcome

    def snapshot(self):
        return {"calls": self.calls, "operations": self.operations, "plan": self.plan}

    def record(
        self,
        payload: Refund,
        key: str | None,
        *,
        fault: Outcome | None = None,
        cached_only: bool = False,
    ) -> Response | None:
        # No await between lookup, choosing the fault and committing the fake refund.
        now = monotonic()
        if self.plan.supports_idempotency and not key:
            raise HTTPException(422, "Idempotency-Key required in this environment")
        self.calls += 1
        if self.plan.supports_idempotency:
            while self.cache and next(iter(self.cache.values()))[0] <= now:
                self.cache.popitem(last=False)
            if key in self.cache:
                _, saved = self.cache[key]
                if saved != payload:
                    raise HTTPException(409, "payload_mismatch")
                return JSONResponse(
                    {"refunded": saved.amount}, headers={"X-Chaos-Deduplicated": "true"}
                )
            if len(self.cache) >= MAX_KEYS:
                raise HTTPException(503, "Simulator key capacity reached")

        if cached_only:
            raise HTTPException(412, "missing_previous_result")
        outcome = fault or self.next_outcome()
        if outcome == "rate_limit":
            raise HTTPException(
                429, "rate_limit", headers={"Retry-After": str(self.plan.retry_after_seconds)}
            )
        if outcome == "unavailable":
            raise HTTPException(503, "confirmed_unavailable")
        if outcome == "invalid":
            raise HTTPException(422, "invalid_refund")
        if outcome == "timeout":
            return None

        self.operations += 1
        if self.plan.supports_idempotency and key:
            self.cache[key] = (now + self.plan.retention_seconds, payload)
        if outcome == "lost_response":
            return InterruptedResponse()
        return JSONResponse({"refunded": payload.amount})


class InterruptedResponse(Response):
    """Deliberately end the HTTP stream mid-body after committing a simulated refund."""

    def __init__(self) -> None:
        super().__init__(content=b"{}", media_type="application/json")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Uvicorn closes the incomplete connection. A client reading the full body
        # gets a transport error, not a 5xx that could imply a confirmed failure.
        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
        await send({"type": "http.response.body", "body": b"{", "more_body": True})


def create_app(token: str, demo_id: UUID | None = None) -> FastAPI:
    if not token or not token.isascii():
        raise ValueError("Set a nonempty ASCII CHAOS_TOKEN")

    app = FastAPI(title="ActionGate · Chaos Upstream", version="0.1.0", redoc_url=None)
    environments: dict[UUID, Environment] = {}
    if demo_id:
        environments[demo_id] = Environment(Plan(supports_idempotency=True))

    async def authorize(x_chaos_token: Annotated[str | None, Header()] = None) -> None:
        if not x_chaos_token or not secrets.compare_digest(x_chaos_token.encode(), token.encode()):
            raise HTTPException(401, "Unauthorized")

    internal = [Depends(authorize)]

    def lookup(environment_id: UUID) -> Environment:
        if environment_id not in environments:
            raise HTTPException(404, "Unknown environment")
        return environments[environment_id]

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.put("/_control/environments/{environment_id}", dependencies=internal)
    async def configure(environment_id: UUID, plan: Plan):
        """Create or reconfigure a fault sequence, preserving counters and live keys."""
        if environment_id not in environments:
            if len(environments) >= MAX_ENVIRONMENTS:
                raise HTTPException(503, "Simulator environment capacity reached")
            environments[environment_id] = Environment(plan)
        env = lookup(environment_id)
        if (
            env.plan.supports_idempotency != plan.supports_idempotency
            or env.plan.retention_seconds != plan.retention_seconds
        ):
            raise HTTPException(409, "Create a new environment to change key support or retention")
        if env.plan != plan:
            env.plan = plan
            env.cursor = 0
        if plan.hold_response:
            env.release.clear()
        else:
            env.release.set()
        return env.snapshot()

    @app.get("/_control/environments/{environment_id}", dependencies=internal)
    async def stats(environment_id: UUID):
        return lookup(environment_id).snapshot()

    @app.delete("/_control/environments/{environment_id}", status_code=204, dependencies=internal)
    async def remove(environment_id: UUID) -> Response:
        if env := environments.pop(environment_id, None):
            env.release.set()
        return Response(status_code=204)

    @app.post("/api/refunds", dependencies=internal)
    async def refund(
        payload: Refund,
        x_chaos_environment: Annotated[UUID, Header()],
        idempotency_key: Annotated[str | None, Header(pattern=r"^[A-Za-z0-9._:-]{1,128}$")] = None,
        x_chaos_scenario: Annotated[Outcome | None, Header()] = None,
        x_chaos_cached_only: Annotated[bool, Header()] = False,
        x_chaos_attempt: Annotated[int, Header(ge=1)] = 1,
    ) -> Response:
        if x_chaos_scenario and x_chaos_environment not in environments:
            if len(environments) >= MAX_ENVIRONMENTS:
                raise HTTPException(503, "confirmed_unavailable")
            environments[x_chaos_environment] = Environment(
                Plan(supports_idempotency=True, timeout_ms=250, retry_after_seconds=1)
            )
        env = lookup(x_chaos_environment)
        if env.plan.first_attempt_only and x_chaos_attempt > 1:
            x_chaos_scenario = "success"
        result = env.record(
            payload, idempotency_key, fault=x_chaos_scenario, cached_only=x_chaos_cached_only
        )
        if result is None:
            await asyncio.sleep(env.plan.timeout_ms / 1000)
            raise HTTPException(504, "timeout_before_commit")
        if env.plan.hold_response and isinstance(result, JSONResponse):
            try:
                await asyncio.wait_for(env.release.wait(), timeout=20)
            except TimeoutError as exc:
                raise HTTPException(504, "response_not_released") from exc
        return result

    return app


def from_env() -> FastAPI:
    demo = os.getenv("CHAOS_DEMO_ID")
    return create_app(os.environ["CHAOS_TOKEN"], UUID(demo) if demo else None)
