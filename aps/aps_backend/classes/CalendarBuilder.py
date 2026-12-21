"""Factory calendar: shift/holiday rows -> per-resource blackout windows.

Converts ``aps.factory_shifts`` and ``aps.factory_holidays`` rows into the
fixed blackout intervals the solver already understands
(``ResourceNode.add_maintenance_window`` -> per-resource NoOverlap sets).
A blackout window [start, end) in timeline minutes means the resource cannot
run during it, so scheduled operations must fit entirely inside working time
(they may not span non-working time).

Data rules (policy: opt-in via INCLUDE_CALENDARS):
- ``factory_shifts.resource_id IS NULL`` marks a global shift. A resource
  with its own shift rows uses those (override); otherwise it inherits the
  global rows; a resource with neither is treated as 24/7 (legacy behaviour,
  logged).
- ``day_of_week`` is 1 (Monday) .. 7 (Sunday), matching ``date.isoweekday()``.
- Shifts whose end_time <= start_time cross midnight and are split across
  the two calendar days they touch.
- ``factory_holidays`` are global closures: a holiday erases every shift on
  that date for every resource.
- Timeline minute 0 is the planning anchor (UTC-naive); seconds within the
  anchor are ignored because the solver works on whole minutes.
"""

from datetime import datetime, timedelta

MINUTES_PER_DAY = 1440


def _to_minutes(value) -> int:
    """Convert a datetime.time (psycopg2 TIME) to minutes past midnight."""
    return value.hour * 60 + value.minute


class CalendarBuilder:
    """Derives per-resource blackout windows over a fixed planning horizon."""

    def __init__(self, horizon_minutes: int, anchor: datetime):
        """
        Args:
            horizon_minutes: Length of the planning horizon in minutes;
                timeline minute 0 is ``anchor`` and the horizon ends at
                ``horizon_minutes``.
            anchor: Naive-UTC instant of timeline minute 0. Wall-clock days
                are counted from ``anchor.date()``.
        """
        self.horizon = horizon_minutes
        self.anchor = anchor
        # Whole-minute wall-clock offset of the anchor within its day.
        self._anchor_mod = anchor.hour * 60 + anchor.minute

    def build_blackouts(
        self,
        shift_rows: list[dict],
        holiday_rows: list[dict],
        resource_ids: list[str],
    ) -> dict[str, list[tuple[int, int]]]:
        """Compute blackout windows for every requested resource.

        Args:
            shift_rows: ``aps.factory_shifts`` rows (keys: resource_id,
                day_of_week, start_time, end_time).
            holiday_rows: ``aps.factory_holidays`` rows (keys: holiday_date).
            resource_ids: Resources to build calendars for.

        Returns:
            Mapping resource_id -> sorted, merged [(start, end)] windows in
            timeline minutes. A missing key or an empty list means the
            resource runs 24/7 (no calendar configured).
        """
        global_shifts = [r for r in shift_rows if r.get("resource_id") is None]
        per_resource = {}
        for row in shift_rows:
            rid = row.get("resource_id")
            if rid is not None:
                per_resource.setdefault(rid, []).append(row)

        holidays = {row["holiday_date"] for row in holiday_rows}

        blackouts: dict[str, list[tuple[int, int]]] = {}
        for rid in resource_ids:
            shifts = per_resource.get(rid)
            if shifts is None:
                shifts = global_shifts
            if not shifts:
                print(
                    f"      [calendar] Resource '{rid}' has no shift rows "
                    "(own or global); treating it as available 24/7."
                )
                continue
            windows = self._resource_blackouts(shifts, holidays)
            if windows:
                blackouts[rid] = windows
        return blackouts

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _resource_blackouts(
        self, shifts: list[dict], holidays: set
    ) -> list[tuple[int, int]]:
        """Complement of shift coverage over [0, horizon] for one resource."""
        # Working wall-clock intervals per timeline day index.
        working_by_day: dict[int, list[tuple[int, int]]] = {}
        # Last day index whose shift crosses midnight into this day.
        carryovers: dict[int, list[int]] = {}  # day -> end minutes

        # Number of wall-clock days the horizon touches (plus one, because a
        # shift crossing midnight on the final day bleeds past the horizon).
        last_day = (self.horizon + self._anchor_mod + MINUTES_PER_DAY - 1) // MINUTES_PER_DAY
        for day in range(last_day + 1):
            day_date = self.anchor.date() + timedelta(days=day)
            dow = day_date.isoweekday()

            intervals: list[tuple[int, int]] = []
            # Shift starting on this day.
            for row in shifts:
                if row["day_of_week"] != dow:
                    continue
                start = _to_minutes(row["start_time"])
                end = _to_minutes(row["end_time"])
                if start < end:
                    intervals.append((start, end))
                elif start > end:
                    # Midnight-crossing: [start, 24:00) today, [0, end) tomorrow.
                    intervals.append((start, MINUTES_PER_DAY))
                    next_day = day + 1
                    carryovers.setdefault(next_day, []).append(end)
            # Shift crossing midnight into this day from yesterday.
            for end in carryovers.get(day, []):
                intervals.append((0, end))

            if day_date in holidays:
                # Global closure erases all working time on this date.
                intervals = []

            if intervals:
                working_by_day[day] = self._merge(intervals)

        # Map wall-clock working intervals onto the timeline and clip.
        timeline_working: list[tuple[int, int]] = []
        for day, intervals in working_by_day.items():
            offset = day * MINUTES_PER_DAY - self._anchor_mod
            for start, end in intervals:
                t_start = max(0, offset + start)
                t_end = min(self.horizon, offset + end)
                if t_start < t_end:
                    timeline_working.append((t_start, t_end))
        timeline_working = self._merge(timeline_working)

        # Blackouts = complement of working time within [0, horizon].
        blackouts: list[tuple[int, int]] = []
        cursor = 0
        for start, end in timeline_working:
            if start > cursor:
                blackouts.append((cursor, start))
            cursor = max(cursor, end)
        if cursor < self.horizon:
            blackouts.append((cursor, self.horizon))
        return blackouts

    def build_factory_blackouts(
        self,
        calendar_rows: list[dict],
        break_rows: list[dict],
        holiday_rows: list[dict],
        resource_ids: list[str],
    ) -> dict[str, list[tuple[int, int]]]:
        """Factory-wide canonical calendar -> blackout windows per resource.

        ``calendar_rows`` keys: shift_id, name, days_of_week (list[int]),
        start_time, end_time, active. Every resource follows the same
        factory-wide shifts. Breaks repeat on every working day of their
        shift. An empty calendar falls back to 24/7.
        """
        active = [row for row in calendar_rows if row.get("active", True)]
        if not active:
            return {}

        breaks_by_shift: dict[str, list[tuple[int, int]]] = {}
        for row in break_rows:
            shift_id = row.get("shift_id")
            if shift_id:
                breaks_by_shift.setdefault(shift_id, []).append(
                    (_to_minutes(row["start_time"]), _to_minutes(row["end_time"]))
                )

        holidays = {row["holiday_date"] for row in holiday_rows}
        last_day = (self.horizon + self._anchor_mod + MINUTES_PER_DAY - 1) // MINUTES_PER_DAY

        working_by_day: dict[int, list[tuple[int, int]]] = {}
        for day in range(last_day + 1):
            day_date = self.anchor.date() + timedelta(days=day)
            if day_date in holidays:
                working_by_day.pop(day, None)
                continue

            dow = day_date.isoweekday()
            for row in active:
                if dow not in (row.get("days_of_week") or []):
                    continue

                s = _to_minutes(row["start_time"])
                e = _to_minutes(row["end_time"])
                if e <= s:
                    e += MINUTES_PER_DAY

                pieces = [(s, e)]
                for bs, be in breaks_by_shift.get(row["shift_id"], []):
                    if be <= s:
                        bs += MINUTES_PER_DAY
                        be += MINUTES_PER_DAY
                    elif bs < s:
                        continue
                    clipped: list[tuple[int, int]] = []
                    for a, b in pieces:
                        if be <= a or bs >= b:
                            clipped.append((a, b))
                            continue
                        if a < bs:
                            clipped.append((a, min(bs, b)))
                        if be < b:
                            clipped.append((max(be, a), b))
                    pieces = clipped

                for a, b in pieces:
                    if a >= b:
                        continue
                    first_end = min(b, MINUTES_PER_DAY)
                    if a < first_end:
                        working_by_day.setdefault(day, []).append((a, first_end))
                    if b > MINUTES_PER_DAY:
                        working_by_day.setdefault(day + 1, []).append(
                            (0, b - MINUTES_PER_DAY)
                        )

        timeline_working: list[tuple[int, int]] = []
        for day, intervals in working_by_day.items():
            offset = day * MINUTES_PER_DAY - self._anchor_mod
            for start, end in intervals:
                t_start = max(0, offset + start)
                t_end = min(self.horizon, offset + end)
                if t_start < t_end:
                    timeline_working.append((t_start, t_end))
        timeline_working = self._merge(timeline_working)

        blackouts: list[tuple[int, int]] = []
        cursor = 0
        for start, end in timeline_working:
            if start > cursor:
                blackouts.append((cursor, start))
            cursor = max(cursor, end)
        if cursor < self.horizon:
            blackouts.append((cursor, self.horizon))
        return {resource_id: list(blackouts) for resource_id in resource_ids}

    @staticmethod
    def _merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Sort and merge overlapping/touching intervals."""
        merged: list[tuple[int, int]] = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged


if __name__ == "__main__":
    # Manual smoke check: Mon-Fri 08:00-17:00 over a 3-day horizon from Monday.
    from datetime import time as dtime

    demo_shifts = [
        {"resource_id": None, "day_of_week": d, "start_time": dtime(8), "end_time": dtime(17)}
        for d in range(1, 6)
    ]
    builder = CalendarBuilder(horizon_minutes=3 * 1440, anchor=datetime(2026, 12, 21, 0, 0))
    result = builder.build_blackouts(demo_shifts, [], ["res-a"])
    print(result["res-a"])
