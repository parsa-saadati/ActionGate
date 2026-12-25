"""Durable SSE notifications, per-attempt timing and trusted simulator settings."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.add_column("action_requests", sa.Column("retry_until", sa.DateTime(timezone=True)))
    op.add_column("action_requests", sa.Column("scenario", sa.String()))
    op.add_column("dispatch", sa.Column("started_at", sa.DateTime(timezone=True)))
    op.create_table(
        "event_outbox",
        sa.Column(
            "event_id",
            sa.Uuid(),
            sa.ForeignKey("audit_events.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    op.execute("""
        CREATE FUNCTION queue_action_event() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        BEGIN
            INSERT INTO event_outbox(event_id) VALUES (NEW.id);
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER notify_action AFTER INSERT ON audit_events
        FOR EACH ROW WHEN (NEW.event_type = 'action.changed')
        EXECUTE FUNCTION queue_action_event()
    """)


def downgrade():
    op.execute("DROP TRIGGER notify_action ON audit_events")
    op.execute("DROP FUNCTION queue_action_event()")
    op.drop_table("event_outbox")
    op.drop_column("dispatch", "started_at")
    op.drop_column("action_requests", "scenario")
    op.drop_column("action_requests", "retry_until")
