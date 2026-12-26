"""Internal, single-process refund simulator. No outbound network calls."""

import asyncio
import os
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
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


class RefundHeaders(BaseModel):
    # Parse the operation metadata in one validation pass, including retries and faults.
    model_config = ConfigDict(alias_generator=lambda key: key.replace("_", "-"))
    x_chaos_environment: UUID
    idempotency_key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    x_chaos_scenario: Outcome | None = None
    x_chaos_cached_only: bool = False
    x_chaos_attempt: int = Field(default=1, ge=1)


@dataclass
class Environment:
    plan: Plan
    release: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    operations: int = 0
    cursor: int = 0
    cache: OrderedDict[str, tuple[float, Refund]] = field(default_factory=OrderedDict)
    effects: dict[str, tuple[Refund, int]] | None = None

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

        if self.effects is not None:
            if not key or (key not in self.effects and len(self.effects) >= MAX_KEYS):
                raise HTTPException(503, "Benchmark effect capacity reached")
            previous = self.effects.get(key)
            self.effects[key] = (payload, 1 if previous is None else previous[1] + 1)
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

    if demo_id and os.getenv("CHAOS_BENCHMARK") == "1":
        environments[demo_id].effects = {}

        @app.get("/_control/environments/{environment_id}/effects", dependencies=internal)
        async def effects(environment_id: UUID):
            ledger = lookup(environment_id).effects
            if ledger is None:
                raise HTTPException(404, "Effects unavailable")

            async def rows():
                # Export actual side effects after drain, independently of the replay cache.
                chunk = bytearray()
                for key, (refund, count) in ledger.items():
                    chunk.extend(f"{key}\t{refund.amount}\t{refund.currency}\t{count}\n".encode())
                    if len(chunk) >= 65536:
                        yield bytes(chunk)
                        chunk.clear()
                if chunk:
                    yield bytes(chunk)

            return StreamingResponse(rows(), media_type="text/tab-separated-values")

    @app.delete("/_control/environments/{environment_id}", status_code=204, dependencies=internal)
    async def remove(environment_id: UUID) -> Response:
        if env := environments.pop(environment_id, None):
            env.release.set()
        return Response(status_code=204)

    metadata = RefundHeaders.model_json_schema()
    parameters = [
        {"in": "header", "name": name, "required": name in metadata["required"], "schema": schema}
        for name, schema in metadata["properties"].items()
    ]

    parameters.append(
        {"in": "header", "name": "x-chaos-token", "required": True, "schema": {"type": "string"}}
    )
    body = {
        "required": True,
        "content": {"application/json": {"schema": Refund.model_json_schema()}},
    }

    @app.post("/api/refunds", openapi_extra={"parameters": parameters, "requestBody": body})
    async def refund(request: Request) -> Response:
        # Authenticate all refund attempts, then parse bytes directly into the
        # strict model. Success, fault injection and cached replies share this path.
        await authorize(request.headers.get("x-chaos-token"))
        media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if (
            media
            and media != "application/json"
            and not (media.startswith("application/") and media.endswith("+json"))
        ):
            raise HTTPException(422, "Expected JSON")
        try:
            headers = RefundHeaders.model_validate(dict(request.headers.items()))
            payload = Refund.model_validate_json(await request.body())
        except ValidationError as exc:
            raise HTTPException(422, "Invalid refund request") from exc
        x_chaos_environment = headers.x_chaos_environment
        x_chaos_scenario = headers.x_chaos_scenario
        if x_chaos_scenario and x_chaos_environment not in environments:
            if len(environments) >= MAX_ENVIRONMENTS:
                raise HTTPException(503, "confirmed_unavailable")
            environments[x_chaos_environment] = Environment(
                Plan(supports_idempotency=True, timeout_ms=250, retry_after_seconds=1)
            )
        env = lookup(x_chaos_environment)
        if env.plan.first_attempt_only and headers.x_chaos_attempt > 1:
            x_chaos_scenario = "success"
        result = env.record(
            payload,
            headers.idempotency_key,
            fault=x_chaos_scenario,
            cached_only=headers.x_chaos_cached_only,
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
