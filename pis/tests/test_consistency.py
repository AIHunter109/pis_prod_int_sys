"""Pure tests for the PIS data-consistency rule engine (no database)."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.consistency import (  # noqa: E402
    EVENT_OUTSIDE_WINDOW,
    INVALID_QUANTITY,
    NEGATIVE_QUANTITY,
    OEE_COMPONENT_OUT_OF_RANGE,
    OEE_OUT_OF_RANGE,
    STALE_EVENT,
    UNKNOWN_OPERATION,
    UNKNOWN_SHIFT,
    UNKNOWN_WORK_ORDER,
    check_events,
)

UTC = timezone.utc


def ts(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 17, 6, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def event(event_type="JOB_COMPLETED", occurred=None, *, event_id="EV-1",
          operation_id="OP-10", work_order_id="WO-1", resource_id="LINE-1",
          shift_id="A", payload=None, window_start=None, window_end=None):
    return {
        "event_id": event_id,
        "event_type": event_type,
        "occurred_at": occurred or ts(),
        "operation_id": operation_id,
        "work_order_id": work_order_id,
        "resource_id": resource_id,
        "shift_id": shift_id,
        "payload": payload or {},
        "window_start": window_start,
        "window_end": window_end,
    }


def baseline(operation_id="OP-10", work_order_id="WO-1"):
    return {"operation_id": operation_id, "work_order_id": work_order_id}


def codes(flags):
    return [flag["code"] for flag in flags]


def test_clean_completed_event_has_no_flags():
    flags = check_events(
        [event(payload={"good_qty": 10, "scrap_qty": 0})],
        baselines=[baseline()],
        known_shift_ids={"A"},
    )
    assert flags == []


def test_negative_good_qty_is_an_error():
    flags = check_events([event(payload={"good_qty": -1})])
    assert codes(flags) == [NEGATIVE_QUANTITY]
    assert flags[0]["severity"] == "ERROR"
    assert flags[0]["event_id"] == "EV-1"
    assert flags[0]["scope_type"] == "OPERATION"
    assert flags[0]["scope_id"] == "OP-10"


def test_negative_scrap_qty_is_an_error():
    assert codes(check_events([event(payload={"scrap_qty": -2})])) == [NEGATIVE_QUANTITY]


def test_non_numeric_quantity_is_an_error():
    for bad in ("ten", True, float("nan"), float("inf")):
        assert codes(check_events([event(payload={"good_qty": bad})])) == [INVALID_QUANTITY]


def test_absent_quantity_is_not_a_flag():
    assert check_events([event(payload={})]) == []
    assert check_events([event(payload={"good_qty": None})]) == []


def test_oee_out_of_range():
    assert codes(check_events([event("OEE_REPORTED", payload={"oee_pct": 101})])) == [OEE_OUT_OF_RANGE]
    assert codes(check_events([event("OEE_REPORTED", payload={"oee_pct": -0.1})])) == [OEE_OUT_OF_RANGE]
    assert codes(check_events([event("OEE_REPORTED", payload={"oee_pct": "n/a"})])) == [OEE_OUT_OF_RANGE]


def test_oee_boundaries_are_valid():
    assert check_events([event("OEE_REPORTED", payload={"oee_pct": 0})]) == []
    assert check_events([event("OEE_REPORTED", payload={"oee_pct": 100})]) == []


def test_oee_component_out_of_range():
    flags = check_events([event("OEE_REPORTED", payload={
        "availability": 1.2, "performance": 0.9, "quality": 0.95,
    })])
    assert codes(flags) == [OEE_COMPONENT_OUT_OF_RANGE]
    assert "availability" in flags[0]["message"]


def test_occurred_outside_declared_window():
    ev = event(occurred=ts(120), window_start=ts(0), window_end=ts(60))
    assert codes(check_events([ev])) == [EVENT_OUTSIDE_WINDOW]


def test_occurred_inside_declared_window():
    ev = event(occurred=ts(30), window_start=ts(0), window_end=ts(60))
    assert check_events([ev]) == []


def test_stale_event_needs_a_reference_now():
    ev = event(occurred=ts(0))
    assert check_events([ev]) == []  # no now -> no staleness judgement
    flags = check_events([ev], now=ts(24 * 60), max_event_age=timedelta(hours=1))
    assert codes(flags) == [STALE_EVENT]


def test_recent_event_is_not_stale():
    ev = event(occurred=ts(0))
    assert check_events([ev], now=ts(10), max_event_age=timedelta(hours=1)) == []


def test_unknown_operation_against_baselines():
    flags = check_events([event(operation_id="OP-X")], baselines=[baseline()])
    assert codes(flags) == [UNKNOWN_OPERATION]
    assert flags[0]["scope_id"] == "OP-X"


def test_known_operation_and_work_order_pass():
    assert check_events([event()], baselines=[baseline()]) == []


def test_unknown_work_order_when_operation_absent():
    flags = check_events(
        [event(operation_id=None, work_order_id="WO-X")], baselines=[baseline()]
    )
    assert codes(flags) == [UNKNOWN_WORK_ORDER]


def test_empty_baselines_flag_every_execution_event():
    assert codes(check_events([event()], baselines=[])) == [UNKNOWN_OPERATION]


def test_baselines_none_skips_coverage_checks():
    assert check_events([event(operation_id="OP-X")], baselines=None) == []


def test_coverage_only_checked_for_execution_events():
    flags = check_events(
        [event("OEE_REPORTED", operation_id="OP-X", payload={})], baselines=[]
    )
    assert flags == []


def test_unknown_shift():
    flags = check_events([event(shift_id="Z")], known_shift_ids={"A", "B", "N"})
    assert codes(flags) == [UNKNOWN_SHIFT]


def test_flags_are_deterministic_and_shaped():
    events = [
        event(payload={"good_qty": -1}, event_id="EV-B"),
        event(payload={"scrap_qty": -1}, event_id="EV-A"),
    ]
    flags = check_events(events)
    assert [f["event_id"] for f in flags] == ["EV-A", "EV-B"]
    assert set(flags[0]) == {
        "code", "severity", "event_id", "scope_type", "scope_id", "message",
    }
