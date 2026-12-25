"""scoped action storage

Revision ID: 0001
Revises:
Create Date: 2026-12-25 03:25:42.571831

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "environments",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("status", sa.String(), server_default="active", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_rpm", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "(kind = 'sandbox') = (expires_at IS NOT NULL)", name=op.f("ck_environments_expiry")
        ),
        sa.CheckConstraint("kind IN ('self_hosted','sandbox')", name=op.f("ck_environments_kind")),
        sa.CheckConstraint(
            "status IN ('active','expired','revoked')", name=op.f("ck_environments_status")
        ),
        sa.CheckConstraint("max_rpm > 0", name=op.f("ck_environments_quota")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_environments")),
    )
    op.create_index(
        "ix_environment_expiry",
        "environments",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status='active'"),
    )
    op.create_table(
        "agents",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("key_ref", sa.String(), nullable=False),
        sa.Column("allowed_targets", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("max_rpm", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("jsonb_typeof(allowed_targets)='array'", name=op.f("ck_agents_targets")),
        sa.CheckConstraint("max_rpm > 0", name=op.f("ck_agents_quota")),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_agents_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agents")),
        sa.UniqueConstraint("environment_id", "id", name=op.f("uq_agents_environment_id_id")),
    )
    op.create_table(
        "policies",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("rule", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("jsonb_typeof(rule)='object'", name=op.f("ck_policies_rule")),
        sa.CheckConstraint("version > 0", name=op.f("ck_policies_version")),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_policies_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", "version", name=op.f("pk_policies")),
        sa.UniqueConstraint(
            "environment_id", "id", "version", name=op.f("uq_policies_environment_id_id_version")
        ),
    )
    op.create_table(
        "sessions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("identity_ref", sa.String(), nullable=False),
        sa.Column("credential_ref", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("role IN ('operator','visitor')", name=op.f("ck_sessions_role")),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_sessions_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
        sa.UniqueConstraint("credential_ref", name=op.f("uq_sessions_credential_ref")),
    )
    op.create_index(
        op.f("ix_sessions_environment_id_expires_at"),
        "sessions",
        ["environment_id", "expires_at"],
        unique=False,
    )
    op.create_table(
        "action_requests",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=True),
        sa.Column("payload_sha256", sa.String(), nullable=False),
        sa.Column("request", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("policy_decision", sa.String(), nullable=False),
        sa.Column("matched_policy_id", sa.Uuid(), nullable=True),
        sa.Column("policy_version", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("replay_of", sa.Uuid(), nullable=True),
        sa.Column(
            "upstream_key", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("capability_version", sa.Integer(), nullable=True),
        sa.Column("first_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("response_status_code", sa.Integer(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("gateway_overhead_ms", sa.Float(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "(status IN ('succeeded','failed_fast','dlq','rejected','expired')) = (completed_at IS NOT NULL)",
            name=op.f("ck_action_requests_completion"),
        ),
        sa.CheckConstraint(
            "idempotency_key IS NOT DISTINCT FROM (request->>'idempotency_key')",
            name=op.f("ck_action_requests_signed_key"),
        ),
        sa.CheckConstraint(
            "idempotency_key ~ '^[A-Za-z0-9._:-]{1,128}$'",
            name=op.f("ck_action_requests_key_format"),
        ),
        sa.CheckConstraint(
            "payload_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_action_requests_fingerprint")
        ),
        sa.CheckConstraint(
            "policy_decision <> 'DENY' OR status = 'rejected'",
            name=op.f("ck_action_requests_denied"),
        ),
        sa.CheckConstraint(
            "policy_decision <> 'REQUIRE_APPROVAL' OR matched_policy_id IS NOT NULL",
            name=op.f("ck_action_requests_approval_rule"),
        ),
        sa.CheckConstraint(
            "policy_decision IN ('ALLOW','DENY','REQUIRE_APPROVAL')",
            name=op.f("ck_action_requests_decision"),
        ),
        sa.CheckConstraint(
            "request ? 'method' AND (request->>'method' = 'GET' OR idempotency_key IS NOT NULL)",
            name=op.f("ck_action_requests_write_key"),
        ),
        sa.CheckConstraint(
            "status <> 'awaiting_approval' OR policy_decision = 'REQUIRE_APPROVAL'",
            name=op.f("ck_action_requests_approval"),
        ),
        sa.CheckConstraint(
            "status IN ('queued','awaiting_approval','executing','succeeded','failed_fast','dlq','rejected','expired','outcome_unknown')",
            name=op.f("ck_action_requests_status"),
        ),
        sa.CheckConstraint(
            "(matched_policy_id IS NULL) = (policy_version IS NULL)",
            name=op.f("ck_action_requests_policy_ref"),
        ),
        sa.CheckConstraint("gateway_overhead_ms >= 0", name=op.f("ck_action_requests_overhead")),
        sa.CheckConstraint(
            "replay_of IS NULL OR replay_of <> id", name=op.f("ck_action_requests_replay")
        ),
        sa.CheckConstraint(
            "response_status_code BETWEEN 100 AND 599",
            name=op.f("ck_action_requests_response_code"),
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_action_requests_version")),
        sa.ForeignKeyConstraint(
            ["environment_id", "agent_id"],
            ["agents.environment_id", "agents.id"],
            name=op.f("fk_action_requests_environment_id_agent_id_agents"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id", "matched_policy_id", "policy_version"],
            ["policies.environment_id", "policies.id", "policies.version"],
            name=op.f(
                "fk_action_requests_environment_id_matched_policy_id_policy_version_policies"
            ),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id", "replay_of"],
            ["action_requests.environment_id", "action_requests.id"],
            name=op.f("fk_action_requests_environment_id_replay_of_action_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_action_requests_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_action_requests")),
        sa.UniqueConstraint("environment_id", "agent_id", "idempotency_key", name="uq_action_key"),
        sa.UniqueConstraint(
            "environment_id", "id", name=op.f("uq_action_requests_environment_id_id")
        ),
        sa.UniqueConstraint("upstream_key", name=op.f("uq_action_requests_upstream_key")),
    )
    op.create_index(
        op.f("ix_action_requests_environment_id_agent_id_created_at"),
        "action_requests",
        ["environment_id", "agent_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_action_requests_environment_id_replay_of"),
        "action_requests",
        ["environment_id", "replay_of"],
        unique=False,
    )
    op.create_index(
        op.f("ix_action_requests_environment_id_status_created_at"),
        "action_requests",
        ["environment_id", "status", "created_at"],
        unique=False,
    )
    op.create_table(
        "approval_tasks",
        sa.Column("status", sa.String(), server_default="pending", nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewer_name", sa.String(), nullable=True),
        sa.Column("review_note", sa.String(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=False),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending','approved','rejected','expired')",
            name=op.f("ck_approval_tasks_status"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('approved','rejected') OR (decided_at IS NOT NULL AND decided_at < expires_at AND reviewer_name IS NOT NULL)",
            name=op.f("ck_approval_tasks_review"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id", "action_id"],
            ["action_requests.environment_id", "action_requests.id"],
            name=op.f("fk_approval_tasks_environment_id_action_id_action_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_approval_tasks_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval_tasks")),
        sa.UniqueConstraint(
            "environment_id", "action_id", name=op.f("uq_approval_tasks_environment_id_action_id")
        ),
    )
    op.create_index(
        "ix_pending_expiry",
        "approval_tasks",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status='pending'"),
    )
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("resource_ref", sa.String(), nullable=True),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "event_type <> 'action.changed' OR (action_id IS NOT NULL AND version IS NOT NULL)",
            name=op.f("ck_audit_events_action_event"),
        ),
        sa.CheckConstraint("version > 0", name=op.f("ck_audit_events_version")),
        sa.ForeignKeyConstraint(
            ["environment_id", "action_id"],
            ["action_requests.environment_id", "action_requests.id"],
            name=op.f("fk_audit_events_environment_id_action_id_action_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_audit_events_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
        sa.UniqueConstraint(
            "environment_id",
            "action_id",
            "version",
            name=op.f("uq_audit_events_environment_id_action_id_version"),
        ),
    )
    op.create_index(
        op.f("ix_audit_events_environment_id_occurred_at"),
        "audit_events",
        ["environment_id", "occurred_at"],
        unique=False,
    )
    op.create_table(
        "dead_letter_items",
        sa.Column("failure_reason", sa.String(), nullable=False),
        sa.Column("last_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("replay_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=False),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("replay_count >= 0", name=op.f("ck_dead_letter_items_replay_count")),
        sa.ForeignKeyConstraint(
            ["environment_id", "action_id"],
            ["action_requests.environment_id", "action_requests.id"],
            name=op.f("fk_dead_letter_items_environment_id_action_id_action_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_dead_letter_items_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dead_letter_items")),
        sa.UniqueConstraint(
            "environment_id",
            "action_id",
            name=op.f("uq_dead_letter_items_environment_id_action_id"),
        ),
    )
    op.create_table(
        "dispatch",
        sa.Column("queued_version", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(), server_default="ready", nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=False),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "status <> 'claimed' OR lease_until IS NOT NULL", name=op.f("ck_dispatch_lease")
        ),
        sa.CheckConstraint(
            "status IN ('ready','claimed','done','cancelled')", name=op.f("ck_dispatch_status")
        ),
        sa.CheckConstraint(
            "queued_version > 0 AND attempt_number > 0", name=op.f("ck_dispatch_sequence")
        ),
        sa.ForeignKeyConstraint(
            ["environment_id", "action_id"],
            ["action_requests.environment_id", "action_requests.id"],
            name=op.f("fk_dispatch_environment_id_action_id_action_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_dispatch_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dispatch")),
        sa.UniqueConstraint(
            "environment_id",
            "action_id",
            "queued_version",
            name=op.f("uq_dispatch_environment_id_action_id_queued_version"),
        ),
    )
    op.create_index(
        "ix_dispatch_ready",
        "dispatch",
        ["not_before"],
        unique=False,
        postgresql_where=sa.text("status='ready'"),
    )
    op.create_table(
        "execution_attempts",
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("latency_ms", sa.Float(), nullable=False),
        sa.Column("upstream_status_code", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("action_id", sa.Uuid(), nullable=False),
        sa.Column("environment_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "next_retry_at IS NULL OR outcome IN ('retryable_failure','uncertain')",
            name=op.f("ck_execution_attempts_retry"),
        ),
        sa.CheckConstraint(
            "outcome IN ('success','permanent_failure','retryable_failure','uncertain')",
            name=op.f("ck_execution_attempts_outcome"),
        ),
        sa.CheckConstraint(
            "attempt_number > 0 AND latency_ms >= 0", name=op.f("ck_execution_attempts_metrics")
        ),
        sa.CheckConstraint(
            "upstream_status_code BETWEEN 100 AND 599",
            name=op.f("ck_execution_attempts_http_status"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id", "action_id"],
            ["action_requests.environment_id", "action_requests.id"],
            name=op.f("fk_execution_attempts_environment_id_action_id_action_requests"),
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"],
            ["environments.id"],
            name=op.f("fk_execution_attempts_environment_id_environments"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_execution_attempts")),
        sa.UniqueConstraint(
            "environment_id",
            "action_id",
            "attempt_number",
            name=op.f("uq_execution_attempts_environment_id_action_id_attempt_number"),
        ),
    )
    # Event and policy history can only disappear during environment cleanup.
    op.execute("""
        CREATE FUNCTION protect_history() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        BEGIN
            IF TG_OP = 'DELETE' AND NOT EXISTS (
                SELECT 1 FROM environments WHERE id = OLD.environment_id
            ) THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'History is append-only' USING ERRCODE = '23514';
        END $$
    """)
    for table in ("policies", "audit_events"):
        op.execute(f"""
            CREATE TRIGGER protect_history BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION protect_history()
        """)
    op.execute("""
        CREATE FUNCTION guard_action() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (NEW.id, NEW.environment_id, NEW.agent_id, NEW.request, NEW.idempotency_key,
                NEW.payload_sha256, NEW.policy_decision, NEW.matched_policy_id,
                NEW.policy_version, NEW.replay_of, NEW.upstream_key, NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.environment_id, OLD.agent_id, OLD.request, OLD.idempotency_key,
                OLD.payload_sha256, OLD.policy_decision, OLD.matched_policy_id,
                OLD.policy_version, OLD.replay_of, OLD.upstream_key, OLD.created_at) THEN
                RAISE EXCEPTION 'Action identity is immutable' USING ERRCODE = '23514';
            END IF;
            IF NEW.status = OLD.status AND NEW.version = OLD.version THEN
                RETURN NEW;
            END IF;
            IF NEW.version <> OLD.version + 1 OR NOT (
                (OLD.status = 'queued' AND NEW.status IN ('executing','expired')) OR
                (OLD.status = 'awaiting_approval' AND NEW.status IN ('queued','rejected','expired')) OR
                (OLD.status = 'executing' AND NEW.status IN
                    ('succeeded','failed_fast','queued','dlq','outcome_unknown')) OR
                (OLD.status = 'outcome_unknown' AND NEW.status IN ('succeeded','dlq'))
            ) THEN
                RAISE EXCEPTION 'Invalid action transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER guard_action BEFORE UPDATE ON action_requests
        FOR EACH ROW EXECUTE FUNCTION guard_action()
    """)
    op.execute("""
        CREATE FUNCTION record_action_event() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        BEGIN
            INSERT INTO audit_events (environment_id, action_id, version, actor,
                                      event_type, summary, occurred_at)
            VALUES (NEW.environment_id, NEW.id, NEW.version,
                    coalesce(nullif(current_setting('actiongate.actor', true), ''),
                             CASE WHEN TG_OP = 'INSERT' THEN 'agent:' || NEW.agent_id::text
                                  ELSE 'system' END),
                    'action.changed', jsonb_build_object('status', NEW.status), clock_timestamp());
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER action_created AFTER INSERT ON action_requests
        FOR EACH ROW EXECUTE FUNCTION record_action_event()
    """)
    op.execute("""
        CREATE TRIGGER action_changed AFTER UPDATE OF status ON action_requests
        FOR EACH ROW WHEN (NEW.status IS DISTINCT FROM OLD.status)
        EXECUTE FUNCTION record_action_event()
    """)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TRIGGER action_changed ON action_requests")
    op.execute("DROP TRIGGER action_created ON action_requests")
    op.execute("DROP TRIGGER guard_action ON action_requests")
    op.execute("DROP FUNCTION record_action_event()")
    op.execute("DROP FUNCTION guard_action()")
    op.execute("DROP TRIGGER protect_history ON policies")
    op.execute("DROP TRIGGER protect_history ON audit_events")
    op.execute("DROP FUNCTION protect_history()")
    op.drop_table("execution_attempts")
    op.drop_index(
        "ix_dispatch_ready", table_name="dispatch", postgresql_where=sa.text("status='ready'")
    )
    op.drop_table("dispatch")
    op.drop_table("dead_letter_items")
    op.drop_index(op.f("ix_audit_events_environment_id_occurred_at"), table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_index(
        "ix_pending_expiry",
        table_name="approval_tasks",
        postgresql_where=sa.text("status='pending'"),
    )
    op.drop_table("approval_tasks")
    op.drop_index(
        op.f("ix_action_requests_environment_id_status_created_at"), table_name="action_requests"
    )
    op.drop_index(op.f("ix_action_requests_environment_id_replay_of"), table_name="action_requests")
    op.drop_index(
        op.f("ix_action_requests_environment_id_agent_id_created_at"), table_name="action_requests"
    )
    op.drop_table("action_requests")
    op.drop_index(op.f("ix_sessions_environment_id_expires_at"), table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("policies")
    op.drop_table("agents")
    op.drop_index(
        "ix_environment_expiry",
        table_name="environments",
        postgresql_where=sa.text("status='active'"),
    )
    op.drop_table("environments")
