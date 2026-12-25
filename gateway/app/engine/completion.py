"""Persist ordinary successful dispatches in one statement inside the worker transaction."""

import json

from sqlalchemy import text

# Lock the same rows as the general path. Only the matching lease version can finish.
# Replays need separate ancestor resolution, handled by the regular state machine.
COMPLETE = text("""
WITH input AS (
    SELECT * FROM jsonb_to_recordset(CAST(:payload AS jsonb)) AS x(
        dispatch_id uuid, env uuid, version integer, latency float8, code integer, body jsonb
    )
), locked AS MATERIALIZED (
    SELECT i.*, d.attempt_number, d.started_at, a.id AS action_id
    FROM input i
    JOIN dispatch d ON d.id=i.dispatch_id AND d.environment_id=i.env
    JOIN action_requests a ON a.id=d.action_id AND a.environment_id=i.env
    WHERE d.status='claimed' AND a.status='executing' AND a.version=i.version
      AND a.replay_of IS NULL
    ORDER BY d.id FOR UPDATE OF d,a
), finished AS (
    UPDATE action_requests a
    SET status='succeeded', version=a.version+1, completed_at=clock_timestamp(),
        response_status_code=l.code, response_body=l.body
    FROM locked l WHERE a.id=l.action_id AND a.environment_id=l.env
    RETURNING a.id
), closed AS (
    UPDATE dispatch d SET status='done', lease_until=NULL
    FROM locked l WHERE d.id=l.dispatch_id
    RETURNING d.id
), recorded AS (
INSERT INTO execution_attempts
    (environment_id, action_id, attempt_number, started_at, latency_ms,
     upstream_status_code, outcome)
SELECT env, action_id, attempt_number, started_at, latency, code, 'success'
FROM locked JOIN finished ON finished.id=locked.action_id
JOIN closed ON closed.id=locked.dispatch_id
RETURNING action_id
)
SELECT dispatch_id FROM locked JOIN recorded USING (action_id)
""")


async def finish_successes(db, completed):
    rows = [
        {
            "dispatch_id": str(job.dispatch_id),
            "env": str(job.environment_id),
            "version": job.version,
            "latency": max(0, latency),
            "code": result.code,
            "body": result.body,
        }
        for job, result, latency in completed
    ]
    return set(await db.scalars(COMPLETE, {"payload": json.dumps(rows)}))
