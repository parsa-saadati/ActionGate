"""Asynchronous admission for sandbox refunds and operator-configured event delivery."""

import os
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import stream
from app.core.access import RateLimited, Scope
from app.core.management import authenticate
from app.core.sandbox import Sandbox
from app.core.security import CHAOS_ORIGIN, AgentIdentity, Execute, verify_action_read
from app.core.webhook import configured, credential
from app.db import make_engine
from app.engine.batch import Admissions, Overloaded
from app.management import router
from app.models import Agent, Environment, ExecutionAttempt
from app.seed import AGENTS, ENVIRONMENT, STREAM_AGENT
from app.views import error, snapshot


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = make_engine()
    app.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
    app.state.origin = os.getenv("AG_ORIGIN", "http://127.0.0.1:18080")
    app.state.sandbox = Sandbox(
        enabled=os.getenv("SANDBOX_ENABLED", "false").lower() == "true",
        lifetime=timedelta(seconds=int(os.getenv("SANDBOX_SECONDS", "7200"))),
        max_rpm=int(os.getenv("SANDBOX_RPM", "100")),
    )
    app.state.keys = {}
    app.state.admissions = Admissions(identify, int(os.getenv("AG_BATCH_SIZE", "64")))
    if endpoint := configured():
        secret = credential("AG_WEBHOOK_KEY")
        if secret in {os.environ[f"ACTIONGATE_DEMO_KEY_{i}"] for i in (1, 2)}:
            raise ValueError("Webhook agent requires an independent key")
        app.state.keys[endpoint.agent_id] = ("AG_WEBHOOK_KEY", secret.encode())
    for i, agent in enumerate(AGENTS, 1):
        name = f"ACTIONGATE_DEMO_KEY_{i}"
        app.state.keys[agent] = (name, os.environ[name].encode())
    if os.environ.get("AG_STREAM_ENABLED") == "1":
        key = credential("AG_STREAM_SECRET")
        token = credential("AG_STREAM_TOKEN")
        if (
            key == token
            or STREAM_AGENT in app.state.keys
            or any(v[1] in (key.encode(), token.encode()) for v in app.state.keys.values())
        ):
            raise ValueError("Stream credentials must be independent")
        app.state.keys[STREAM_AGENT] = ("AG_STREAM_SECRET", key.encode())
    try:
        async with Redis(
            host=os.getenv("REDIS_HOST", "127.0.0.1"),
            port=int(os.getenv("REDIS_PORT", "56379")),
            socket_connect_timeout=2,
            socket_timeout=2,
        ) as redis:
            app.state.redis = redis
            yield
    finally:
        await engine.dispose()


class AdmissionPressure:
    """Return a retryable overload before parsing a request that cannot be queued."""

    def __init__(self, app):
        self.app = app
        self.busy = error(503, "unavailable", headers={"Retry-After": "1"})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/v1/execute" and scope["method"] == "POST":
            admissions = getattr(scope["app"].state, "admissions", None)
            if admissions and admissions.saturated:
                for name, value in scope["headers"]:
                    if name == b"x-agent-id" and value in admissions.saturated:
                        return await self.busy(scope, receive, send)
        return await self.app(scope, receive, send)


app = FastAPI(title="ActionGate", version="2.0.0-beta.1", lifespan=lifespan)
app.add_middleware(AdmissionPressure)
app.include_router(router)
app.include_router(stream.router)


@app.exception_handler(LookupError)
async def not_found(request, exc):
    return error(404, "not_found")


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return error(422, "invalid_request")


@app.exception_handler(PermissionError)
async def forbidden(request, exc):
    if str(exc) in {"target_forbidden", "forbidden"}:
        return error(403, str(exc))
    if str(exc) == "session_expired":
        return error(401, "session_expired")
    return error(401, "unauthorized")


@app.exception_handler(RateLimited)
async def limited(request, exc):
    return error(429, "rate_limited", headers={"Retry-After": str(exc.retry_after)})


@app.exception_handler(RedisError)
@app.exception_handler(SQLAlchemyError)
@app.exception_handler(OSError)
@app.exception_handler(TimeoutError)
async def unavailable(request, exc):
    return error(503, "unavailable")


async def identify(db: AsyncSession, request: Request, *, lock=False) -> tuple[AgentIdentity, int]:
    try:
        uid = UUID(request.headers.get("x-agent-id", ""))
        name, secret = request.app.state.keys[uid]
    except (ValueError, KeyError) as exc:
        raise PermissionError("unauthorized") from exc
    statement = (
        select(Agent, Environment.max_rpm)
        .join(Environment, Agent.environment_id == Environment.id)
        .where(
            Agent.id == uid,
            Agent.environment_id == ENVIRONMENT,
            Agent.key_ref == f"env:{name}",
            Agent.is_active,
            Environment.status == "active",
            or_(
                Environment.expires_at.is_(None),
                Environment.expires_at > func.clock_timestamp(),
            ),
        )
    )
    if lock:
        statement = statement.with_for_update(read=True)
    row = (await db.execute(statement)).one_or_none()
    if not row:
        raise PermissionError("unauthorized")
    agent, rpm = row
    return AgentIdentity(
        agent.environment_id, uid, secret, tuple(agent.allowed_targets), agent.max_rpm
    ), rpm


@app.get("/health")
async def health(request: Request):
    async with request.app.state.sessions() as db:
        await db.execute(select(Agent.id).limit(1))
    await request.app.state.redis.ping()
    return {"status": "ok"}


def signed_headers(*extra: str):
    return [
        {"name": name, "in": "header", "required": True, "schema": {"type": "string"}}
        for name in ("X-Agent-Id", "X-Timestamp", "X-Signature-256", *extra)
    ]


@app.post(
    "/v1/execute",
    status_code=202,
    openapi_extra={
        "parameters": signed_headers("Idempotency-Key"),
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": Execute.model_json_schema(),
                    "example": {
                        "target_url": CHAOS_ORIGIN + "/api/refunds",
                        "method": "POST",
                        "body": {"amount": 80, "currency": "USD"},
                        "idempotency_key": "refund-1",
                    },
                }
            },
        },
    },
    responses={
        200: {"description": "Saved result"},
        409: {"description": "In flight, payload mismatch or outcome unknown"},
    },
)
async def execute(request: Request):
    """Sign timestamp.original_json_bytes with HMAC-SHA256. See examples/python_sdk_client.py."""
    start = perf_counter()
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 65536:
            return error(422, "invalid_request")
        raw.extend(chunk)
    state = request.app.state
    try:
        uid = UUID(request.headers.get("x-agent-id", ""))
    except ValueError as exc:
        raise PermissionError("unauthorized") from exc
    if uid == STREAM_AGENT or uid not in state.keys:
        raise PermissionError("unauthorized")
    if not hasattr(state, "admissions"):
        state.admissions = Admissions(identify, int(os.getenv("AG_BATCH_SIZE", "64")))
    try:
        result = await state.admissions.submit(uid, request, bytes(raw), start)
    except Overloaded:
        return error(503, "unavailable", headers={"Retry-After": "1"})
    except (ValueError, RecursionError):
        return error(422, "invalid_request")
    action = result.action
    timing = {"Server-Timing": f"admission;dur={(perf_counter() - start) * 1000:.3f}"}
    if result.code:
        return error(result.status_code, result.code, action.id, headers=timing)
    if result.created:
        return JSONResponse(
            {"action_id": str(action.id), "status": action.status}, status_code=202, headers=timing
        )
    return JSONResponse(snapshot(action, result.attempts), headers=result.headers | timing)


@app.get("/v1/actions/{action_id}", openapi_extra={"parameters": signed_headers()})
async def get_action(action_id: UUID, request: Request):
    """Sign timestamp.GET./v1/actions/{action_id} with the submitting agent's key."""
    async with request.app.state.sessions.begin() as db:
        # Keep the action and its attempts on one snapshot while workers commit.
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        try:
            if "x-agent-id" in request.headers or not request.cookies.get("ag_session"):
                agent, _ = await identify(db, request)
                verify_action_read(agent, request.headers, action_id)
                scope = Scope(agent.environment_id, agent.agent_id)
            else:
                principal = await authenticate(db, request)
                scope = Scope(principal.uid)
            if scope.agent_id in (None, STREAM_AGENT):
                row = await stream.read_one(db, scope.environment_id, action_id)
                if row:
                    return stream.response(row)
            action = await scope.get_action(db, action_id)
        except LookupError:
            return error(404, "not_found")
        except ValueError:
            return error(422, "invalid_request")
        attempts = await db.scalars(
            select(ExecutionAttempt)
            .where(
                ExecutionAttempt.environment_id == scope.environment_id,
                ExecutionAttempt.action_id == action.id,
            )
            .order_by(ExecutionAttempt.attempt_number)
        )
        return snapshot(action, attempts)


if Path("/app/console/index.html").is_file():
    app.mount("/", StaticFiles(directory="/app/console", html=True), name="console")
