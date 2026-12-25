# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "jsonschema[format]==4.25.0",
#   "openapi-spec-validator==0.7.2",
#   "PyYAML==6.0.2",
#   "rfc8785==0.1.4",
# ]
# ///
"""Offline contract checks. No application, database, network calls or live secrets."""

import hashlib
import hmac
import json
import unittest
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import rfc8785
import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from openapi_spec_validator import validate

ROOT = Path(__file__).resolve().parent
SPEC = yaml.safe_load((ROOT / "openapi.yaml").read_text(encoding="utf-8"))
SCHEMAS = SPEC["components"]["schemas"]
OPS = {
    op["operationId"]: op
    for path in SPEC["paths"].values()
    for op in path.values()
    if isinstance(op, dict) and "operationId" in op
}


def fixture(name):
    return json.loads((ROOT / "fixtures" / f"{name}.json").read_text(encoding="utf-8"))


DATA = fixture("scenarios")
CASES = {s["name"]: s for s in DATA["scenarios"]}
SESSIONS = {s["environment_id"]: s for s in DATA["sessions"]}
VALIDATOR = Draft202012Validator(SPEC, format_checker=FormatChecker())


def check(schema, data):
    if isinstance(schema, str):
        schema = SCHEMAS[schema]
    VALIDATOR.evolve(schema=schema).validate(data)


def resolve(node):
    if "$ref" in node:
        section, name = node["$ref"].split("/")[-2:]
        return SPEC["components"][section][name]
    return node


def json_schema(node):
    return resolve(node)["content"]["application/json"]["schema"]


def check_trace(case):
    """Check links between a stored snapshot, the queue and the committed event log."""
    action = case["action"]
    env = case["environment_id"]
    session = SESSIONS[env]
    trace = case["events"]
    request = case["request"]
    receipt = case["receipt"]
    check("Execute", request)
    check("Action", action)
    check("TargetCapability", case["capability"])
    check(
        json_schema(OPS["execute"]["responses"][str(receipt["status"])]),
        receipt["body"],
    )
    assert request == action["request"]
    assert (
        request["target_url"]
        == case["capability"]["origin"] + case["capability"]["path"]
    )
    assert request["method"] == case["capability"]["method"]
    assert action["action_id"] == receipt["body"]["action_id"]
    assert trace[0]["occurred_at"] == action["created_at"]
    assert (
        trace[0]["status"]
        == {
            "ALLOW": "queued",
            "DENY": "rejected",
            "REQUIRE_APPROVAL": "awaiting_approval",
        }[action["policy_decision"]]
    )
    if receipt["status"] == 202:
        assert receipt["body"]["status"] == trace[0]["status"]
    else:
        assert receipt["status"] == 403 and trace[0]["status"] == "rejected"
    for idx, event in enumerate(trace):
        check("Event", event)
        assert event["action_id"] == action["action_id"] and event["version"] == idx + 1
        if idx:
            prev = trace[idx - 1]
            assert event["status"] in SCHEMAS["Status"]["x-transitions"][prev["status"]]
            assert event["occurred_at"] >= prev["occurred_at"]
    assert action["version"] == len(trace) and action["status"] == trace[-1]["status"]
    if "completed_at" in action:
        assert action["completed_at"] == trace[-1]["occurred_at"]

    if action["policy_decision"] == "REQUIRE_APPROVAL":
        review = case["approval"]
        check("Approval", review)
        assert review["action_id"] == action["action_id"]
        if review["status"] == "expired":
            assert trace[1]["occurred_at"] >= review["expires_at"]
        else:
            assert (
                review["decided_at"] == trace[1]["occurred_at"] < review["expires_at"]
            )
        assert (
            trace[1]["status"]
            == {"approved": "queued", "expired": "expired", "rejected": "rejected"}[
                review["status"]
            ]
        )
    if action["status"] == "dlq":
        check("DeadLetter", case["dead_letter"])
        assert case["dead_letter"]["action_id"] == action["action_id"]
    else:
        assert "dead_letter" not in case

    queued = [e for e in trace if e["status"] == "queued"]
    executing = [e for e in trace if e["status"] == "executing"]
    for i, (job, ready, start, attempt) in enumerate(
        zip(case["work_items"], queued, executing, action["attempts"], strict=True)
    ):
        check("WorkItem", job)
        assert job["environment_id"] == env and job["action_id"] == action["action_id"]
        assert job["queued_version"] == ready["version"] == start["version"] - 1
        assert job["attempt_number"] == attempt["attempt_number"] == i + 1
        assert (
            ready["occurred_at"]
            <= job["not_before"]
            <= attempt["started_at"]
            < session["expires_at"]
        )
        assert start["occurred_at"] == attempt["started_at"]
        if i:
            prior = action["attempts"][i - 1]
            assert prior["next_retry_at"] == job["not_before"]
            if prior["outcome"] == "uncertain":
                capability = case["capability"]
                assert capability["supports_idempotency"]
                age = datetime.fromisoformat(
                    attempt["started_at"]
                ) - datetime.fromisoformat(action["attempts"][0]["started_at"])
                assert age.total_seconds() < capability["retention_seconds"]
    if action["attempts"] and action["attempts"][-1]["outcome"] == "uncertain":
        assert action["status"] == "outcome_unknown"


class ContractTests(unittest.TestCase):
    def test_openapi(self):
        validate(SPEC)
        self.assertEqual(len(OPS), 20)
        states = SCHEMAS["Status"]
        self.assertEqual(set(states["enum"]), set(states["x-transitions"]))
        for targets in states["x-transitions"].values():
            self.assertLessEqual(set(targets), set(states["enum"]))
        for name, schema in SCHEMAS.items():
            with self.subTest(schema=name):
                Draft202012Validator.check_schema(schema)
        codes = [
            code
            for group in SCHEMAS["Error"]["x-http-status"].values()
            for code in group
        ]
        self.assertCountEqual(codes, SCHEMAS["Error"]["properties"]["code"]["enum"])

    def test_authentication_boundaries(self):
        agent = {"Agent": [], "Timestamp": [], "Signature": []}
        operator = {"Operator": []}
        self.assertEqual(SPEC["security"], [operator])
        for name, op in OPS.items():
            expected = {
                "createSandbox": [],
                "execute": [agent],
                "getAction": [agent, operator],
            }.get(name, [operator])
            self.assertEqual(op.get("security", SPEC["security"]), expected, name)

    def test_http_examples_cover_every_json_operation(self):
        rows = fixture("exchanges")
        self.assertEqual({row["op"] for row in rows}, set(OPS) - {"streamActions"})
        for row in rows:
            with self.subTest(operation=row["op"], status=row["status"]):
                op = OPS[row["op"]]
                if "requestBody" in op:
                    req = row.get("request")
                    if req is None and "scenario" in row:
                        req = CASES[row["scenario"]]["request"]
                    if req is not None or resolve(op["requestBody"]).get("required"):
                        check(json_schema(op["requestBody"]), req)
                responses = op["responses"]
                response = resolve(
                    responses.get(str(row["status"]), responses["default"])
                )
                if row["status"] == 204:
                    self.assertNotIn("body", row)
                else:
                    check(json_schema(response), row["body"])
                if row["status"] >= 400:
                    codes = SCHEMAS["Error"]["x-http-status"][str(row["status"])]
                    self.assertIn(row["body"]["code"], codes)
                for key, rule in response.get("headers", {}).items():
                    if rule.get("required"):
                        self.assertIn(key, row["response_headers"])
                for key, value in row.get("response_headers", {}).items():
                    schema = response["headers"][key]["schema"]
                    check(
                        schema, int(value) if schema.get("type") == "integer" else value
                    )

    def test_idempotency_examples(self):
        for row in fixture("exchanges"):
            if row["op"] != "execute":
                continue
            case = CASES[row["scenario"]]
            req = row.get("request", case["request"])
            headers = row.get(
                "request_headers", {"Idempotency-Key": req["idempotency_key"]}
            )
            self.assertEqual(
                headers.get("Idempotency-Key") != req["idempotency_key"],
                row["status"] == 422,
            )
            if row["status"] == 409:
                self.assertEqual(row["body"]["action_id"], case["action"]["action_id"])
                self.assertEqual(
                    req["idempotency_key"], case["request"]["idempotency_key"]
                )
                self.assertEqual(
                    rfc8785.dumps(req) != rfc8785.dumps(case["request"]),
                    row["body"]["code"] == "payload_mismatch",
                )
            if row["status"] == 200:
                self.assertEqual(row["body"], case["action"])
                self.assertEqual(
                    row["response_headers"]["X-ActionGate-Deduplicated"], "true"
                )

    def test_worker_and_action_history(self):
        check("PolicyInput", DATA["policy"])
        self.assertEqual(len(CASES), len(DATA["scenarios"]))
        for session in SESSIONS.values():
            check("Session", session)
        for name, case in CASES.items():
            with self.subTest(name=name):
                check_trace(case)
        events = [e for c in CASES.values() for e in c["events"]]
        self.assertEqual(len(events), len({e["event_id"] for e in events}))
        self.assertEqual({e["status"] for e in events}, set(SCHEMAS["Status"]["enum"]))

    def test_two_sessions_same_key(self):
        a, b = CASES["approved"], CASES["expired"]
        self.assertEqual(a["request"], b["request"])
        self.assertNotEqual(a["environment_id"], b["environment_id"])
        self.assertNotEqual(a["approval"]["id"], b["approval"]["id"])
        self.assertNotEqual(a["action"]["action_id"], b["action"]["action_id"])
        self.assertEqual(len(a["work_items"]), 1)
        self.assertEqual(b["work_items"], [])
        denied = next(row for row in fixture("exchanges") if row["status"] == 404)
        self.assertEqual(denied["caller_environment"], b["environment_id"])
        self.assertEqual(denied["requested_id"], a["action"]["action_id"])

    def test_replay_is_a_new_action(self):
        old, new = CASES["dead_letter"], CASES["edited_replay"]
        self.assertEqual(
            new["replay_request"]["dead_letter_id"], old["dead_letter"]["id"]
        )
        self.assertEqual(new["action"]["replay_of"], old["action"]["action_id"])
        self.assertEqual(old["environment_id"], new["environment_id"])
        self.assertNotEqual(
            old["request"]["idempotency_key"], new["request"]["idempotency_key"]
        )
        self.assertEqual(new["replay_request"]["body"], new["request"]["body"])
        self.assertEqual(new["receipt"]["body"]["status"], "awaiting_approval")

    def test_signing_vectors_and_canonical_payload(self):
        v = fixture("signing")
        raw = v["raw_body"]
        self.assertEqual(json.loads(raw), CASES["approved"]["request"])
        for message, key in [
            (raw, "execute_signature"),
            ("GET." + v["get_path"], "get_signature"),
        ]:
            signed = (v["timestamp"] + "." + message).encode()
            self.assertEqual(
                hmac.digest(v["test_secret"].encode(), signed, "sha256").hex(), v[key]
            )
        canonical = rfc8785.dumps({"headers": {}, **json.loads(raw)})
        self.assertEqual(canonical.decode(), v["canonical_request"])
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), v["payload_sha256"])

    def test_invalid_shapes(self):
        case = CASES["approved"]
        for method in ["POST", "PUT", "PATCH", "DELETE"]:
            with self.assertRaises(ValidationError):
                check(
                    "Execute",
                    {
                        "target_url": case["request"]["target_url"],
                        "method": method,
                        "body": {},
                    },
                )
        for schema, invalid in [
            ("Execute", {**case["request"], "environment_id": case["environment_id"]}),
            ("Execute", {**case["request"], "supports_idempotency": True}),
            ("Event", {**case["events"][0], "body": {}}),
            ("Receipt", {**case["receipt"]["body"], "status": "succeeded"}),
            ("Action", {**case["action"], "status": "outcome_unknown"}),
            (
                "PolicyInput",
                {
                    k: v
                    for k, v in DATA["policy"].items()
                    if k != "approval_ttl_minutes"
                },
            ),
            ("TargetCapability", {**case["capability"], "supports_idempotency": True}),
        ]:
            with self.subTest(schema=schema), self.assertRaises(ValidationError):
                check(schema, invalid)

    def test_reject_cross_environment_job_and_unsafe_retries(self):
        case = deepcopy(CASES["approved"])
        case["work_items"][0]["environment_id"] = CASES["expired"]["environment_id"]
        with self.assertRaises(AssertionError):
            check_trace(case)
        for capability in (
            CASES["unconfirmed"]["capability"],
            {**CASES["retry_with_key"]["capability"], "retention_seconds": 4},
        ):
            case = deepcopy(CASES["retry_with_key"])
            case["capability"] = capability
            with self.assertRaises(AssertionError):
                check_trace(case)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so contract assertions are enabled.")
    unittest.main(verbosity=2)
