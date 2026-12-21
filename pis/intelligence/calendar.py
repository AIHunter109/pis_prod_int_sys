"""Pure helpers for the shared factory shift calendar (no DB, no frappe).

Rows mirror ``factory.shift_calendar``. Shift times are UTC; ``days_of_week``
uses ISO weekday numbers (1=Monday .. 7=Sunday). A shift whose end_time is
not later than start_time crosses midnight into the following day.
"""

from datetime import date, datetime, timedelta, timezone


def shift_window_on(
    shifts: list[dict], shift_id: str, on_date: date
) -> tuple[datetime, datetime] | None:
    """Return the UTC [start, end) window for ``shift_id`` starting on ``on_date``."""
    row = next(
        (r for r in shifts if r["shift_id"] == shift_id and r.get("active", True)),
        None,
    )
    if row is None or on_date.isoweekday() not in (row.get("days_of_week") or []):
        return None

    start_t = row["start_time"]
    end_t = row["end_time"]
    start = datetime.combine(on_date, start_t, tzinfo=timezone.utc)
    end_day = on_date if end_t > start_t else on_date + timedelta(days=1)
    end = datetime.combine(end_day, end_t, tzinfo=timezone.utc)
    if end <= start:
        return None
    return start, end


def latest_shift_window(
    shifts: list[dict], shift_id: str, now: datetime
) -> tuple[datetime, datetime] | None:
    """Most recent occurrence of ``shift_id`` that started at or before ``now``."""
    now_utc = now.astimezone(timezone.utc)
    for offset in range(8):
        window = shift_window_on(shifts, shift_id, now_utc.date() - timedelta(days=offset))
        if window and window[0] <= now_utc:
            return window
    return None
