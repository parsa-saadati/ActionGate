"""Adapters for trusted, authenticated principals. Never take scope from client JSON."""

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.limits import consume
from app.core.security import AgentIdentity, Destination, authorize_target, verify_execute
from app.models import ActionRequest


class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__("rate_limited")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Scope:
    environment_id: UUID
    agent_id: UUID | None = None

    def management(self):
        if self.agent_id is not None:
            raise PermissionError("forbidden")
        return self.environment_id

    async def get_action(self, db: AsyncSession, action_id: UUID) -> ActionRequest:
        query = select(ActionRequest).where(
            ActionRequest.environment_id == self.environment_id, ActionRequest.id == action_id
        )
        if self.agent_id is not None:
            query = query.where(ActionRequest.agent_id == self.agent_id)
        action = await db.scalar(query)
        if action is None:
            raise LookupError("not_found")
        return action


async def check_submission(
    agent: AgentIdentity,
    headers: Mapping[str, str],
    raw: bytes,
    redis: Redis,
    *,
    environment_rpm: int,
    sandbox: bool,
) -> tuple[dict, Destination]:
    request = verify_execute(agent, headers, raw)
    retry = await consume(
        redis, agent.environment_id, environment_rpm, agent.agent_id, agent.max_rpm
    )
    if retry:
        raise RateLimited(retry)
    destination = await authorize_target(agent, request["target_url"], sandbox=sandbox)
    return request, destination
