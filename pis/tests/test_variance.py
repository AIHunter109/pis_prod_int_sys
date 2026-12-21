"""Pure-math tests for the PIS variance / OEE-reference / downtime analytics.

No database required: the analytics functions take plain dicts.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.variance import (  # noqa: E402
    compute_variance,
    extract_oee_reference,
    top_downtime_reasons,
)

UTC = timezone.utc


def ts(minutes: int) -> datetime:
    return datetime(2026, 12, 17, 6, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def baseline(operation_id="OP-10", work_order_id="WO-1", planned_qty=100,
             start=0, end=60, resource_id="LINE-1"):
    return {
        "work_order_id": work_order_id,
        "operation_id": operation_id,
        "resource_id": resource_id,
        "planned_qty": planned_qty,
        "planned_start": ts(start),
        "planned_end": ts(end),
    }


def event(event_type, occurred, *, operation_id=None, work_order_id=None,
          resource_id=None, payload=None):
    return {
        "event_type": event_type,
        "occurred_at": occurred,
        "operation_id": operation_id,
        "work_order_id": work_order_id,
        "resource_id": resource_id,
        "payload": payload or {},
    }


class TestComputeVariance:
    def test_not_started_job_has_no_variance(self):
        rows = compute_variance([baseline()], [])
        assert len(rows) == 1
        row = rows[0]
        assert row["status"] == "NOT_STARTED"
        assert row["start_delay_mins"] is None
        assert row["end_delay_mins"] is None
        # A not-yet-started job is the plan, not a shortfall.
        assert row["variance_qty"] is None

    def test_late_start_and_short_completed_job(self):
        baselines = [baseline(planned_qty=100)]
        events = [
            event("JOB_STARTED", ts(30), operation_id="OP-10"),
            event("JOB_COMPLETED", ts(90), operation_id="OP-10",
                  payload={"good_qty": 80, "scrap_qty": 5}),
        ]
        row = compute_variance(baselines, events)[0]
        assert row["status"] == "COMPLETED"
        assert row["start_delay_mins"] == 30.0   # started 30 min late
        assert row["end_delay_mins"] == 30.0     # ended 30 min late
        assert row["actual_good_qty"] == 80.0
        assert row["actual_scrap_qty"] == 5.0
        assert row["variance_qty"] == -20.0      # 20 short of plan

    def test_early_completion_is_negative_delay(self):
        events = [
            event("JOB_STARTED", ts(-10), operation_id="OP-10"),
            event("JOB_COMPLETED", ts(40), operation_id="OP-10",
                  payload={"good_qty": 100}),
        ]
        row = compute_variance([baseline()], events)[0]
        assert row["start_delay_mins"] == -10.0
        assert row["end_delay_mins"] == -20.0

    def test_in_progress_job_counts_good_qty_so_far(self):
        events = [
            event("JOB_STARTED", ts(0), operation_id="OP-10"),
            event("JOB_COMPLETED", ts(50), operation_id="OP-10",
                  payload={"good_qty": 40}),
        ]
        row = compute_variance([baseline()], events)[0]
        assert row["status"] == "COMPLETED"
        # Completed events always mean completion, even mid-window.

    def test_started_without_completion_is_in_progress(self):
        events = [event("JOB_STARTED", ts(5), operation_id="OP-10")]
        row = compute_variance([baseline()], events)[0]
        assert row["status"] == "IN_PROGRESS"
        assert row["end_delay_mins"] is None
        assert row["variance_qty"] == -100.0  # started but nothing good yet

    def test_matching_falls_back_to_work_order(self):
        baselines = [baseline(operation_id=None)]
        events = [event("JOB_STARTED", ts(0), work_order_id="WO-1")]
        row = compute_variance(baselines, events)[0]
        assert row["status"] == "IN_PROGRESS"

    def test_multiple_completions_sum_quantities(self):
        events = [
            event("JOB_STARTED", ts(0), operation_id="OP-10"),
            event("JOB_COMPLETED", ts(30), operation_id="OP-10",
                  payload={"good_qty": 60, "scrap_qty": 2}),
            event("JOB_COMPLETED", ts(55), operation_id="OP-10",
                  payload={"good_qty": 40, "scrap_qty": 3}),
        ]
        row = compute_variance([baseline(planned_qty=100)], events)[0]
        assert row["actual_good_qty"] == 100.0
        assert row["actual_scrap_qty"] == 5.0
        assert row["variance_qty"] == 0.0

    def test_events_for_unknown_operations_are_ignored(self):
        events = [event("JOB_STARTED", ts(0), operation_id="OP-999")]
        rows = compute_variance([baseline()], events)
        assert len(rows) == 1
        assert rows[0]["status"] == "NOT_STARTED"


class TestExtractOeeReference:
    def test_latest_report_per_resource_wins(self):
        events = [
            event("OEE_REPORTED", ts(0), resource_id="LINE-1",
                  payload={"oee_pct": 70.0, "availability": 0.9,
                           "performance": 0.85, "quality": 0.92,
                           "calculated_at": ts(0).isoformat(), "is_frozen": False}),
            event("OEE_REPORTED", ts(60), resource_id="LINE-1",
                  payload={"oee_pct": 82.5, "availability": 0.95,
                           "performance": 0.9, "quality": 0.96,
                           "calculated_at": ts(60).isoformat(), "is_frozen": True}),
        ]
        refs = extract_oee_reference(events)
        assert len(refs) == 1
        assert refs[0]["mes_oee_pct"] == 82.5
        assert refs[0]["is_frozen"] is True
        assert refs[0]["availability"] == 0.95

    def test_non_oee_events_ignored(self):
        events = [event("JOB_STARTED", ts(0), resource_id="LINE-1")]
        assert extract_oee_reference(events) == []

    def test_resource_filter(self):
        events = [
            event("OEE_REPORTED", ts(0), resource_id="LINE-1", payload={"oee_pct": 70.0}),
            event("OEE_REPORTED", ts(0), resource_id="LINE-2", payload={"oee_pct": 60.0}),
        ]
        refs = extract_oee_reference(events, resource_id="LINE-2")
        assert [r["resource_id"] for r in refs] == ["LINE-2"]

    def test_older_report_never_overwrites_newer(self):
        events = [
            event("OEE_REPORTED", ts(60), resource_id="LINE-1", payload={"oee_pct": 82.5}),
            event("OEE_REPORTED", ts(0), resource_id="LINE-1", payload={"oee_pct": 70.0}),
        ]
        refs = extract_oee_reference(events)
        assert refs[0]["mes_oee_pct"] == 82.5

    def test_none_oee_is_preserved_as_none(self):
        events = [event("OEE_REPORTED", ts(0), resource_id="LINE-1",
                        payload={"oee_pct": None, "availability": None})]
        refs = extract_oee_reference(events)
        assert refs[0]["mes_oee_pct"] is None
        assert refs[0]["availability"] is None


class TestTopDowntimeReasons:
    def test_pareto_ranking_and_shares(self):
        events = [
            event("DOWNTIME_LOGGED", ts(0), payload={"reason": "BREAKDOWN", "duration_s": 300}),
            event("DOWNTIME_LOGGED", ts(10), payload={"reason": "MATERIAL", "duration_s": 100}),
            event("DOWNTIME_LOGGED", ts(20), payload={"reason": "BREAKDOWN", "duration_s": 200}),
            event("JOB_STARTED", ts(30)),  # not downtime
        ]
        reasons = top_downtime_reasons(events)
        assert [r["reason"] for r in reasons] == ["BREAKDOWN", "MATERIAL"]
        assert reasons[0]["total_s"] == 500.0
        assert reasons[0]["share_pct"] == pytest.approx(83.3, abs=0.1)  # 500/600
        assert sum(r["share_pct"] for r in reasons) == pytest.approx(100.0, abs=0.2)

    def test_limit(self):
        events = [
            event("DOWNTIME_LOGGED", ts(i), payload={"reason": f"R{i}", "duration_s": i + 1})
            for i in range(5)
        ]
        assert len(top_downtime_reasons(events, limit=2)) == 2

    def test_missing_duration_counts_as_zero(self):
        events = [event("DOWNTIME_LOGGED", ts(0), payload={"reason": "X"})]
        reasons = top_downtime_reasons(events)
        assert reasons[0]["total_s"] == 0.0