"""Pure tests for closed-shift detection and calendar API normalization."""

import sys
from datetime import datetime, time, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from intelligence.calendar import closed_shifts  # noqa: E402
from shift_close import normalize_shifts  # noqa: E402

UTC = timezone.utc

SHIFTS = [
    {"shift_id": "A", "name": "A", "days_of_week": [1, 2, 3, 4, 5],
     "start_time": time(6), "end_time": time(14), "active": True},
    {"shift_id": "N", "name": "Night", "days_of_week": [1, 2, 3, 4, 5, 6, 7],
     "start_time": time(22), "end_time": time(6), "active": True},
]


def dt(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_weekday_shift_close_inclusive_boundaries():
    rows = closed_shifts(SHIFTS, dt(2026, 12, 21, 13, 30), dt(2026, 12, 21, 14, 5))
    assert rows == [{
        "shift_id": "A",
        "window_start": dt(2026, 12, 21, 6),
        "window_end": dt(2026, 12, 21, 14),
    }]
    assert closed_shifts(SHIFTS, dt(2026, 12, 21, 14), dt(2026, 12, 21, 14, 5)) == rows
    assert closed_shifts(SHIFTS, dt(2026, 12, 21, 14, 1), dt(2026, 12, 21, 15)) == []


def test_overnight_shift_close_attributed_to_start_day():
    rows = closed_shifts(SHIFTS, dt(2026, 12, 22, 5, 55), dt(2026, 12, 22, 6, 5))
    assert rows == [{
        "shift_id": "N",
        "window_start": dt(2026, 12, 21, 22),
        "window_end": dt(2026, 12, 22, 6),
    }]


def test_weekend_skips_weekday_shift():
    weekday_only = [SHIFTS[0]]
    assert closed_shifts(weekday_only, dt(2026, 12, 26), dt(2026, 12, 26, 23, 59)) == []


def test_inactive_shift_ignored():
    inactive = [{**SHIFTS[0], "active": False}]
    assert closed_shifts(inactive, dt(2026, 12, 21), dt(2026, 12, 21, 23, 59)) == []


def test_naive_timestamps_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        closed_shifts(SHIFTS, datetime(2026, 12, 21, 6), dt(2026, 12, 21, 14))


def test_until_before_since_is_empty():
    assert closed_shifts(SHIFTS, dt(2026, 12, 21, 14), dt(2026, 12, 21, 13)) == []


def test_normalize_shifts_parses_api_rows():
    rows = normalize_shifts([{
        "shift_id": "A", "name": "A", "days_of_week": [1, 2, 3, 4, 5],
        "start_time": "06:00:00", "end_time": "14:00:00", "active": True,
    }])
    assert rows == [{
        "shift_id": "A", "name": "A", "days_of_week": [1, 2, 3, 4, 5],
        "start_time": time(6), "end_time": time(14), "active": True,
    }]
