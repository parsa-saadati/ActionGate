"""Atomic admission for validated Execute requests. Only PostgreSQL is contacted."""

from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

import rfc8785
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActionRequest, Agent, ApprovalTask, Dispatch, Environment, ExecutionAttempt

Effect = Literal["ALLOW", "DENY", "REQUIRE_APPROVAL"]
INITIAL = {"ALLOW": "queued", "DENY": "rejected", "REQUIRE_APPROVAL": "awaiting_approval"}


@dataclass(frozen=True)
class Decision:
    effect: Effect
    policy_id: UUID | None = None
    policy_version: int | None = None
    approval_ttl_minutes: int | None = None

    def __post_init__(self):
        if self.effect not in INITIAL:
            raise ValueError("Invalid policy effect")
        if (self.policy_id is None) != (self.policy_version is None):
            raise ValueError("A policy reference requires both id and version")
        if self.effect == "REQUIRE_APPROVAL" and (
            self.policy_id is None or not self.approval_ttl_minutes or self.approval_ttl_minutes < 1
        ):
            raise ValueError("Approval requires a versioned policy and positive TTL")


@dataclass(frozen=True)
class Admission:
    """Internal result. Only the API layer may project sanitized public fields."""

    action: ActionRequest
    status_code: int
    created: bool
    code: str | None = None
    attempts: tuple[ExecutionAttempt, ...] = ()

    @property
    def headers(self) -> dict[str, str]:
        return {"X-ActionGate-Deduplicated": "true"} if self.status_code == 200 else {}


def fingerprint(request: dict[str, Any]) -> str:
    """RFC 8785 over the complete Execute object, with the specified headers default."""
    return sha256(rfc8785.dumps({"headers": {}, **request})).hexdigest()


async def existing(session: AsyncSession, action: ActionRequest, digest: str) -> Admission:
    if action.payload_sha256 != digest:
        return Admission(action, 409, False, "payload_mismatch")
    if action.status in {"queued", "awaiting_approval", "executing"}:
        return Admission(action, 409, False, "in_flight")
    if action.status == "outcome_unknown":
        return Admission(action, 409, False, "outcome_unknown")
    if action.policy_decision == "DENY":
        return Admission(action, 403, False, "policy_denied")

    attempts = await session.scalars(
        select(ExecutionAttempt)
        .where(
            ExecutionAttempt.environment_id == action.environment_id,
            ExecutionAttempt.action_id == action.id,
        )
        .order_by(ExecutionAttempt.attempt_number)
    )
    return Admission(action, 200, False, attempts=tuple(attempts))


async def admit(
    session: AsyncSession,
    *,
    environment_id: UUID,
    agent_id: UUID,
    request: dict[str, Any],
    header_key: str | None,
    decision: Decision,
    replay_of: UUID | None = None,
) -> Admission:
    """Use inside a READ COMMITTED transaction. Return to the client only after commit.

    Identity, target access, signature and policy evaluation belong to the caller.
    Only the winning insert persists its policy decision and creates a task.
    """
    if not session.in_transaction():
        raise RuntimeError("admit requires an explicit transaction")
    key = request.get("idempotency_key")
    if key != header_key or (not key and request["method"] != "GET"):
        raise ValueError("Missing or mismatched Idempotency-Key")
    digest = fingerprint(request)

    # Shared locks allow simultaneous submissions but serialize revocation with admission.
    valid_agent = await session.scalar(
        select(Agent.id)
        .join(Environment, Agent.environment_id == Environment.id)
        .where(
            Agent.id == agent_id,
            Agent.environment_id == environment_id,
            Agent.is_active,
            Environment.status == "active",
            or_(Environment.expires_at.is_(None), Environment.expires_at > func.clock_timestamp()),
        )
        .with_for_update(read=True)
    )
    if valid_agent is None:
        raise PermissionError("Inactive or inaccessible agent or environment")

    statement = (
        insert(ActionRequest)
        .values(
            environment_id=environment_id,
            agent_id=agent_id,
            idempotency_key=key,
            payload_sha256=digest,
            request=request,
            policy_decision=decision.effect,
            replay_of=replay_of,
            matched_policy_id=decision.policy_id,
            policy_version=decision.policy_version,
            status=INITIAL[decision.effect],
            completed_at=func.now() if decision.effect == "DENY" else None,
        )
        .on_conflict_do_nothing(constraint="uq_action_key")
        .returning(ActionRequest)
    )
    action = await session.scalar(statement)
    if action is None:
        # A new statement sees the committed winner, including when the insert had to wait.
        winner = (
            await session.scalars(
                select(ActionRequest)
                .where(
                    ActionRequest.environment_id == environment_id,
                    ActionRequest.agent_id == agent_id,
                    ActionRequest.idempotency_key == key,
                )
                .execution_options(populate_existing=True)
            )
        ).one()
        return await existing(session, winner, digest)

    result = schedule(session, action, decision)
    await session.flush()
    return result


def schedule(session, action, decision):
    """Only call for rows returned by INSERT, never a conflicting key."""
    environment_id = action.environment_id
    if decision.effect == "DENY":
        return Admission(action, 403, True, "policy_denied")

    if decision.effect == "REQUIRE_APPROVAL":
        session.add(
            ApprovalTask(
                environment_id=environment_id,
                action_id=action.id,
                expires_at=action.created_at + timedelta(minutes=decision.approval_ttl_minutes),
            )
        )
    else:
        session.add(
            Dispatch(
                environment_id=environment_id,
                action_id=action.id,
                queued_version=action.version,
                attempt_number=1,
                not_before=action.created_at,
            )
        )
    return Admission(action, 202, True)
