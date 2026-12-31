"""PostgreSQL storage model. Every reference to a scoped row includes its environment."""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import CheckConstraint as Check
from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    MetaData,
    text,
)
from sqlalchemy import UniqueConstraint as Unique
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

Id = Annotated[UUID, mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))]
Instant = Annotated[datetime, mapped_column(DateTime(timezone=True))]
Created = Annotated[datetime, mapped_column(DateTime(timezone=True), server_default=text("now()"))]
Document = Annotated[dict[str, Any], mapped_column(JSONB)]


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )


class Environment(Base):
    __tablename__ = "environments"
    __table_args__ = (
        Check("kind IN ('self_hosted','sandbox')", name="kind"),
        Check("status IN ('active','expired','revoked')", name="status"),
        Check("(kind = 'sandbox') = (expires_at IS NOT NULL)", name="expiry"),
        Check("max_rpm > 0", name="quota"),
        Index("ix_environment_expiry", "expires_at", postgresql_where=text("status='active'")),
    )
    id: Mapped[Id]
    kind: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="active")
    created_at: Mapped[Created]
    expires_at: Mapped[Instant | None]
    max_rpm: Mapped[int]


class Scoped:
    environment_id: Mapped[UUID] = mapped_column(ForeignKey("environments.id", ondelete="CASCADE"))


class Session(Scoped, Base):
    __tablename__ = "sessions"
    __table_args__ = (
        Check("role IN ('operator','visitor')", name="role"),
        Index(None, "environment_id", "expires_at"),
    )
    id: Mapped[Id]
    identity_ref: Mapped[str]
    credential_ref: Mapped[str] = mapped_column(unique=True)
    role: Mapped[str]
    created_at: Mapped[Created]
    expires_at: Mapped[Instant]
    revoked_at: Mapped[Instant | None]


class Agent(Scoped, Base):
    __tablename__ = "agents"
    __table_args__ = (
        Unique("environment_id", "id"),
        Check("max_rpm > 0", name="quota"),
        Check("jsonb_typeof(allowed_targets)='array'", name="targets"),
    )
    id: Mapped[Id]
    name: Mapped[str]
    key_ref: Mapped[str]
    allowed_targets: Mapped[list[str]] = mapped_column(JSONB)
    max_rpm: Mapped[int]
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))
    created_at: Mapped[Created]


class Policy(Scoped, Base):
    """Edits append a revision under the same id. Previous decisions keep their FK."""

    __tablename__ = "policies"
    __table_args__ = (
        Unique("environment_id", "id", "version"),
        Check("version > 0", name="version"),
        Check("jsonb_typeof(rule)='object'", name="rule"),
    )
    id: Mapped[Id]
    version: Mapped[int] = mapped_column(primary_key=True)
    rule: Mapped[Document]
    created_at: Mapped[Created]


def action_fk(column: str = "action_id") -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["environment_id", column], ["action_requests.environment_id", "action_requests.id"]
    )


class ActionRequest(Scoped, Base):
    __tablename__ = "action_requests"
    __table_args__ = (
        Unique("environment_id", "id"),
        Unique("environment_id", "agent_id", "idempotency_key", name="uq_action_key"),
        ForeignKeyConstraint(
            ["environment_id", "agent_id"], ["agents.environment_id", "agents.id"]
        ),
        ForeignKeyConstraint(
            ["environment_id", "matched_policy_id", "policy_version"],
            ["policies.environment_id", "policies.id", "policies.version"],
        ),
        action_fk("replay_of"),
        Check("replay_of IS NULL OR replay_of <> id", name="replay"),
        Check("(matched_policy_id IS NULL) = (policy_version IS NULL)", name="policy_ref"),
        Check("policy_decision IN ('ALLOW','DENY','REQUIRE_APPROVAL')", name="decision"),
        Check("policy_decision <> 'DENY' OR status = 'rejected'", name="denied"),
        Check(
            "status <> 'awaiting_approval' OR policy_decision = 'REQUIRE_APPROVAL'", name="approval"
        ),
        Check(
            "policy_decision <> 'REQUIRE_APPROVAL' OR matched_policy_id IS NOT NULL",
            name="approval_rule",
        ),
        Check(
            "status IN ('queued','awaiting_approval','executing','succeeded','failed_fast',"
            "'dlq','rejected','expired','outcome_unknown')",
            name="status",
        ),
        Check(
            "(status IN ('succeeded','failed_fast','dlq','rejected','expired'))"
            " = (completed_at IS NOT NULL)",
            name="completion",
        ),
        Check("version > 0", name="version"),
        Check("payload_sha256 ~ '^[0-9a-f]{64}$'", name="fingerprint"),
        Check(
            "idempotency_key IS NOT DISTINCT FROM (request->>'idempotency_key')", name="signed_key"
        ),
        Check(
            "request ? 'method' AND (request->>'method' = 'GET' OR idempotency_key IS NOT NULL)",
            name="write_key",
        ),
        Check("idempotency_key ~ '^[A-Za-z0-9._:-]{1,128}$'", name="key_format"),
        Check("response_status_code BETWEEN 100 AND 599", name="response_code"),
        Check("gateway_overhead_ms >= 0", name="overhead"),
        Index(None, "environment_id", "created_at", "id"),
        Index(None, "environment_id", "agent_id", "created_at"),
        Index(None, "environment_id", "replay_of"),
    )
    id: Mapped[Id]
    agent_id: Mapped[UUID]
    idempotency_key: Mapped[str | None]
    payload_sha256: Mapped[str]
    request: Mapped[Document]
    policy_decision: Mapped[str]
    matched_policy_id: Mapped[UUID | None]
    policy_version: Mapped[int | None]
    status: Mapped[str]
    version: Mapped[int] = mapped_column(server_default=text("1"))
    replay_of: Mapped[UUID | None]
    upstream_key: Mapped[UUID] = mapped_column(
        unique=True, server_default=text("gen_random_uuid()")
    )
    capability_version: Mapped[int | None]
    first_sent_at: Mapped[Instant | None]
    retry_until: Mapped[Instant | None]
    scenario: Mapped[str | None]
    response_status_code: Mapped[int | None]
    response_body: Mapped[Any | None] = mapped_column(JSONB)
    gateway_overhead_ms: Mapped[float | None]
    created_at: Mapped[Created]
    completed_at: Mapped[Instant | None]


class ActionChild(Scoped):
    id: Mapped[Id]
    action_id: Mapped[UUID]


class ExecutionAttempt(ActionChild, Base):
    __tablename__ = "execution_attempts"
    __table_args__ = (
        action_fk(),
        Unique("environment_id", "action_id", "attempt_number"),
        Check("attempt_number > 0 AND latency_ms >= 0", name="metrics"),
        Check("upstream_status_code BETWEEN 100 AND 599", name="http_status"),
        Check(
            "outcome IN ('success','permanent_failure','retryable_failure','uncertain')",
            name="outcome",
        ),
        Check(
            "next_retry_at IS NULL OR outcome IN ('retryable_failure','uncertain')", name="retry"
        ),
    )
    attempt_number: Mapped[int]
    started_at: Mapped[Instant]
    latency_ms: Mapped[float]
    upstream_status_code: Mapped[int | None]
    outcome: Mapped[str]
    next_retry_at: Mapped[Instant | None]


class ApprovalTask(ActionChild, Base):
    __tablename__ = "approval_tasks"
    __table_args__ = (
        action_fk(),
        Unique("environment_id", "action_id"),
        Check("status IN ('pending','approved','rejected','expired')", name="status"),
        Check(
            "status NOT IN ('approved','rejected') OR "
            "(decided_at IS NOT NULL AND decided_at < expires_at AND reviewer_name IS NOT NULL)",
            name="review",
        ),
        Index("ix_pending_expiry", "expires_at", postgresql_where=text("status='pending'")),
    )
    status: Mapped[str] = mapped_column(server_default="pending")
    expires_at: Mapped[Instant]
    reviewer_name: Mapped[str | None]
    review_note: Mapped[str | None]
    decided_at: Mapped[Instant | None]


class DeadLetterItem(ActionChild, Base):
    __tablename__ = "dead_letter_items"
    __table_args__ = (
        action_fk(),
        Unique("environment_id", "action_id"),
        Check("replay_count >= 0", name="replay_count"),
    )
    failure_reason: Mapped[str]
    last_payload: Mapped[Document]
    replay_count: Mapped[int] = mapped_column(server_default=text("0"))
    created_at: Mapped[Created]
    resolved_at: Mapped[Instant | None]


class Dispatch(ActionChild, Base):
    __tablename__ = "dispatch"
    __table_args__ = (
        action_fk(),
        Unique("environment_id", "action_id", "queued_version"),
        Check("queued_version > 0 AND attempt_number > 0", name="sequence"),
        Check("status IN ('ready','claimed','done','cancelled')", name="status"),
        Check("status <> 'claimed' OR lease_until IS NOT NULL", name="lease"),
        Index(
            "ix_dispatch_pending",
            "not_before",
            "id",
            postgresql_where=text("status IN ('ready','claimed')"),
        ),
    )
    queued_version: Mapped[int]
    attempt_number: Mapped[int]
    not_before: Mapped[Instant]
    status: Mapped[str] = mapped_column(server_default="ready")
    lease_until: Mapped[Instant | None]
    started_at: Mapped[Instant | None]


class AuditEvent(Scoped, Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        action_fk(),
        Unique("environment_id", "action_id", "version"),
        Check("version > 0", name="version"),
        Check(
            "event_type <> 'action.changed' OR (action_id IS NOT NULL AND version IS NOT NULL)",
            name="action_event",
        ),
        Index(None, "environment_id", "occurred_at"),
    )
    id: Mapped[Id]
    action_id: Mapped[UUID | None]
    version: Mapped[int | None]
    occurred_at: Mapped[Created]
    actor: Mapped[str]
    event_type: Mapped[str]
    resource_ref: Mapped[str | None]
    summary: Mapped[Document]


class EventOutbox(Base):
    __tablename__ = "event_outbox"
    __table_args__ = (Index("ix_outbox_order", "occurred_at", "event_id"),)
    occurred_at: Mapped[Instant]
    event_id: Mapped[UUID] = mapped_column(
        ForeignKey("audit_events.id", ondelete="CASCADE"), primary_key=True
    )


class StreamAction(Base):
    """One immutable key reservation. Non-compact decisions use the ordinary workflow."""

    __tablename__ = "stream_actions"
    __table_args__ = (
        Unique("agent_id", "key"),
        ForeignKeyConstraint(
            ["environment_id", "agent_id"], ["agents.environment_id", "agents.id"]
        ),
        ForeignKeyConstraint(
            ["environment_id", "policy", "revision"],
            ["policies.environment_id", "policies.id", "policies.version"],
        ),
        Index(None, "environment_id", "created_at", "id", postgresql_where=text("compact")),
        Check("NOT compact OR (amount > 0 AND currency ~ '^[A-Z]{3}$')", name="refund"),
    )
    id: Mapped[Id]
    environment_id: Mapped[UUID]
    agent_id: Mapped[UUID]
    key: Mapped[str]
    digest: Mapped[str]
    compact: Mapped[bool]
    amount: Mapped[int] = mapped_column(sa.BigInteger)
    currency: Mapped[str]
    policy: Mapped[UUID | None]
    revision: Mapped[int | None]
    upstream_key: Mapped[UUID] = mapped_column(server_default=text("gen_random_uuid()"))
    created_at: Mapped[Created]


class StreamResult(Base):
    __tablename__ = "stream_results"
    __table_args__ = (
        Check("status IN ('succeeded','failed_fast','outcome_unknown')", name="state"),
    )
    id: Mapped[UUID] = mapped_column(ForeignKey("stream_actions.id"), primary_key=True)
    status: Mapped[str]
    code: Mapped[int]
    elapsed_us: Mapped[int]
    confirmed: Mapped[int | None] = mapped_column(sa.BigInteger)
    finished: Mapped[Created]


class StreamLease(Base):
    __tablename__ = "stream_leases"
    token: Mapped[UUID] = mapped_column(primary_key=True)
    ids: Mapped[list[UUID]] = mapped_column(sa.ARRAY(sa.Uuid))
    created_at: Mapped[Created]


class StreamOutbox(Base):
    __tablename__ = "stream_outbox"
    sequence: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    ids: Mapped[list[UUID]] = mapped_column(sa.ARRAY(sa.Uuid))
    states: Mapped[list[str] | None] = mapped_column(sa.ARRAY(sa.Text))
    created_at: Mapped[Created]
