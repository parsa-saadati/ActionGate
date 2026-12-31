"""Legacy failure recordings must never be promoted to release evidence."""

import json
from pathlib import Path

import pytest

from scripts.release_check import audit, rate_summary

ARCHIVE = Path(__file__).resolve().parents[2] / "docs/performance/step-1/results"


def recording(filename):
    return json.loads((ARCHIVE / filename).read_text(encoding="utf-8"))


def test_one_good_minute_does_not_qualify_as_a_repeated_pass():
    good = {"rate": 1000, "qualified": True, "seconds": 60, "stage": "full"}
    assert rate_summary([good, {**good, "seconds": 12}]) == ([1000], [])
    assert rate_summary([good, {**good, "qualified": False}]) == ([1000], [])
    assert rate_summary([good, {**good, "stage": "split"}]) == ([1000], [])
    assert rate_summary([good, good]) == ([1000], [1000])


def test_audited_overload_is_still_a_capacity_failure():
    data = recording("s1-2-full4.json")[0]
    row = audit(data, 0)
    assert row["schedule_ok"] and row["safety_ok"]
    assert not row["qualified"] and row["http_503"] == 45732
    data["within_budget"] = True
    with pytest.raises(ValueError, match="flags"):
        audit(data, 0)


def test_successful_effect_does_not_override_a_failed_commit():
    earlier, data = recording("s1-1-view1.json")
    row = audit(data, earlier["final"]["stored"])
    assert row["effects"] == row["http_202"]
    assert not row["safety_ok"] and row["unconfirmed"] == 38
    with pytest.raises(ValueError, match="history"):
        audit(data, 0)


def test_deadlock_and_lost_console_feed_are_safety_failures():
    data = recording("s1-2-view1.json")[0]
    assert audit(data, 0)["safety_ok"]
    data["deadlocks"] = 1
    assert not audit(data, 0)["safety_ok"]
    data["deadlocks"] = 0
    data["console"]["frames_at_stop"] = [0]
    assert not audit(data, 0)["safety_ok"]


def test_audit_detects_timing_and_durability_changes():
    data = recording("s1-2-full4.json")[0]
    data["durability"]["fsync"] = "off"
    data["commits"]["succeeded"]["in_window"] += 1
    with pytest.raises(ValueError, match="durability, deadline"):
        audit(data, 0)
