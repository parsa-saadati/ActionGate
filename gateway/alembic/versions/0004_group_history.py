"""Write audit records and outbox entries in sets without changing their granularity."""

from alembic import op

revision = "0004"
down_revision = "0003"


def detach():
    op.execute("DROP TRIGGER action_created ON action_requests")
    op.execute("DROP TRIGGER action_changed ON action_requests")
    op.execute("DROP TRIGGER notify_action ON audit_events")


def upgrade():
    # Keep the original row-trigger functions available for rollback. The BEFORE
    # UPDATE guard still validates every transition and makes id immutable.
    detach()
    op.execute("""
        CREATE FUNCTION record_action_set() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        DECLARE actor_name text := nullif(current_setting('actiongate.actor', true), '');
        BEGIN
            IF TG_OP = 'INSERT' THEN
                INSERT INTO audit_events (environment_id, action_id, version, actor,
                                          event_type, summary, occurred_at)
                SELECT environment_id, id, version, coalesce(actor_name, 'agent:' || agent_id::text),
                       'action.changed', jsonb_build_object('status', status), clock_timestamp()
                FROM new_rows;
            ELSE
                INSERT INTO audit_events (environment_id, action_id, version, actor,
                                          event_type, summary, occurred_at)
                SELECT n.environment_id, n.id, n.version, coalesce(actor_name, 'system'),
                       'action.changed', jsonb_build_object('status', n.status), clock_timestamp()
                FROM new_rows n JOIN old_rows o USING (id)
                WHERE n.status IS DISTINCT FROM o.status;
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION queue_action_set() RETURNS trigger LANGUAGE plpgsql
        SET search_path FROM CURRENT AS $$
        BEGIN
            INSERT INTO event_outbox(event_id, occurred_at)
            SELECT id, occurred_at FROM added_events WHERE event_type='action.changed';
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER action_created AFTER INSERT ON action_requests
        REFERENCING NEW TABLE AS new_rows
        FOR EACH STATEMENT EXECUTE FUNCTION record_action_set()
    """)
    op.execute("""
        CREATE TRIGGER action_changed AFTER UPDATE ON action_requests
        REFERENCING NEW TABLE AS new_rows OLD TABLE AS old_rows
        FOR EACH STATEMENT EXECUTE FUNCTION record_action_set()
    """)
    op.execute("""
        CREATE TRIGGER notify_action AFTER INSERT ON audit_events
        REFERENCING NEW TABLE AS added_events
        FOR EACH STATEMENT EXECUTE FUNCTION queue_action_set()
    """)


def downgrade():
    detach()
    op.execute("DROP FUNCTION queue_action_set()")
    op.execute("DROP FUNCTION record_action_set()")
    op.execute("""
        CREATE TRIGGER action_created AFTER INSERT ON action_requests
        FOR EACH ROW EXECUTE FUNCTION record_action_event()
    """)
    op.execute("""
        CREATE TRIGGER action_changed AFTER UPDATE OF status ON action_requests
        FOR EACH ROW WHEN (NEW.status IS DISTINCT FROM OLD.status)
        EXECUTE FUNCTION record_action_event()
    """)
    op.execute("""
        CREATE TRIGGER notify_action AFTER INSERT ON audit_events
        FOR EACH ROW WHEN (NEW.event_type = 'action.changed')
        EXECUTE FUNCTION queue_action_event()
    """)
