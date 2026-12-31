"""Session-scoped console endpoints. No environment ID is accepted from a client."""

from collections import defaultdict
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select, text, tuple_

from app import stream
from app.core.circuits import HOST, breaker
from app.core.management import managed, read_snapshot
from app.core.sandbox import Visitor
from app.core.security import CHAOS_ORIGIN, KEY, Execute
from app.core.webhook import configured
from app.engine.idempotency import Effect
from app.engine.policy import Rule
from app.engine.replay import Replay, replay
from app.engine.review import review, revisions, rules, submit
from app.events import stream as event_stream
from app.models import (
    ActionRequest,
    Agent,
    ApprovalTask,
    AuditEvent,
    DeadLetterItem,
    ExecutionAttempt,
    Policy,
)
from app.views import error, snapshot, utc

router = APIRouter(prefix="/v1")


@router.post("/sandbox/session", status_code=201)
async def create_session(request: Request):
    state = request.app.state
    async with state.sessions.begin() as db:
        issued = await state.sandbox.issue(
            db,
            state.redis,
            source=request.client.host,
            origin=request.headers.get("origin", ""),
            expected_origin=state.origin,
        )
    return JSONResponse(
        issued.visitor.public(),
        status_code=201,
        headers={"Set-Cookie": issued.cookie(), "Cache-Control": "no-store"},
    )


@router.get("/sandbox/session")
async def session(request: Request):
    async with managed(request, visitor=True) as (_, p):
        return Visitor(p.uid, p.expires, p.rpm).public()


@router.delete("/sandbox/session", status_code=204)
async def end_session(request: Request):
    async with managed(request, visitor=True, exclusive=True) as (db, _):
        await request.app.state.sandbox.revoke(db, request.cookies["ag_session"])
    response = Response(status_code=204)
    response.delete_cookie("ag_session", secure=True, httponly=True, samesite="lax")
    return response


def policy_view(row):
    return {"id": str(row.id), "rule": row.rule}


async def save_policy(db, uid, rule, previous=None):
    row = Policy(
        environment_id=uid,
        id=previous.id if previous else uuid4(),
        version=previous.version + 1 if previous else 1,
        rule=rule.model_dump(exclude_unset=True),
    )
    db.add(row)
    actor = await db.scalar(select(func.current_setting("actiongate.actor")))
    db.add(
        AuditEvent(
            environment_id=uid,
            actor=actor,
            event_type="policy.changed",
            resource_ref=str(row.id),
            summary={"revision": row.version},
        )
    )
    return policy_view(row)


@router.get("/policies")
async def policies(request: Request):
    async with managed(request) as (db, p):
        return [policy_view(r) for r in await revisions(db, p.uid)]


@router.post("/policies", status_code=201)
async def create_policy(request: Request, rule: Rule):
    async with managed(request, exclusive=True) as (db, p):
        return await save_policy(db, p.uid, rule)


@router.patch("/policies/{policy_id}")
async def edit_policy(policy_id: UUID, request: Request, changes: dict):
    async with managed(request, exclusive=True) as (db, p):
        previous = await db.scalar(
            select(Policy)
            .where(Policy.environment_id == p.uid, Policy.id == policy_id)
            .order_by(Policy.version.desc())
            .limit(1)
        )
        if not previous:
            return error(404, "not_found")
        if not changes:
            return error(422, "invalid_request")
        try:
            rule = Rule.model_validate(previous.rule | changes)
        except ValueError:
            return error(422, "invalid_request")
        return await save_policy(db, p.uid, rule, previous)


@router.post("/policies/dry-run")
async def dry_run(request: Request, payload: Execute):
    async with managed(request) as (db, p):
        try:
            return (await rules(db, p.uid)).dry_run(payload.model_dump(exclude_none=True))
        except ValueError:
            return error(422, "invalid_request")


def task_view(row):
    data = {
        "id": str(row.id),
        "action_id": str(row.action_id),
        "status": row.status,
        "expires_at": utc(row.expires_at),
    }
    if row.decided_at:
        data.update(decided_at=utc(row.decided_at), reviewer_name=row.reviewer_name)
    if row.review_note is not None:
        data["review_note"] = row.review_note
    return data


@router.get("/approvals")
async def approvals(request: Request):
    async with managed(request) as (db, p):
        pending = await db.scalars(
            select(ApprovalTask)
            .where(
                ApprovalTask.environment_id == p.uid,
                ApprovalTask.status == "pending",
                ApprovalTask.expires_at > func.clock_timestamp(),
            )
            .order_by(ApprovalTask.expires_at)
        )
        return [task_view(row) for row in pending]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    note: str = Field(default="", max_length=1000)


async def decide(request, task_id, approve, body):
    async with managed(request) as (db, p):
        note = body.note if body and "note" in body.model_fields_set else None
        task = await review(db, p.uid, task_id, p.name, approve, note)
        if task is None:
            return error(409, "approval_closed")
        return task_view(task)


@router.post("/approvals/{task_id}/approve")
async def approve(task_id: UUID, request: Request, body: Review | None = None):
    return await decide(request, task_id, True, body)


@router.post("/approvals/{task_id}/reject")
async def reject(task_id: UUID, request: Request, body: Review | None = None):
    return await decide(request, task_id, False, body)


@router.get("/actions/stream", response_class=StreamingResponse)
async def events(request: Request, mode: Literal["all", "latest"] = "all"):
    async with managed(request) as (_, p):
        pass
    return StreamingResponse(
        event_stream(request, p, latest=mode == "latest"),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/actions")
async def actions(
    request: Request,
    status: Literal[
        "queued",
        "awaiting_approval",
        "executing",
        "succeeded",
        "failed_fast",
        "dlq",
        "rejected",
        "expired",
        "outcome_unknown",
    ]
    | None = None,
    agent_id: UUID | None = None,
    policy_decision: Effect | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: UUID | None = None,
):
    async with read_snapshot(request) as (db, p):
        query = select(ActionRequest).where(ActionRequest.environment_id == p.uid)
        for column, value in (
            (ActionRequest.status, status),
            (ActionRequest.agent_id, agent_id),
            (ActionRequest.policy_decision, policy_decision),
        ):
            if value is not None:
                query = query.where(column == value)
        last = None
        if cursor:
            last = await stream.cursor_row(db, p.uid, cursor)
            if not last:
                return error(404, "not_found")
            query = query.where(
                tuple_(ActionRequest.created_at, ActionRequest.id) < (last.created_at, last.id)
            )
        merged, next_cursor = await stream.mixed_page(
            db,
            p.uid,
            query,
            limit,
            last,
            status=status,
            agent_id=agent_id,
            decision=policy_decision,
        )
        rows = [a for _, _, a, _ in merged if a]
        attempts = defaultdict(list)
        if rows:
            for a in await db.scalars(
                select(ExecutionAttempt)
                .where(
                    ExecutionAttempt.environment_id == p.uid,
                    ExecutionAttempt.action_id.in_([r.id for r in rows[:limit]]),
                )
                .order_by(ExecutionAttempt.attempt_number)
            ):
                attempts[a.action_id].append(a)
        return {
            "items": [
                snapshot(r, attempts[r.id]) if r else stream.response(event)
                for _, _, r, event in merged
            ],
            "next_cursor": next_cursor,
        }


@router.post("/dlq/{letter_id}/replay", status_code=202)
async def replay_letter(
    letter_id: UUID,
    changes: Replay,
    request: Request,
    idempotency_key: Annotated[str, Header(pattern=KEY)],
):
    async with managed(request) as (db, p):
        return await replay(db, p.uid, letter_id, idempotency_key, changes)


@router.get("/console/traffic")
async def traffic(request: Request, minutes: int = 1):
    """Sixty buckets, including actions outside the first console page."""
    if minutes not in (1, 15, 60, 360):
        return error(422, "invalid_request")
    async with read_snapshot(request) as (db, p):
        at = await db.scalar(select(func.now()))
        stats = await db.execute(
            text("""
            SELECT floor(extract(epoch FROM (now()-created_at)) / CAST(:step AS int))::int AS age,
                   status, count(*) AS n
            FROM action_requests
            WHERE environment_id=:env AND created_at <= now()
                AND created_at > now() - make_interval(mins => CAST(:step AS integer))
            GROUP BY 1,2
            UNION ALL
            SELECT floor(extract(epoch FROM (now()-a.created_at)) / CAST(:step AS int))::int,
                   coalesce(r.status,'executing'),count(*)
            FROM stream_actions a LEFT JOIN stream_results r USING(id)
            WHERE a.environment_id=:env AND a.compact AND a.created_at<=now()
                AND a.created_at > now() - make_interval(mins => CAST(:step AS integer))
            GROUP BY 1,2
        """),
            {"step": minutes, "env": p.uid},
        )
        buckets = [[0, 0, 0, 0] for _ in range(60)]
        pending = 0
        category = {"succeeded": 0, "rejected": 1, "dlq": 2, "failed_fast": 2}
        for age, status, n in stats:
            buckets[59 - age][category.get(status, 3)] += n
            if status == "awaiting_approval":
                pending += n
        return {
            "environment_id": str(p.uid),
            "minutes": minutes,
            "at": utc(at),
            "buckets": buckets,
            "pending": pending,
        }


async def related_actions(db, uid, page, focus, include_open):
    """Include off-page reviews, unresolved failures and visible replay links."""
    scoped = select(ActionRequest).where(ActionRequest.environment_id == uid)
    known = {a.id for a in page}
    extra = {}
    if include_open:
        tasks = select(ApprovalTask.action_id).where(
            ApprovalTask.environment_id == uid, ApprovalTask.status == "pending"
        )
        letters = select(DeadLetterItem.action_id).where(
            DeadLetterItem.environment_id == uid, DeadLetterItem.resolved_at.is_(None)
        )
        for a in await db.scalars(scoped.where(ActionRequest.id.in_(tasks.union_all(letters)))):
            if a.id not in known:
                extra[a.id] = a
    if focus and focus not in known and focus not in extra:
        record = await db.scalar(scoped.where(ActionRequest.id == focus))
        if record:
            extra[record.id] = record
    visible = [*page, *extra.values()]
    parents = {a.replay_of for a in visible if a.replay_of}
    failed = {a.id for a in visible if a.status == "dlq"}
    if parents or failed:
        for a in await db.scalars(
            scoped.where(or_(ActionRequest.id.in_(parents), ActionRequest.replay_of.in_(failed)))
        ):
            if a.id not in known:
                extra[a.id] = a
    return sorted(extra.values(), key=lambda a: (a.created_at, a.id), reverse=True)


@router.get("/console")
async def console_snapshot(request: Request, cursor: UUID | None = None, focus: UUID | None = None):
    """Batch one console refresh so a burst of events consumes one read quota."""
    async with read_snapshot(request) as (db, p):
        query = select(ActionRequest).where(ActionRequest.environment_id == p.uid)
        last = None
        if cursor:
            last = await stream.cursor_row(db, p.uid, cursor)
            if not last:
                return error(404, "not_found")
            query = query.where(
                tuple_(ActionRequest.created_at, ActionRequest.id) < (last.created_at, last.id)
            )
        merged, next_cursor = await stream.mixed_page(db, p.uid, query, 250, last)
        page = [a for _, _, a, _ in merged if a]
        related = await related_actions(db, p.uid, page, focus, not cursor and bool(next_cursor))
        pinned = []
        if focus and all(focus != r[1] for r in merged):
            extra = await stream.read_one(db, p.uid, focus)
            if extra:
                pinned.append(stream.response(extra, console=True))
        ids = [a.id for a in (*page, *related)]

        def scoped(model):
            return select(model).where(model.environment_id == p.uid, model.action_id.in_(ids))

        attempts = defaultdict(list)
        for attempt in await db.scalars(
            scoped(ExecutionAttempt).order_by(ExecutionAttempt.attempt_number)
        ):
            attempts[attempt.action_id].append(attempt)
        history = defaultdict(list)
        for e in await db.scalars(
            scoped(AuditEvent)
            .where(AuditEvent.event_type == "action.changed")
            .order_by(AuditEvent.version)
        ):
            history[e.action_id].append({"status": e.summary["status"], "time": utc(e.occurred_at)})
        tasks = {t.action_id: task_view(t) for t in await db.scalars(scoped(ApprovalTask))}
        letters = {
            d.action_id: {"id": str(d.id), "reason": d.failure_reason, "count": d.replay_count}
            for d in await db.scalars(
                scoped(DeadLetterItem).where(DeadLetterItem.resolved_at.is_(None))
            )
        }

        def project(a):
            return snapshot(a, attempts[a.id]) | {
                "history": history[a.id],
                "approval": tasks.get(a.id),
                "letter": letters.get(a.id),
            }

        return {
            "role": p.role,
            "environment_id": str(p.uid),
            "expires_at": utc(p.expires),
            "policies": [policy_view(r) for r in await revisions(db, p.uid)],
            "circuit": await breaker(request.app.state.redis, p.uid, "read"),
            "next_cursor": next_cursor,
            "items": [
                project(a) if a else stream.response(event, console=True)
                for _, _, a, event in merged
            ],
            "related": [project(a) for a in related] + pinned,
        }


@router.get("/dlq")
async def dlq(request: Request):
    async with managed(request) as (db, p):
        items = await db.scalars(
            select(DeadLetterItem)
            .where(DeadLetterItem.environment_id == p.uid, DeadLetterItem.resolved_at.is_(None))
            .order_by(DeadLetterItem.created_at.desc())
        )
        return [
            {
                "id": str(r.id),
                "action_id": str(r.action_id),
                "failure_reason": r.failure_reason,
                "last_payload": r.last_payload,
                "replay_count": r.replay_count,
                "created_at": utc(r.created_at),
            }
            for r in items
        ]


@router.get("/metrics")
async def metrics(request: Request):
    async with managed(request) as (db, p):

        def count(model, *filters):
            return (
                select(func.count())
                .select_from(model)
                .where(model.environment_id == p.uid, *filters)
                .scalar_subquery()
            )

        row = (
            (
                await db.execute(
                    select(
                        count(ActionRequest).label("total_actions"),
                        count(
                            ApprovalTask,
                            ApprovalTask.status == "pending",
                            ApprovalTask.expires_at > func.now(),
                        ).label("pending_approvals"),
                        count(DeadLetterItem, DeadLetterItem.resolved_at.is_(None)).label(
                            "dlq_size"
                        ),
                        count(ActionRequest, ActionRequest.status == "outcome_unknown").label(
                            "outcome_unknown"
                        ),
                    )
                )
            )
            .mappings()
            .one()
        )
        totals = dict(row)
        compact = (
            await db.execute(
                text("""
        SELECT count(*), count(*) FILTER (WHERE r.status='outcome_unknown')
        FROM stream_actions a LEFT JOIN stream_results r USING(id)
        WHERE a.environment_id=:uid AND a.compact
        """),
                {"uid": p.uid},
            )
        ).one()
        totals["total_actions"] += compact[0]
        totals["outcome_unknown"] += compact[1]
        return totals


@router.get("/circuits")
async def circuits(request: Request):
    async with managed(request) as (_, p):
        return [await breaker(request.app.state.redis, p.uid, "read", host=h) for h in hosts(p)]


def hosts(principal):
    endpoint = configured()
    return [HOST, endpoint.host] if principal.role == "operator" and endpoint else [HOST]


@router.post("/circuits/{host}/reset")
async def reset(host: str, request: Request):
    async with managed(request) as (_, p):
        if host not in hosts(p):
            return error(404, "not_found")
        return await breaker(request.app.state.redis, p.uid, "reset", host=host)


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: int | None = Field(default=None, strict=True, gt=0, le=9_007_199_254_740_991)
    scenario: Literal[
        "success",
        "high_refund",
        "rate_limit",
        "unavailable",
        "timeout",
        "lost_response",
        "circuit_trip",
    ]


@router.post("/chaos/run-scenario", status_code=202)
async def run_scenario(
    request: Request,
    body: Scenario,
    idempotency_key: Annotated[str | None, Header(pattern=KEY)] = None,
):
    async with managed(request, visitor=True) as (db, p):
        agent = await db.scalar(
            select(Agent).where(
                Agent.environment_id == p.uid, Agent.is_active, Agent.key_ref == "internal:scenario"
            )
        )
        if not agent or CHAOS_ORIGIN not in agent.allowed_targets:
            return error(403, "target_forbidden")
        ids = []
        scenario = body.scenario
        count = 5 if scenario == "circuit_trip" else 1
        if idempotency_key and count > 1:
            return error(422, "invalid_request")
        for _ in range(count):
            payload = {
                "method": "POST",
                "target_url": CHAOS_ORIGIN + "/api/refunds",
                "headers": {},
                "body": {
                    "amount": body.amount or (150 if scenario == "high_refund" else 80),
                    "currency": "USD",
                },
                "idempotency_key": idempotency_key or str(uuid4()),
            }
            try:
                result = await submit(db, p.uid, agent.id, payload, scenario=scenario)
            except ValueError:
                return error(422, "invalid_request")
            if result.code:
                return error(result.status_code, result.code, result.action.id)
            ids.append(str(result.action.id))
        return {"action_ids": ids}
