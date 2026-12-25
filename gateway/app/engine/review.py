"""Policy revisions and atomic approval transitions, shared by API and scheduler."""

from uuid import UUID

from sqlalchemy import func, select

from app.engine.idempotency import admit, existing, fingerprint
from app.engine.policy import PolicyEngine, Rule
from app.models import ActionRequest, ApprovalTask, Dispatch, Environment, Policy


async def revisions(db, uid):
    latest = await db.scalars(
        select(Policy)
        .where(Policy.environment_id == uid)
        .distinct(Policy.id)
        .order_by(Policy.id, Policy.version.desc())
    )
    return sorted(latest, key=lambda p: (p.rule["priority"], p.id))


async def rules(db, uid):
    return PolicyEngine(
        [(p.id, p.version, Rule.model_validate(p.rule)) for p in await revisions(db, uid)]
    )


async def submit(db, uid, agent_id, payload, *, scenario=None):
    # Serializes against policy edits, not other submissions. Existing keys retain
    # their original decision even if a later rule requires different fields.
    await db.scalar(select(Environment.id).where(Environment.id == uid).with_for_update(read=True))
    key = payload["idempotency_key"]
    old = await db.scalar(
        select(ActionRequest).where(
            ActionRequest.environment_id == uid,
            ActionRequest.agent_id == agent_id,
            ActionRequest.idempotency_key == key,
        )
    )
    if old:
        return await existing(db, old, fingerprint(payload))
    decision = (await rules(db, uid)).evaluate(payload)
    result = await admit(
        db,
        environment_id=uid,
        agent_id=agent_id,
        request=payload,
        header_key=key,
        decision=decision,
    )
    if scenario and result.created:
        result.action.scenario = scenario
    return result


def transition(db, task, action, now, *, approve=False, reviewer=None, note=None):
    if task.status != "pending" or action.status != "awaiting_approval":
        return False
    action.version += 1
    if now >= task.expires_at:
        task.status = action.status = "expired"
        action.completed_at = now
        return False
    if not reviewer:
        raise ValueError("A reviewer is required")
    task.decided_at = now
    task.reviewer_name = reviewer
    task.review_note = note
    if approve:
        task.status = "approved"
        action.status = "queued"
        db.add(
            Dispatch(
                environment_id=task.environment_id,
                action_id=action.id,
                queued_version=action.version,
                attempt_number=1,
                not_before=now,
            )
        )
    else:
        task.status = action.status = "rejected"
        action.completed_at = now
    return True


def tasks():
    return select(ApprovalTask, ActionRequest).join(
        ActionRequest,
        (ApprovalTask.action_id == ActionRequest.id)
        & (ApprovalTask.environment_id == ActionRequest.environment_id),
    )


async def review(db, uid: UUID, task_id: UUID, reviewer: str, approve: bool, note: str | None):
    row = (
        await db.execute(
            tasks()
            .where(ApprovalTask.environment_id == uid, ApprovalTask.id == task_id)
            .with_for_update()
        )
    ).one_or_none()
    if not row:
        raise LookupError("not_found")
    now = await db.scalar(select(func.clock_timestamp()))
    expiry = await db.scalar(select(Environment.expires_at).where(Environment.id == uid))
    if expiry and expiry <= now:
        raise PermissionError("session_expired")
    if transition(db, *row, now, approve=approve, reviewer=reviewer, note=note):
        return row[0]
    return None


async def expire_tasks(db):
    due = await db.execute(
        tasks()
        .where(ApprovalTask.status == "pending", ApprovalTask.expires_at <= func.now())
        .order_by(ApprovalTask.expires_at)
        .limit(100)
        .with_for_update(skip_locked=True)
    )
    now = await db.scalar(select(func.clock_timestamp()))
    for task, action in due:
        transition(db, task, action, now)
