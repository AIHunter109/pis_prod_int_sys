"""Tests for the deterministic APS current-schedule facade (no DB required)."""

import sys
from datetime import datetime, time, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from intelligence import schedule as schedule_mod  # noqa: E402
from store import aps_schedule  # noqa: E402

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Store query-shape tests
# ---------------------------------------------------------------------------


class FakeCursor:
    """Cursor that records every execute() and serves scripted results."""

    def __init__(self, run=None, tasks=None):
        self.run = run
        self.tasks = tasks or []
        self.executes = []

    def execute(self, sql, params=None):
        self.executes.append((sql, params))

    def fetchone(self):
        return self.run

    def fetchall(self):
        return self.tasks


class FakeDb:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        cur = self.cur

        class _Ctx:
            def __enter__(self):
                return cur

            def __exit__(self, *args):
                return False

        return _Ctx()


def test_fetch_latest_plan_keys_uses_same_latest_run_rule():
    cur = FakeCursor(
        run={"run_id": 3},
        tasks=[{"work_order_id": "WO-1", "operation_id": "OP-1"}],
    )
    db = FakeDb(cur)

    keys = aps_schedule.fetch_latest_plan_keys(db)

    assert len(cur.executes) == 2
    assert cur.executes[0] == (aps_schedule.LATEST_RUN_SQL, None)

    keys_sql, keys_params = cur.executes[1]
    assert "FROM aps.scheduled_tasks st" in keys_sql
    assert keys_params == [3]
    assert keys == [{"work_order_id": "WO-1", "operation_id": "OP-1"}]


def test_latest_run_sql_uses_task_insert_recency_not_start_date_or_id():
    sql = aps_schedule.LATEST_RUN_SQL
    assert "r.run_status = 'Success'" in sql
    assert "JOIN aps.scheduled_tasks st ON st.run_id = r.id" in sql
    assert "ORDER BY max(st.created_at) DESC NULLS LAST, r.id DESC" in sql
    assert "ORDER BY r.started_at" not in sql
    assert "ORDER BY r.id" not in sql


def test_fetch_current_schedule_forwards_all_filters():
    run = {
        "run_id": 3,
        "run_started_at": datetime(2026, 12, 29, 1, 33, 12),
        "run_completed_at": datetime(2026, 12, 29, 1, 33, 13),
        "tasks_created_at": datetime(2026, 12, 29, 1, 33, 12),
        "materials_present": False,
    }
    cur = FakeCursor(run=run, tasks=[])
    db = FakeDb(cur)
    start = datetime(2026, 12, 29, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)

    result = aps_schedule.fetch_current_schedule(
        db,
        work_order_id="MFG-WO-2026-00001",
        operation_id="MFG-WO-2026-00001-1",
        resource_id="P1-WND-01",
        window_start=start,
        window_end=end,
    )

    assert result["run"]["run_id"] == 3
    assert result["tasks"] == []
    assert len(cur.executes) == 2
    assert cur.executes[0] == (aps_schedule.LATEST_RUN_SQL, None)

    tasks_sql, tasks_params = cur.executes[1]
    assert "o.work_order_id = %s" in tasks_sql
    assert "o.id = %s" in tasks_sql
    assert "o.assigned_resource_id = %s" in tasks_sql
    assert "st.scheduled_end_time > %s" in tasks_sql
    assert "st.scheduled_start_time < %s" in tasks_sql
    assert tasks_params == [
        3,
        "MFG-WO-2026-00001",
        "MFG-WO-2026-00001-1",
        "P1-WND-01",
        start,
        end,
    ]


def test_fetch_current_schedule_without_filters_only_scopes_run():
    run = {"run_id": 3, "run_started_at": None, "run_completed_at": None,
           "materials_present": True}
    cur = FakeCursor(run=run, tasks=[])
    db = FakeDb(cur)

    aps_schedule.fetch_current_schedule(db)

    tasks_sql, tasks_params = cur.executes[1]
    assert tasks_params == [3]
    assert "st.run_id = %s" in tasks_sql
    assert "o.work_order_id = %s" not in tasks_sql


def test_fetch_current_schedule_returns_no_run_when_no_success():
    cur = FakeCursor(run=None)
    db = FakeDb(cur)
    assert aps_schedule.fetch_current_schedule(db) == {"run": None, "tasks": []}
    assert len(cur.executes) == 1


# ---------------------------------------------------------------------------
# Intelligence builder tests
# ---------------------------------------------------------------------------


RUN = {
    "run_id": 3,
    "run_started_at": datetime(2026, 12, 29, 1, 33, 12, 731558),
    "run_completed_at": datetime(2026, 12, 29, 1, 33, 12, 972928),
    "tasks_created_at": datetime(2026, 12, 29, 1, 33, 12, 911088),
    "materials_present": False,
}

TASK = {
    "run_id": 3,
    "work_order_id": "MFG-WO-2026-00006",
    "operation_id": "MFG-WO-2026-00006-1",
    "resource_id": "P1-WND-01",
    "resource_name": "P1-WND-01",
    "sequence_number": 1,
    "duration_minutes": 390,
    "planned_qty": 65,
    "scheduled_start_time": datetime(2026, 12, 29, 1, 33, 12, 750881),
    "scheduled_end_time": datetime(2026, 12, 29, 8, 3, 12, 750881),
    "status": "Scheduled",
}


def test_builder_maps_fields_and_emits_caveats(monkeypatch):
    tasks = [
        TASK,
        {**TASK, "operation_id": "MFG-WO-2026-00006-2", "resource_id": None},
    ]
    monkeypatch.setattr(
        schedule_mod.aps_schedule_store,
        "fetch_current_schedule",
        lambda db, **kwargs: {"run": RUN, "tasks": tasks},
    )
    now = datetime(2026, 12, 29, 2, 0, tzinfo=UTC)

    body = schedule_mod.build_current_schedule(
        object(), include_calendars=False, now=now
    )

    assert body["is_frozen"] is False
    assert body["run_id"] == 3
    assert body["calculated_at"] == "2026-12-29T02:00:00Z"
    assert body["as_of"] == "2026-12-29T01:33:12Z"
    assert body["run_started_at"] == "2026-12-29T01:33:12Z"
    assert body["run_completed_at"] == "2026-12-29T01:33:12Z"
    assert body["count"] == 2
    assert body["tasks"][0] == {
        "work_order_id": "MFG-WO-2026-00006",
        "operation_id": "MFG-WO-2026-00006-1",
        "resource_id": "P1-WND-01",
        "resource_name": "P1-WND-01",
        "sequence_number": 1,
        "duration_minutes": 390,
        "scheduled_start": "2026-12-29T01:33:12Z",
        "scheduled_end": "2026-12-29T08:03:12Z",
        "planned_qty": 65,
        "status": "Scheduled",
    }
    assert any("INCLUDE_CALENDARS" in c for c in body["caveats"])
    assert any("aps.materials is empty" in c for c in body["caveats"])
    assert any("no assigned resource" in c for c in body["caveats"])


def test_builder_no_caveats_when_calendars_on_and_materials_present(monkeypatch):
    run = {**RUN, "materials_present": True}
    monkeypatch.setattr(
        schedule_mod.aps_schedule_store,
        "fetch_current_schedule",
        lambda db, **kwargs: {"run": run, "tasks": [TASK]},
    )
    body = schedule_mod.build_current_schedule(
        object(), include_calendars=True, now=datetime(2026, 12, 29, 2, 0, tzinfo=UTC)
    )
    assert body["caveats"] == []


def test_builder_no_successful_run(monkeypatch):
    monkeypatch.setattr(
        schedule_mod.aps_schedule_store,
        "fetch_current_schedule",
        lambda db, **kwargs: {"run": None, "tasks": []},
    )
    body = schedule_mod.build_current_schedule(
        object(), now=datetime(2026, 12, 29, 2, 0, tzinfo=UTC)
    )
    assert body["run_id"] is None
    assert body["as_of"] is None
    assert body["count"] == 0
    assert body["tasks"] == []
    assert body["caveats"] == [
        "No successful APS scheduling run with tasks found."
    ]


SHIFTS = [
    {
        "shift_id": "N",
        "name": "Night shift",
        "days_of_week": [1, 2, 3, 4, 5, 6, 7],
        "start_time": time(22, 0),
        "end_time": time(6, 0),
        "active": True,
    },
]


def test_builder_unknown_shift_raises(monkeypatch):
    monkeypatch.setattr(
        schedule_mod.calendar_store, "list_shifts", lambda db: SHIFTS
    )
    with pytest.raises(ValueError, match="unknown shift_id 'Z'"):
        schedule_mod.build_current_schedule(object(), shift_id="Z")


def test_builder_shift_filter_uses_latest_shift_window(monkeypatch):
    monkeypatch.setattr(
        schedule_mod.calendar_store, "list_shifts", lambda db: SHIFTS
    )
    captured = {}

    def fake_fetch(db, **kwargs):
        captured.update(kwargs)
        return {"run": None, "tasks": []}

    monkeypatch.setattr(
        schedule_mod.aps_schedule_store, "fetch_current_schedule", fake_fetch
    )
    now = datetime(2026, 12, 29, 2, 0, tzinfo=UTC)

    body = schedule_mod.build_current_schedule(
        object(), shift_id="N", now=now
    )

    assert captured["window_start"] == datetime(2026, 12, 28, 22, 0, tzinfo=UTC)
    assert captured["window_end"] == datetime(2026, 12, 29, 6, 0, tzinfo=UTC)
    assert body["shift_id"] == "N"
    assert body["window_start"] == "2026-12-28T22:00:00Z"
    assert body["window_end"] == "2026-12-29T06:00:00Z"


# ---------------------------------------------------------------------------
# API route tests
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    main.app.dependency_overrides[main.get_database] = lambda: object()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(pis_api_token="", include_calendars=False),
    )
    try:
        yield TestClient(main.app)
    finally:
        main.app.dependency_overrides.clear()
        monkeypatch.undo()


def test_current_schedule_endpoint_forwards_filters(client, monkeypatch):
    captured = {}

    def fake_build(db, **kwargs):
        captured.update(kwargs)
        return {"run_id": 3, "count": 0, "tasks": [], "caveats": []}

    monkeypatch.setattr(main, "build_current_schedule", fake_build)

    resp = client.get(
        "/api/v1/schedule/current",
        params={
            "work_order_id": "MFG-WO-2026-00001",
            "resource_id": "P1-WND-01",
            "shift_id": "N",
        },
    )

    assert resp.status_code == 200
    assert resp.json()["run_id"] == 3
    assert captured["work_order_id"] == "MFG-WO-2026-00001"
    assert captured["resource_id"] == "P1-WND-01"
    assert captured["shift_id"] == "N"
    assert captured["operation_id"] is None
    assert captured["include_calendars"] is False


def test_current_schedule_endpoint_passes_include_calendars(client, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        main,
        "get_settings",
        lambda: SimpleNamespace(pis_api_token="", include_calendars=True),
    )

    def fake_build(db, **kwargs):
        captured.update(kwargs)
        return {"run_id": 3, "count": 0, "tasks": [], "caveats": []}

    monkeypatch.setattr(main, "build_current_schedule", fake_build)

    resp = client.get("/api/v1/schedule/current")

    assert resp.status_code == 200
    assert captured["include_calendars"] is True


def test_current_schedule_endpoint_unknown_shift_returns_400(client, monkeypatch):
    def fake_build(db, **kwargs):
        raise ValueError("unknown shift_id 'Z' (known: N)")

    monkeypatch.setattr(main, "build_current_schedule", fake_build)

    resp = client.get("/api/v1/schedule/current", params={"shift_id": "Z"})

    assert resp.status_code == 400
    assert "unknown shift_id" in resp.json()["detail"]
