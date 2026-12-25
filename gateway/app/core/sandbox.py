"""Demo lifecycle. Call each operation inside a short database transaction."""

import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from redis.asyncio import Redis
from sqlalchemy import delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access import RateLimited, Scope
from app.core.limits import consume
from app.core.security import CHAOS_ORIGIN
from app.engine.retry import stop_uncertain_retry
from app.models import (
    ActionRequest,
    Agent,
    ApprovalTask,
    Dispatch,
    Environment,
    ExecutionAttempt,
    Policy,
    Session,
)
from app.seed import RULES


@dataclass(frozen=True)
class Visitor:
    environment_id: UUID
    expires_at: datetime
    max_rpm: int

    def public(self):
        return {
            "environment_id": str(self.environment_id),
            "expires_at": self.expires_at.isoformat().replace("+00:00", "Z"),
            "max_rpm": self.max_rpm,
        }


@dataclass(frozen=True)
class Issued:
    visitor: Visitor
    token: str = field(repr=False)

    def cookie(self):
        return f"ag_session={self.token}; Path=/; HttpOnly; Secure; SameSite=Lax"


def credential(token: str) -> str:
    if not token:
        raise PermissionError("unauthorized")
    return hashlib.sha256(token.encode()).hexdigest()


def check_origin(origin: str, expected: str):
    if not expected or origin != expected or origin == "null":
        raise PermissionError("forbidden")


class Sandbox:
    def __init__(
        self,
        *,
        enabled: bool = False,
        lifetime: timedelta = timedelta(hours=2),
        max_rpm: int = 100,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        if lifetime <= timedelta() or max_rpm <= 0:
            raise ValueError("Invalid sandbox limits")
        self.enabled = enabled
        self.lifetime = lifetime
        self.max_rpm = max_rpm
        self.clock = clock

    async def issue(
        self,
        db: AsyncSession,
        redis: Redis,
        *,
        source: str,
        origin: str,
        expected_origin: str,
        creations_per_minute: int = 5,
    ) -> Issued:
        """Source is the server's peer identifier, never a request-supplied forwarding header."""
        check_origin(origin, expected_origin)
        if not source or not self.enabled:
            raise PermissionError("forbidden")
        key = uuid5(NAMESPACE_URL, "actiongate:sandbox-creation:" + source)
        retry = await consume(redis, key, creations_per_minute)
        if retry:
            raise RateLimited(retry)
        return await self.create(db)

    async def access(self, db: AsyncSession, redis: Redis, token: str) -> Scope:
        visitor = await self.resolve(db, token)
        retry = await consume(redis, visitor.environment_id, visitor.max_rpm)
        if retry:
            raise RateLimited(retry)
        return Scope(visitor.environment_id)

    async def create(self, db: AsyncSession) -> Issued:
        if not self.enabled:
            raise PermissionError("forbidden")
        now = self.clock()
        visitor = Visitor(uuid4(), now + self.lifetime, self.max_rpm)
        uid = visitor.environment_id
        token = secrets.token_urlsafe(32)
        db.add(
            Environment(
                id=uid,
                kind="sandbox",
                created_at=now,
                expires_at=visitor.expires_at,
                max_rpm=self.max_rpm,
            )
        )
        await db.flush()
        db.add(
            Session(
                environment_id=uid,
                role="visitor",
                identity_ref=f"visitor:{uid}",
                credential_ref=credential(token),
                created_at=now,
                expires_at=visitor.expires_at,
            )
        )
        db.add(
            Agent(
                environment_id=uid,
                name="sandbox",
                key_ref="internal:scenario",
                allowed_targets=[CHAOS_ORIGIN],
                max_rpm=self.max_rpm,
                created_at=now,
            )
        )
        for rule in RULES:
            db.add(Policy(environment_id=uid, rule=rule, version=1, created_at=now))
        await db.flush()
        return Issued(visitor, token)

    async def resolve(self, db: AsyncSession, token: str) -> Visitor:
        if not self.enabled:
            raise PermissionError("forbidden")
        row = (
            await db.execute(
                select(Environment, Session)
                .join(Session, Environment.id == Session.environment_id)
                .where(
                    Session.credential_ref == credential(token),
                    Session.role == "visitor",
                    Environment.kind == "sandbox",
                )
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise PermissionError("unauthorized")
        env, session = row
        expires = min(session.expires_at, env.expires_at)
        if session.revoked_at or env.status != "active" or self.clock() >= expires:
            raise PermissionError("session_expired")
        return Visitor(env.id, expires, env.max_rpm)

    async def revoke(self, db: AsyncSession, token: str):
        visitor = await self.resolve(db, token)
        env = await db.scalar(
            select(Environment)
            .where(Environment.id == visitor.environment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if env and env.status == "active":
            await self._close(db, env, "revoked")

    async def _close(self, db: AsyncSession, env: Environment, status: str):
        now = self.clock()
        env.status = status
        await db.execute(
            update(Session).where(Session.environment_id == env.id).values(revoked_at=now)
        )
        await db.execute(
            update(Agent).where(Agent.environment_id == env.id).values(is_active=False)
        )
        await db.execute(
            update(ApprovalTask)
            .where(ApprovalTask.environment_id == env.id, ApprovalTask.status == "pending")
            .values(status="expired")
        )
        await db.execute(
            update(Dispatch)
            .where(Dispatch.environment_id == env.id, Dispatch.status == "ready")
            .values(status="cancelled")
        )
        # A queued retry after a broken response can already have an effect.
        # Expiring that row would incorrectly make it eligible for deletion.
        unresolved = await db.scalars(
            select(ActionRequest)
            .where(
                ActionRequest.environment_id == env.id,
                ActionRequest.status == "queued",
                exists().where(
                    ExecutionAttempt.environment_id == env.id,
                    ExecutionAttempt.action_id == ActionRequest.id,
                    ExecutionAttempt.outcome == "uncertain",
                ),
            )
            .with_for_update()
        )
        for action in unresolved:
            await stop_uncertain_retry(db, action)
        await db.execute(
            update(ActionRequest)
            .where(
                ActionRequest.environment_id == env.id,
                ActionRequest.status.in_(("queued", "awaiting_approval")),
            )
            .values(status="expired", version=ActionRequest.version + 1, completed_at=now)
        )
        await db.flush()

    async def expire(self, db: AsyncSession, limit: int = 100) -> list[UUID]:
        due = await db.scalars(
            select(Environment)
            .where(
                Environment.kind == "sandbox",
                Environment.status == "active",
                Environment.expires_at <= self.clock(),
            )
            .order_by(Environment.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        ids = []
        for env in due:
            await self._close(db, env, "expired")
            ids.append(env.id)
        return ids

    async def purge(self, db: AsyncSession, uid: UUID) -> bool:
        """Call after external cleanup. Defer while any execution remains unsettled."""
        pending = exists().where(
            ActionRequest.environment_id == uid,
            ActionRequest.status.in_(("executing", "outcome_unknown")),
        )
        eligible = await db.scalar(
            select(Environment.id)
            .where(
                Environment.id == uid,
                Environment.kind == "sandbox",
                or_(Environment.status == "expired", Environment.status == "revoked"),
                ~pending,
            )
            .with_for_update()
        )
        if eligible is None:
            return False
        await db.execute(delete(Environment).where(Environment.id == uid))
        return True
