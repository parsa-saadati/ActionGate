from datetime import UTC, datetime
from uuid import UUID

from fastapi.responses import JSONResponse

from app.models import ActionRequest


def error(status: int, code: str, action_id: UUID | None = None, headers=None):
    data = {"code": code, "message": code.replace("_", " ").capitalize()}
    if action_id:
        data["action_id"] = str(action_id)
    return JSONResponse(data, status_code=status, headers=headers)


def utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def snapshot(action: ActionRequest, attempts):
    data = {
        "action_id": str(action.id),
        "agent_id": str(action.agent_id),
        "status": action.status,
        "version": action.version,
        "created_at": utc(action.created_at),
        "request": action.request,
        "policy_decision": action.policy_decision,
        "attempts": [],
    }
    for field in ("matched_policy_id", "replay_of"):
        if value := getattr(action, field):
            data[field] = str(value)
    for field in ("response_status_code", "response_body", "gateway_overhead_ms"):
        if (value := getattr(action, field)) is not None:
            data[field] = value
    if action.completed_at:
        data["completed_at"] = utc(action.completed_at)
    for attempt in attempts:
        entry = {
            "attempt_number": attempt.attempt_number,
            "started_at": utc(attempt.started_at),
            "latency_ms": attempt.latency_ms,
            "outcome": attempt.outcome,
        }
        if attempt.upstream_status_code:
            entry["upstream_status_code"] = attempt.upstream_status_code
        if attempt.next_retry_at:
            entry["next_retry_at"] = utc(attempt.next_retry_at)
        data["attempts"].append(entry)
    return data
