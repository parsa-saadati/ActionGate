"""Deterministic policy evaluation. No database or outbound calls."""

import fnmatch
import json
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.security import Execute, _unique
from app.core.webhook import configured
from app.engine.idempotency import Decision, Effect


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Condition(Strict):
    field: str = Field(pattern=r"^body(\.[A-Za-z0-9_-]+)+$")
    op: Literal["eq", "ne", "gt", "gte", "lt", "lte"]
    value: str | float | int | bool | None

    def matches(self, body: dict) -> bool:
        actual = body
        for part in self.field.split(".")[1:]:
            if not isinstance(actual, dict) or part not in actual:
                raise ValueError(f"Missing field {self.field}")
            actual = actual[part]
        expected = self.value
        numeric = type(actual) in (int, float) and type(expected) in (int, float)
        if not numeric and (type(actual) is not type(expected) or self.op not in ("eq", "ne")):
            raise ValueError(f"Invalid type for {self.field}")
        if self.op == "eq":
            return actual == expected
        if self.op == "ne":
            return actual != expected
        if self.op == "gt":
            return actual > expected
        if self.op == "gte":
            return actual >= expected
        if self.op == "lt":
            return actual < expected
        return actual <= expected


class Match(Strict):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    target_pattern: str = Field(min_length=1)
    conditions: list[Condition]

    def accepts(self, req: Execute) -> bool:
        # Only '*' is special in the contract.
        pattern = self.target_pattern.replace("[", "[[]").replace("?", "[?]")
        if self.method != req.method or not fnmatch.fnmatchcase(req.target_url, pattern):
            return False
        # Validate all referenced fields even if an earlier predicate is false.
        results = [c.matches(req.body) for c in self.conditions]
        return all(results)


class Rule(Strict):
    name: str = Field(min_length=1)
    priority: int = Field(ge=0)
    match: Match
    effect: Effect
    is_active: bool = True
    approval_ttl_minutes: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_ttl(self):
        if self.approval_ttl_minutes is None and (
            self.effect == "REQUIRE_APPROVAL" or "approval_ttl_minutes" in self.model_fields_set
        ):
            raise ValueError("Invalid approval TTL")
        if self.approval_ttl_minutes:
            try:
                datetime.now(UTC) + timedelta(minutes=self.approval_ttl_minutes)
            except OverflowError as exc:
                raise ValueError("Approval deadline is outside the supported range") from exc
        return self


class RuleLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep=deep))


def parse_rule(source: str, *, format: Literal["yaml", "json"] = "yaml") -> Rule:
    obj = (
        json.loads(source, object_pairs_hook=_unique)
        if format == "json"
        else yaml.load(source, Loader=RuleLoader)
    )
    return Rule.model_validate(obj)


class PolicyEngine:
    def __init__(self, revisions: list[tuple[UUID, int, Rule]]):
        latest = {}
        for uid, version, rule in revisions:
            if version < 1:
                raise ValueError("Invalid revision")
            if uid not in latest or version > latest[uid][0]:
                latest[uid] = (version, rule)
        self.rules = sorted(
            [(uid, v, r) for uid, (v, r) in latest.items() if r.is_active],
            key=lambda row: (row[2].priority, row[0]),
        )

    def evaluate(self, request: dict) -> Decision:
        req = Execute.model_validate(request)

        endpoint = configured()
        webhook = endpoint and req.target_url == endpoint.url
        for uid, version, rule in self.rules:
            if webhook and rule.match.target_pattern != endpoint.url and rule.effect != "DENY":
                continue
            if rule.match.accepts(req):
                return Decision(rule.effect, uid, version, rule.approval_ttl_minutes)
        return Decision("DENY" if webhook or req.method == "DELETE" else "ALLOW")

    def dry_run(self, request: dict) -> dict:
        decision = self.evaluate(request)
        result = {"effect": decision.effect}
        if decision.policy_id:
            result["matched_policy_id"] = str(decision.policy_id)
        if decision.effect == "REQUIRE_APPROVAL":
            result["approval_ttl_minutes"] = decision.approval_ttl_minutes
        return result
