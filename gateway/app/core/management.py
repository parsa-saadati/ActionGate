"""Browser authorization. Scope and reviewer identity always come from the session."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, text

from app.core.access import RateLimited
from app.core.limits import consume
from app.core.sandbox import check_origin, credential
from app.models import Environment, Session


@dataclass(frozen=True)
class Principal:
    uid: UUID
    name: str
    role: str
    expires: datetime
    rpm: int


async def resolve(db, request, *, lock=False):
    token = request.cookies.get("ag_session", "")
    query = (
        select(Environment, Session, func.clock_timestamp())
        .join(Session, Environment.id == Session.environment_id)
        .where(Session.credential_ref == credential(token))
    )
    if lock:
        query = query.with_for_update(read=True)
    row = (await db.execute(query)).one_or_none()
    if not row:
        raise PermissionError("unauthorized")
    env, session, now = row
    expires = min(session.expires_at, env.expires_at or session.expires_at)
    if env.status != "active" or session.revoked_at or expires <= now:
        raise PermissionError("session_expired")
    if session.role == "visitor":
        if env.kind != "sandbox" or not request.app.state.sandbox.enabled:
            raise PermissionError("forbidden")
    elif env.kind != "self_hosted" or session.role != "operator":
        raise PermissionError("forbidden")
    return Principal(env.id, session.identity_ref, session.role, expires, env.max_rpm)


async def authenticate(db, request, *, visitor=False, lock=False):
    if request.method != "GET":
        check_origin(request.headers.get("origin", ""), request.app.state.origin)
    principal = await resolve(db, request, lock=lock)
    if visitor and principal.role != "visitor":
        raise PermissionError("forbidden")
    retry = await consume(request.app.state.redis, principal.uid, principal.rpm)
    if retry:
        raise RateLimited(retry)
    if request.method != "GET":
        await db.scalar(select(func.set_config("actiongate.actor", principal.name, True)))
    return principal


@asynccontextmanager
async def read_snapshot(request):
    """Read the principal, actions, attempts and history at a single committed snapshot."""
    if request.method != "GET":
        raise PermissionError("forbidden")
    async with request.app.state.sessions.begin() as db:
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        yield db, await authenticate(db, request)


@asynccontextmanager
async def managed(request, *, visitor=False, exclusive=False):
    async with request.app.state.sessions.begin() as db:
        if exclusive:
            # Acquire the exclusive lock directly to avoid shared-lock upgrades.
            first = await resolve(db, request)
            await db.scalar(
                select(Environment.id).where(Environment.id == first.uid).with_for_update()
            )
        principal = await authenticate(db, request, visitor=visitor, lock=True)
        yield db, principal
