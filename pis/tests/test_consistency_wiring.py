"""Wiring tests: consistency flags reach live summaries and new snapshots.

Pure — the store layer is replaced with small fakes, so no database is needed.
Flags are computed without wall-clock input (no staleness judgement here), so
re-freezing the same window is byte-identical.
"""

import json
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.snapshots import service as snapshot_service  # noqa: E402
from intelligence.summaries import service as summary_service  # noqa: E402

UTC = timezone.utc


def ts(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 17, 6, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def event(event_type="JOB_COMPLETED", occurred=None, *, event_id="EV-1",
          operation_id="OP-10", work_order_id="WO-1", resource_id="LINE-1",
          shift_id="A", payload=None):
    return {
        "event_id": event_id,
        "event_type": event_type,
        "occurred_at": occurred or ts(),
        "operation_id": operation_id,
        "work_order_id": work_order_id,
        "resource_id": resource_id,
        "shift_id": shift_id,
        "payload": payload or {},
        "window_start": None,
        "window_end": None,
    }


def baseline(operation_id="OP-10", work_order_id="WO-1"):
    return {
        "operation_id": operation_id,
        "work_order_id": work_order_id,
        "resource_id": "LINE-1",
        "planned_qty": 100,
        "planned_start": ts(0),
        "planned_end": ts(60),
        "aps_run_id": "RUN-1",
        "captured_at": ts(0),
    }


def shift(shift_id="A", active=True):
    return {
        "shift_id": shift_id,
        "name": shift_id,
        "days_of_week": [1, 2, 3, 4, 5],
        "start_time": time(6),
        "end_time": time(14),
        "active": active,
    }


class FakeBaselines:
    """Used by snapshot freeze tests (cached baseline store, unchanged)."""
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


class FakeEvents:
    def __init__(self, rows):
        self.rows = list(rows)
        self.last_until = None

    def select_events(self, db, scope_type=None, scope_id=None, until=None):
        self.last_until = until
        return [
            row for row in self.rows
            if until is None or row["occurred_at"] <= until
        ]


class FakeCalendar:
    def __init__(self, shifts):
        self.shifts = list(shifts)

    def list_shifts(self, db):
        return list(self.shifts)

    def known_shift_ids(self, db):
        return {row["shift_id"] for row in self.shifts if row.get("active", True)}


class FakeApsSchedule:
    """Live plan source for summary tests: latest APS run shaped like store/aps_schedule."""
    def __init__(self, rows):
        self.rows = list(rows)
        self.last_fetch = None

    def fetch_current_schedule(self, db, **kwargs):
        self.last_fetch = kwargs
        return {
            "run": {
                "run_id": 3,
                "run_started_at": ts(0),
                "run_completed_at": ts(0),
                "materials_present": True,
            },
            "tasks": [
                {
                    "run_id": 3,
                    "work_order_id": row.get("work_order_id"),
                    "operation_id": row.get("operation_id"),
                    "resource_id": row.get("resource_id"),
                    "planned_qty": row.get("planned_qty"),
                    "scheduled_start_time": row.get("planned_start"),
                    "scheduled_end_time": row.get("planned_end"),
                }
                for row in self.rows
            ],
        }

    def fetch_latest_plan_keys(self, db):
        return [
            {"work_order_id": r.get("work_order_id"), "operation_id": r.get("operation_id")}
            for r in self.rows
        ]


def wire_summary(monkeypatch, *, events, baselines, shifts):
    fake_events = FakeEvents(events)
    monkeypatch.setattr(summary_service, "aps_schedule_store", FakeApsSchedule(baselines))
    monkeypatch.setattr(summary_service, "event_store", fake_events)
    monkeypatch.setattr(summary_service, "calendar_store", FakeCalendar(shifts))
    return fake_events


def wire_snapshot(monkeypatch, *, events, baselines, shifts, stored):
    fake_events = FakeEvents(events)
    monkeypatch.setattr(snapshot_service, "baseline_store", FakeBaselines(baselines))
    monkeypatch.setattr(snapshot_service, "event_store", fake_events)
    monkeypatch.setattr(snapshot_service, "calendar_store", FakeCalendar(shifts))

    def upsert(db, row):
        stored[row["snapshot_key"]] = row
        return row

    monkeypatch.setattr(snapshot_service.snapshot_store, "upsert", upsert)
    return fake_events


def test_summary_surfaces_consistency_flags(monkeypatch):
    events = [event(payload={"good_qty": -3})]
    wire_summary(monkeypatch, events=events, baselines=[baseline()], shifts=[shift()])

    summary = summary_service.build_summary(None, "OPERATION", "OP-10")
    assert summary["is_frozen"] is False
    assert summary["consistency_flag_count"] == 1
    assert summary["consistency_flags"][0]["code"] == "NEGATIVE_QUANTITY"


def test_clean_summary_has_empty_flags(monkeypatch):
    events = [event(payload={"good_qty": 10, "scrap_qty": 0})]
    wire_summary(monkeypatch, events=events, baselines=[baseline()], shifts=[shift()])

    summary = summary_service.build_summary(None, "OPERATION", "OP-10")
    assert summary["consistency_flags"] == []
    assert summary["consistency_flag_count"] == 0


def test_summary_flags_include_unknown_shift(monkeypatch):
    events = [event(shift_id="Z", payload={"good_qty": 1})]
    wire_summary(monkeypatch, events=events, baselines=[baseline()], shifts=[shift()])

    summary = summary_service.build_summary(None, "OPERATION", "OP-10")
    assert [f["code"] for f in summary["consistency_flags"]] == ["UNKNOWN_SHIFT"]


def test_snapshot_stores_flags_in_summary_data(monkeypatch):
    stored = {}
    events = [event(operation_id="OP-X", payload={"good_qty": 1})]
    wire_snapshot(monkeypatch, events=events, baselines=[baseline()],
                  shifts=[shift()], stored=stored)

    snapshot = snapshot_service.freeze_snapshot(None, "OPERATION", "OP-X", ts(0), ts(60))
    data = json.loads(stored[snapshot["snapshot_key"]]["summary_data"])
    assert [f["code"] for f in data["consistency_flags"]] == ["UNKNOWN_OPERATION"]
    assert data["consistency_flag_count"] == 1


def test_snapshot_flags_ignore_events_after_window_end(monkeypatch):
    stored = {}
    events = [
        event(event_id="INSIDE", occurred=ts(30), payload={"good_qty": -1}),
        event(event_id="LATE", occurred=ts(90), payload={"good_qty": -5}),
    ]
    fake_events = wire_snapshot(monkeypatch, events=events, baselines=[baseline()],
                                shifts=[shift()], stored=stored)

    snapshot = snapshot_service.freeze_snapshot(None, "OPERATION", "OP-10", ts(0), ts(60))
    data = json.loads(stored[snapshot["snapshot_key"]]["summary_data"])
    assert fake_events.last_until == ts(60)
    assert [f["event_id"] for f in data["consistency_flags"]] == ["INSIDE"]


def test_refreezing_same_window_is_byte_identical(monkeypatch):
    stored = {}
    events = [event(payload={"good_qty": -1})]
    wire_snapshot(monkeypatch, events=events, baselines=[baseline()],
                  shifts=[shift()], stored=stored)

    first = snapshot_service.freeze_snapshot(None, "OPERATION", "OP-10", ts(0), ts(60))
    first_data = stored[first["snapshot_key"]]["summary_data"]

    second = snapshot_service.freeze_snapshot(None, "OPERATION", "OP-10", ts(0), ts(60))
    second_data = stored[second["snapshot_key"]]["summary_data"]
    assert first_data == second_data
