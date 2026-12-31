"""Replay a confirmed failure under the original agent and current policy."""

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core.security import CHAOS_ORIGIN
from app.core.webhook import configured, validate_body
from app.engine.idempotency import admit
from app.engine.retry import TARGET
from app.engine.review import rules
from app.models import ActionRequest, Agent, DeadLetterItem
from app.views import error


class Refund(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    amount: int = Field(gt=0, le=9_007_199_254_740_991)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class Replay(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    body: dict | None = None


async def replay(db, uid, letter_id, key, changes):
    letter = await db.scalar(
        select(DeadLetterItem)
        .where(DeadLetterItem.environment_id == uid, DeadLetterItem.id == letter_id)
        .with_for_update()
    )
    if not letter:
        return error(404, "not_found")
    parent = await db.scalar(
        select(ActionRequest).where(
            ActionRequest.environment_id == uid, ActionRequest.id == letter.action_id
        )
    )
    if not parent or parent.status != "dlq":
        return error(409, "replay_blocked")
    agent = await db.scalar(
        select(Agent)
        .where(Agent.environment_id == uid, Agent.id == parent.agent_id, Agent.is_active)
        .with_for_update(read=True)
    )
    endpoint = configured()
    event = (
        endpoint
        and parent.agent_id == endpoint.agent_id
        and parent.request["target_url"] == endpoint.url
    )
    if (
        not agent
        or (endpoint.origin if event else CHAOS_ORIGIN) not in agent.allowed_targets
        or (not event and parent.request["target_url"] != TARGET)
        or parent.request["method"] != "POST"
        or parent.request.get("headers")
    ):
        return error(403, "target_forbidden")
    previous = await db.scalar(
        select(ActionRequest.id).where(
            ActionRequest.environment_id == uid,
            ActionRequest.agent_id == agent.id,
            ActionRequest.idempotency_key == key,
        )
    )
    if previous:
        return error(409, "replay_blocked", previous)
    blocking = await db.scalar(
        select(ActionRequest.id).where(
            ActionRequest.environment_id == uid,
            ActionRequest.replay_of == parent.id,
            ActionRequest.status.in_(
                ("queued", "executing", "awaiting_approval", "outcome_unknown", "succeeded", "dlq")
            ),
        )
    )
    if letter.resolved_at or blocking:
        return error(409, "replay_blocked", blocking)
    if "body" in changes.model_fields_set and changes.body is None:
        return error(422, "invalid_request")
    try:
        body = parent.request["body"] if changes.body is None else changes.body
        body = validate_body(body) if event else Refund.model_validate(body).model_dump()
        payload = parent.request | {"body": body, "idempotency_key": key}
        decision = (await rules(db, uid)).evaluate(payload)
    except ValueError:
        return error(422, "invalid_request")
    from app.seed import STREAM_AGENT

    if agent.id == STREAM_AGENT:
        from sqlalchemy.dialects.postgresql import insert

        from app.engine.idempotency import fingerprint
        from app.models import StreamAction

        reserved = await db.scalar(
            insert(StreamAction)
            .values(
                environment_id=uid,
                agent_id=agent.id,
                key=key,
                digest=fingerprint(payload),
                compact=False,
                amount=0,
                currency="",
            )
            .on_conflict_do_nothing()
            .returning(StreamAction.id)
        )
        if not reserved:
            return error(409, "replay_blocked")
    result = await admit(
        db,
        environment_id=uid,
        agent_id=agent.id,
        request=payload,
        header_key=key,
        decision=decision,
        replay_of=parent.id,
    )
    if not result.created:
        return error(409, "replay_blocked", result.action.id)
    letter.replay_count += 1
    if agent.key_ref == "internal:scenario":
        result.action.scenario = "success"
    if result.code:
        return error(result.status_code, result.code, result.action.id)
    return {"action_id": str(result.action.id), "status": result.action.status}
