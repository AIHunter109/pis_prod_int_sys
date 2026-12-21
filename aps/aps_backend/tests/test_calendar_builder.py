"""Unit tests for CalendarBuilder blackout derivation.

Covers the data rules agreed for the opt-in calendar policy:
weekday/weekend shifts, midnight-crossing splits, holiday closures,
global-vs-resource shift precedence, 24/7 fallback, and horizon clipping.
"""

import os
import sys
from datetime import date, datetime, time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from classes.CalendarBuilder import CalendarBuilder

MON = 1
TUE = 2
WED = 3
THU = 4
FRI = 5
WEEKDAYS = (MON, TUE, WED, THU, FRI)


def shift(resource_id, day_of_week, start, end):
    return {
        "resource_id": resource_id,
        "day_of_week": day_of_week,
        "start_time": time(*divmod(start, 60)),
        "end_time": time(*divmod(end, 60)),
    }


def weekday_shifts(resource_id=None, days=WEEKDAYS, start=480, end=1020):
    return [shift(resource_id, d, start, end) for d in days]


def test_weekday_shifts_produce_night_and_weekend_blackouts():
    # Monday 00:00 anchor, 2-day horizon, Mon+Tue 08:00-17:00.
    builder = CalendarBuilder(horizon_minutes=2 * 1440, anchor=datetime(2026, 12, 21))
    result = builder.build_blackouts(weekday_shifts(), [], ["r1"])

    # Working: [480,1020) and [1920,2460); blackouts are the complements.
    assert result["r1"] == [(0, 480), (1020, 1920), (2460, 2880)]


def test_anchor_within_day_shifts_blackout_alignment():
    # Monday 06:00 anchor: Monday 08:00 is 120 min into the timeline,
    # 17:00 is 660 min in; Tuesday's block starts at 1440-360+480 = 1560.
    builder = CalendarBuilder(
        horizon_minutes=2 * 1440, anchor=datetime(2026, 12, 21, 6, 0)
    )
    result = builder.build_blackouts(weekday_shifts(), [], ["r1"])

    assert result["r1"] == [(0, 120), (660, 1560), (2100, 2880)]


def test_midnight_crossing_shift_is_split_across_days():
    # Monday 22:00 -> Tuesday 06:00 shift, anchored Monday 00:00.
    builder = CalendarBuilder(horizon_minutes=2 * 1440, anchor=datetime(2026, 12, 21))
    result = builder.build_blackouts([shift(None, MON, 1320, 360)], [], ["r1"])

    # Working: Mon [1320,1440) + Tue carry [1440,1800) -> merged [1320,1800).
    assert result["r1"] == [(0, 1320), (1800, 2880)]


def test_holiday_erases_shift_day_for_all_resources():
    holiday = {"holiday_date": date(2026, 12, 22)}  # Tuesday
    builder = CalendarBuilder(horizon_minutes=2 * 1440, anchor=datetime(2026, 12, 21))
    result = builder.build_blackouts(weekday_shifts(), [holiday], ["r1"])

    # Only Monday works: [480,1020); everything else is blackout.
    assert result["r1"] == [(0, 480), (1020, 2880)]


def test_resource_shifts_override_global_shifts():
    global_rows = weekday_shifts(resource_id=None, days=(MON,), start=360, end=1080)
    own_rows = [shift("r-own", MON, 600, 720)]
    builder = CalendarBuilder(horizon_minutes=1440, anchor=datetime(2026, 12, 21))
    result = builder.build_blackouts(global_rows + own_rows, [], ["r-own", "r-global"])

    # r-own works only 10:00-12:00 (its own rows override the global 06-18).
    assert result["r-own"] == [(0, 600), (720, 1440)]
    # r-global inherits the global 06:00-18:00 shift.
    assert result["r-global"] == [(0, 360), (1080, 1440)]


def test_resource_without_any_shifts_falls_back_to_247():
    rows = weekday_shifts(resource_id="r-a", days=(MON,))
    builder = CalendarBuilder(horizon_minutes=1440, anchor=datetime(2026, 12, 21))
    result = builder.build_blackouts(rows, [], ["r-a", "r-b"])

    # r-b has neither own nor global rows -> no calendar -> 24/7.
    assert "r-b" not in result
    # r-a works Monday 08:00-17:00 only.
    assert result["r-a"] == [(0, 480), (1020, 1440)]


def test_horizon_end_is_clipped_to_last_working_minute():
    # Horizon ends Saturday 00:00; last working block is Friday 08:00-17:00.
    builder = CalendarBuilder(
        horizon_minutes=5 * 1440, anchor=datetime(2026, 12, 21)
    )  # Mon 00:00 -> Sat 00:00
    result = builder.build_blackouts(weekday_shifts(days=WEEKDAYS), [], ["r1"])

    assert result["r1"][-1] == (4 * 1440 + 1020, 5 * 1440)


def test_full_closure_yields_single_all_day_blackout():
    holiday = {"holiday_date": date(2026, 12, 21)}
    builder = CalendarBuilder(horizon_minutes=1440, anchor=datetime(2026, 12, 21))
    result = builder.build_blackouts(weekday_shifts(), [holiday], ["r1"])

    assert result["r1"] == [(0, 1440)]


def calendar_shift(shift_id, days, start, end, active=True):
    return {
        "shift_id": shift_id,
        "name": f"Shift {shift_id}",
        "days_of_week": list(days),
        "start_time": time(*divmod(start, 60)),
        "end_time": time(*divmod(end, 60)),
        "active": active,
    }


def test_factory_calendar_applies_to_every_resource():
    rows = [calendar_shift("A", WEEKDAYS, 480, 1020)]
    result = CalendarBuilder(2 * 1440, datetime(2026, 12, 21)).build_factory_blackouts(
        rows, [], [], ["r1", "r2"]
    )
    assert result["r1"] == [(0, 480), (1020, 1920), (2460, 2880)]
    assert result["r2"] == result["r1"]


def test_factory_calendar_break_splits_working_time():
    rows = [calendar_shift("A", (MON,), 360, 840)]  # 06:00-14:00
    breaks = [{"shift_id": "A", "start_time": time(9), "end_time": time(9, 15)}]
    result = CalendarBuilder(1440, datetime(2026, 12, 21)).build_factory_blackouts(
        rows, breaks, [], ["r1"]
    )
    assert result["r1"] == [(0, 360), (540, 555), (840, 1440)]


def test_factory_calendar_overnight_shift():
    rows = [calendar_shift("N", (MON,), 1320, 360)]
    result = CalendarBuilder(2 * 1440, datetime(2026, 12, 21)).build_factory_blackouts(
        rows, [], [], ["r1"]
    )
    assert result["r1"] == [(0, 1320), (1800, 2880)]


if __name__ == "__main__":
    import unittest

    unittest.main()
