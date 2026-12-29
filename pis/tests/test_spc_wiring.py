"""SPC grouping + wiring tests: flags reach live summaries and new snapshots.

Pure — the store layer is replaced with small fakes, so no database is needed.
"""

import json
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.snapshots import service as snapshot_service  # noqa: E402
from intelligence.spc import (  # noqa: E402
    SPC_TREND_UP,
    SPC_TWO_OF_THREE_HIGH,
    evaluate_events,
)
from intelligence.summaries import service as summary_service  # noqa: E402

UTC = timezone.utc


def ts(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 17, 6, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def oee_event(value, occurred=None, *, event_id="EV-1", resource_id="LINE-1"):
    return {
        "event_id": event_id,
        "event_type": "OEE_REPORTED",
        "occurred_at": occurred or ts(),
        "operation_id": None,
        "work_order_id": None,
        "resource_id": resource_id,
        "shift_id": None,
        "payload": {"oee_pct": value},
    }


def rising_series(resource_id="LINE-1", *, prefix="EV", count=6):
    return [
        oee_event(60 + 5 * i, ts(i), event_id=f"{prefix}-{i}", resource_id=resource_id)
        for i in range(count)
    ]


def zone_trigger_series():
    return [
        oee_event(value, ts(i), event_id=f"ZONE-{i}")
        for i, value in enumerate([0] * 9 + [10, 10])
    ]


class FakeBaselines:
    def __init__(self, rows):
        self.rows = list(rows)

    def select(self, db, scope_type=None, scope_id=None, window_start=None, window_end=None):
        return list(self.rows)

    def select_keys(self, db):
        return [
            {"work_order_id": r.get("work_order_id"), "operation_id": r.get("operation_id")}
            for r in self.rows
        ]

    def capture(self, db):
        return 0


class FakeApsSchedule:
    def fetch_current_schedule(self, db, **kwargs):
        return {"run": None, "tasks": []}

    def fetch_latest_plan_keys(self, db):
        return []


class FakeEvents:
    def __init__(self, rows):
        self.rows = list(rows)
        self.last_until = None

    def select_events(self, db, scope_type=None, scope_id=None, until=None):
        self.last_until = until
        return [r for r in self.rows if until is None or r["occurred_at"] <= until]


class FakeCalendar:
    def __init__(self, shifts):
        self.shifts = list(shifts)

    def list_shifts(self, db):
        return list(self.shifts)

    def known_shift_ids(self, db):
        return {s["shift_id"] for s in self.shifts if s.get("active", True)}


def wire(monkeypatch, *, events, stored=None):
    baselines = FakeBaselines([])
    fake_events = FakeEvents(events)
    shifts = FakeCalendar([{
        "shift_id": "A", "name": "A", "days_of_week": [1, 2, 3, 4, 5],
        "start_time": time(6), "end_time": time(14), "active": True,
    }])
    monkeypatch.setattr(summary_service, "aps_schedule_store", FakeApsSchedule())
    monkeypatch.setattr(summary_service, "event_store", fake_events)
    monkeypatch.setattr(summary_service, "calendar_store", shifts)
    monkeypatch.setattr(snapshot_service, "baseline_store", baselines)
    monkeypatch.setattr(snapshot_service, "event_store", fake_events)
    monkeypatch.setattr(snapshot_service, "calendar_store", shifts)
    if stored is not None:
        def upsert(db, row):
            stored[row["snapshot_key"]] = row
            return row

        monkeypatch.setattr(snapshot_service.snapshot_store, "upsert", upsert)
    return fake_events


def test_evaluate_events_groups_by_resource():
    events = rising_series("LINE-1", prefix="A") + rising_series("LINE-2", prefix="B")
    result = evaluate_events(events, trend_length=6, run_length=None)
    assert [flag["code"] for flag in result["flags"]] == [SPC_TREND_UP, SPC_TREND_UP]
    assert [s["resource_id"] for s in result["series"]] == ["LINE-1", "LINE-2"]
    assert all(s["flag_count"] == 1 for s in result["series"])


def test_evaluate_events_series_summary_carries_limits():
    result = evaluate_events(rising_series())
    assert len(result["series"]) == 1
    entry = result["series"][0]
    assert entry["metric"] == "oee_pct"
    assert entry["n"] == 6
    assert entry["center"] == 72.5
    assert entry["sigma"] > 0
    assert entry["ucl"] > entry["center"] > entry["lcl"]
    assert entry["k"] == 3.0
    assert entry["flag_count"] == 1


def test_evaluate_events_single_point_has_no_limits():
    result = evaluate_events([oee_event(80)])
    entry = result["series"][0]
    assert entry["n"] == 1
    assert entry["center"] is None
    assert entry["ucl"] is None
    assert entry["lcl"] is None
    assert result["flags"] == []


def test_summary_surfaces_spc_flags_and_series(monkeypatch):
    wire(monkeypatch, events=rising_series())
    summary = summary_service.build_summary(None, "RESOURCE", "LINE-1")
    assert summary["is_frozen"] is False
    assert summary["spc_flag_count"] == 1
    assert summary["spc_flags"][0]["code"] == SPC_TREND_UP
    assert summary["spc_series"][0]["n"] == 6


def test_summary_surfaces_zone_rule_flags_with_default_policy(monkeypatch):
    wire(monkeypatch, events=zone_trigger_series())
    summary = summary_service.build_summary(None, "RESOURCE", "LINE-1")
    assert SPC_TWO_OF_THREE_HIGH in [flag["code"] for flag in summary["spc_flags"]]
    assert summary["spc_flag_count"] == len(summary["spc_flags"])


def test_clean_summary_has_no_spc_flags(monkeypatch):
    events = [
        oee_event(v, ts(i), event_id=f"EV-{i}")
        for i, v in enumerate([80, 81, 80, 81, 80])
    ]
    wire(monkeypatch, events=events)
    summary = summary_service.build_summary(None, "RESOURCE", "LINE-1")
    assert summary["spc_flags"] == []
    assert summary["spc_flag_count"] == 0


def test_snapshot_stores_spc_block_in_summary_data(monkeypatch):
    stored = {}
    wire(monkeypatch, events=rising_series(), stored=stored)
    snapshot = snapshot_service.freeze_snapshot(None, "RESOURCE", "LINE-1", ts(0), ts(60))
    data = json.loads(stored[snapshot["snapshot_key"]]["summary_data"])
    assert data["spc_flag_count"] == 1
    assert data["spc_flags"][0]["code"] == SPC_TREND_UP
    assert data["spc_series"][0]["resource_id"] == "LINE-1"


def test_snapshot_stores_zone_rule_flags_with_default_policy(monkeypatch):
    stored = {}
    wire(monkeypatch, events=zone_trigger_series(), stored=stored)
    snapshot = snapshot_service.freeze_snapshot(None, "RESOURCE", "LINE-1", ts(0), ts(60))
    data = json.loads(stored[snapshot["snapshot_key"]]["summary_data"])
    assert SPC_TWO_OF_THREE_HIGH in [flag["code"] for flag in data["spc_flags"]]
    assert data["spc_flag_count"] == len(data["spc_flags"])


def test_snapshot_spc_ignores_events_after_window_end(monkeypatch):
    stored = {}
    events = rising_series(count=5) + [oee_event(85, ts(10), event_id="EV-5")]
    wire(monkeypatch, events=events, stored=stored)
    snapshot = snapshot_service.freeze_snapshot(None, "RESOURCE", "LINE-1", ts(0), ts(5))
    data = json.loads(stored[snapshot["snapshot_key"]]["summary_data"])
    assert data["spc_series"][0]["n"] == 5
    assert data["spc_flags"] == []


def test_refreezing_is_byte_identical_with_spc(monkeypatch):
    stored = {}
    wire(monkeypatch, events=rising_series(), stored=stored)
    first = snapshot_service.freeze_snapshot(None, "RESOURCE", "LINE-1", ts(0), ts(60))
    first_data = stored[first["snapshot_key"]]["summary_data"]
    second = snapshot_service.freeze_snapshot(None, "RESOURCE", "LINE-1", ts(0), ts(60))
    second_data = stored[second["snapshot_key"]]["summary_data"]
    assert first_data == second_data
