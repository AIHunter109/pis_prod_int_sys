"""Pure tests for shared calendar resolution and shift validation."""

import sys
from datetime import date, datetime, time, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ingestion.service import unknown_shift_ids  # noqa: E402
from intelligence.calendar import latest_shift_window, shift_window_on  # noqa: E402

UTC = timezone.utc

SHIFTS = [
    {"shift_id": "A", "name": "A", "days_of_week": [1, 2, 3, 4, 5],
     "start_time": time(6), "end_time": time(14), "active": True},
    {"shift_id": "N", "name": "Night", "days_of_week": [1, 2, 3, 4, 5, 6, 7],
     "start_time": time(22), "end_time": time(6), "active": True},
]


def test_shift_window_normal():
    assert shift_window_on(SHIFTS, "A", date(2026, 12, 21)) == (
        datetime(2026, 12, 21, 6, tzinfo=UTC),
        datetime(2026, 12, 21, 14, tzinfo=UTC),
    )


def test_shift_window_overnight():
    assert shift_window_on(SHIFTS, "N", date(2026, 12, 21)) == (
        datetime(2026, 12, 21, 22, tzinfo=UTC),
        datetime(2026, 12, 22, 6, tzinfo=UTC),
    )


def test_shift_not_scheduled_that_day():
    assert shift_window_on(SHIFTS, "A", date(2026, 12, 20)) is None  # Sunday
    assert shift_window_on(SHIFTS, "Z", date(2026, 12, 21)) is None


def test_latest_shift_window_picks_most_recent_occurrence():
    now = datetime(2026, 12, 21, 15, tzinfo=UTC)
    assert latest_shift_window(SHIFTS, "A", now) == (
        datetime(2026, 12, 21, 6, tzinfo=UTC),
        datetime(2026, 12, 21, 14, tzinfo=UTC),
    )


def test_latest_shift_window_handles_overnight_shift():
    now = datetime(2026, 12, 22, 2, tzinfo=UTC)  # Tuesday 02:00, N started Monday 22:00
    assert latest_shift_window(SHIFTS, "N", now) == (
        datetime(2026, 12, 21, 22, tzinfo=UTC),
        datetime(2026, 12, 22, 6, tzinfo=UTC),
    )


def test_unknown_shift_ids():
    events = [{"shift_id": "A"}, {"shift_id": "Z"}, {}, {"shift_id": None}]
    assert unknown_shift_ids({"A", "B"}, events) == ["Z"]
