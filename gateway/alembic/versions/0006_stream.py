"""Append-only refund claims, outcome log and bounded batch leases."""
from alembic import op
revision="0006"
down_revision="0005"

def upgrade():
    op.execute("""CREATE TABLE stream_actions (
	id UUID DEFAULT gen_random_uuid() NOT NULL,
	environment_id UUID NOT NULL,
	agent_id UUID NOT NULL,
	key VARCHAR NOT NULL,
	digest VARCHAR NOT NULL,
	compact BOOLEAN NOT NULL,
	amount BIGINT NOT NULL,
	currency VARCHAR NOT NULL,
	policy UUID,
	revision INTEGER,
	upstream_key UUID DEFAULT gen_random_uuid() NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_stream_actions PRIMARY KEY (id),
	CONSTRAINT uq_stream_actions_agent_id_key UNIQUE (agent_id, key),
	CONSTRAINT fk_stream_actions_environment_id_agent_id_agents FOREIGN KEY(environment_id, agent_id) REFERENCES agents (environment_id, id),
	CONSTRAINT fk_stream_actions_environment_id_policy_revision_policies FOREIGN KEY(environment_id, policy, revision) REFERENCES policies (environment_id, id, version),
	CONSTRAINT ck_stream_actions_refund CHECK (NOT compact OR (amount > 0 AND currency ~ '^[A-Z]{3}$'))
)""")
    op.execute("""CREATE INDEX ix_stream_actions_environment_id_created_at_id ON stream_actions (environment_id, created_at, id) WHERE compact""")
    op.execute("""CREATE TABLE stream_results (
	id UUID NOT NULL,
	status VARCHAR NOT NULL,
	code INTEGER NOT NULL,
	elapsed_us INTEGER NOT NULL,
	confirmed BIGINT,
	finished TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_stream_results PRIMARY KEY (id),
	CONSTRAINT ck_stream_results_state CHECK (status IN ('succeeded','failed_fast','outcome_unknown')),
	CONSTRAINT fk_stream_results_id_stream_actions FOREIGN KEY(id) REFERENCES stream_actions (id)
)""")
    op.execute("""CREATE TABLE stream_leases (
	token UUID NOT NULL,
	ids UUID[] NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_stream_leases PRIMARY KEY (token)
)""")
    op.execute("""CREATE TABLE stream_outbox (
	sequence BIGSERIAL NOT NULL,
	ids UUID[] NOT NULL,
	states TEXT[],
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	CONSTRAINT pk_stream_outbox PRIMARY KEY (sequence)
)""")

def downgrade():
    from sqlalchemy import text
    if op.get_bind().scalar(text("SELECT EXISTS(SELECT 1 FROM stream_actions)")):
        raise RuntimeError("Archive stream history and restore a compatible backup instead of dropping live receipts")
    op.drop_table("stream_outbox")
    op.drop_table("stream_leases")
    op.drop_table("stream_results")
    op.drop_table("stream_actions")
