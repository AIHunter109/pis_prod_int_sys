"""Live schedule-variance reads the latest successful APS run directly.

No DB: store modules are replaced with fakes that mirror the shapes returned
by store/aps_schedule.py. Snapshot freeze tests stay in test_consistency_wiring.py.
"""

import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.summaries import service as summary_service  # noqa: E402

UTC = timezone.utc


def ts(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 29, 2, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def task(operation_id="OP-1", work_order_id="WO-1", resource_id="P1-WND-01",
         start=None, end=None, qty=10, run_id=3):
    return {
        "run_id": run_id,
        "work_order_id": work_order_id,
        "operation_id": operation_id,
        "resource_id": resource_id,
        "planned_qty": qty,
        "scheduled_start_time": start or ts(0),
        "scheduled_end_time": end or ts(60),
    }


class FakeApsSchedule:
    def __init__(self, run=None, tasks=None, keys=None):
        self.run = run
        self.tasks = list(tasks or [])
        self.keys = keys
        self.last_fetch = None
        self.keys_called = False

    def fetch_current_schedule(self, db, **kwargs):
        self.last_fetch = kwargs
        return {"run": self.run, "tasks": list(self.tasks)}

    def fetch_latest_plan_keys(self, db):
        self.keys_called = True
        if self.keys is not None:
            return list(self.keys)
        return [
            {"work_order_id": t["work_order_id"], "operation_id": t["operation_id"]}
            for t in self.tasks
        ]


class FakeEvents:
    def __init__(self, rows):
        self.rows = list(rows)

    def select_events(self, db, scope_type=None, scope_id=None, until=None):
        return [
            r for r in self.rows
            if until is None or r["occurred_at"] <= until
        ]


class FakeCalendar:
    def known_shift_ids(self, db):
        return {"A", "B", "N"}

    def list_shifts(self, db):
        return [
            {"shift_id": "A", "name": "A", "days_of_week": [1, 2, 3, 4, 5, 6, 7],
             "start_time": time(6), "end_time": time(14), "active": True},
        ]


def event(event_type, occurred, *, operation_id="OP-1", work_order_id="WO-1",
          resource_id="P1-WND-01", payload=None):
    return {
        "event_id": f"{event_type}-{operation_id}-{occurred.isoformat()}",
        "event_type": event_type,
        "occurred_at": occurred,
        "work_order_id": work_order_id,
        "operation_id": operation_id,
        "resource_id": resource_id,
        "payload": payload or {},
        "window_start": None,
        "window_end": None,
    }


def wire(monkeypatch, *, aps, events=()):
    monkeypatch.setattr(summary_service, "aps_schedule_store", aps)
    monkeypatch.setattr(summary_service, "event_store", FakeEvents(events))
    monkeypatch.setattr(summary_service, "calendar_store", FakeCalendar())
    return object()


def full_run():
    return {
        "run_id": 3,
        "run_started_at": ts(-1),
        "run_completed_at": ts(0),
        "materials_present": True,
    }


def test_live_variance_uses_latest_aps_run_with_no_cached_baselines(monkeypatch):
    aps = FakeApsSchedule(run=full_run(), tasks=[task()])
    db = wire(monkeypatch, aps=aps)

    result = summary_service.build_summary(
        db, "WORK_ORDER", "WO-1", include_calendars=True
    )

    assert len(result["variance_rows"]) == 1
    row = result["variance_rows"][0]
    assert row["operation_id"] == "OP-1"
    assert row["planned_qty"] == 10.0
    assert row["status"] == "NOT_STARTED"
    assert result["aps_run_id"] == 3
    assert result["aps_as_of"] == "2026-12-29T02:00:00Z"
    assert result["caveats"] == []
    # latest-run keys are used for consistency coverage, not cached baselines
    assert aps.keys_called is True


def test_live_variance_delay_math_with_aware_plan_times(monkeypatch):
    aps = FakeApsSchedule(run=full_run(), tasks=[task()])
    events = [
        event("JOB_STARTED", ts(30)),
        event("JOB_COMPLETED", ts(75), payload={"good_qty": 9, "scrap_qty": 1}),
    ]
    db = wire(monkeypatch, aps=aps, events=events)

    result = summary_service.build_summary(
        db, "WORK_ORDER", "WO-1", include_calendars=True
    )
    row = result["variance_rows"][0]

    assert row["status"] == "COMPLETED"
    assert row["start_delay_mins"] == 30.0
    assert row["end_delay_mins"] == 15.0
    assert row["variance_qty"] == -1.0
    assert row["actual_good_qty"] == 9.0
    # aware plan timestamps serialize as explicit UTC ISO-8601
    assert row["planned_start"].startswith("2026-12-29T02:00:00")
    assert "+00:00" in row["planned_start"]


def test_live_variance_adds_caveats(monkeypatch):
    aps = FakeApsSchedule(run=full_run(), tasks=[task()])
    # no schedule task? materials_present False in shared materials; test via run
    aps.run["materials_present"] = False
    # calendars off
    result = summary_service.build_summary(
        db := wire(monkeypatch, aps=aps), "WORK_ORDER", "WO-1", include_calendars=False
    )
    joined = " ".join(result["caveats"]).lower()
    assert "include_calendars" in joined
    assert "aps.materials" in joined


def test_no_successful_run_returns_empty_plan_with_caveat(monkeypatch):
    aps = FakeApsSchedule(run=None, tasks=[], keys=[])
    db = wire(monkeypatch, aps=aps)

    result = summary_service.build_summary(
        db, "WORK_ORDER", "WO-1", include_calendars=True
    )

    assert result["variance_rows"] == []
    assert result["aps_run_id"] is None
    assert result["aps_as_of"] is None
    assert any("no successful aps" in c.lower() for c in result["caveats"])


def test_scope_and_explicit_window_forwarded_to_aps_store(monkeypatch):
    aps = FakeApsSchedule(run=full_run(), tasks=[task()])
    db = wire(monkeypatch, aps=aps)
    window_start, window_end = ts(0), ts(120)

    summary_service.build_summary(
        db, "WORK_ORDER", "WO-1", window_start, window_end,
        include_calendars=True,
    )

    sent = aps.last_fetch
    assert sent["work_order_id"] == "WO-1"
    assert sent["operation_id"] is None
    assert sent["resource_id"] is None
    assert sent["window_start"] == window_start
    assert sent["window_end"] == window_end


def test_effective_end_is_not_used_as_plan_window(monkeypatch):
    """Without an explicit window, future tasks must stay in the plan."""
    aps = FakeApsSchedule(run=full_run(), tasks=[task(start=ts(600), end=ts(660))])
    db = wire(monkeypatch, aps=aps)

    summary_service.build_summary(db, "WORK_ORDER", "WO-1", include_calendars=True)

    sent = aps.last_fetch
    assert sent["window_start"] is None
    assert sent["window_end"] is None
