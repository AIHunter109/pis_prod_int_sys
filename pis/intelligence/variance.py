"""Pure schedule-vs-actual variance and MES-OEE reference math.

No database, no frappe — plain dicts in, plain dicts out, so the math is
unit-testable and reusable.

PIS deliberately does **not** recompute OEE: MES owns the formula (the
``mes_oee`` engine in the ERPNext monorepo). PIS only stores the OEE that MES
reports — ``OEE_REPORTED`` events whose payload carries ``oee_pct`` and the
A/P/Q fractions — as a reference metric next to the variance numbers.

Event contract understood here (all timestamps UTC-aware):

- ``JOB_STARTED``     ``occurred_at`` = actual start of the job/operation.
- ``JOB_COMPLETED``   ``occurred_at`` = actual end;
                      payload ``{good_qty, scrap_qty}``.
- ``DOWNTIME_LOGGED`` payload ``{reason, duration_s}`` — loss Pareto input.
- ``OEE_REPORTED``    payload ``{oee_pct, availability, performance, quality,
                      calculated_at, is_frozen, ...}`` — MES reference metric.
"""

from datetime import datetime
from typing import Any

JOB_STARTED = "JOB_STARTED"
JOB_COMPLETED = "JOB_COMPLETED"
DOWNTIME_LOGGED = "DOWNTIME_LOGGED"
OEE_REPORTED = "OEE_REPORTED"

STATUS_COMPLETED = "COMPLETED"
STATUS_IN_PROGRESS = "IN_PROGRESS"
STATUS_NOT_STARTED = "NOT_STARTED"


def _num(value: Any, default: float = 0.0) -> float:
    """Coerce DB numerics / JSON numbers to float, tolerating None and strings."""
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return value.isoformat()


def _delay_mins(actual: datetime | None, planned: datetime | None) -> float | None:
    if actual is None or planned is None:
        return None
    return round((actual - planned).total_seconds() / 60.0, 1)


def compute_variance(baselines: list[dict], events: list[dict]) -> list[dict]:
    """Compare APS plan baselines against MES execution events.

    Baselines and events are matched by ``operation_id`` when present, else by
    ``work_order_id``. One row per baseline:

    - ``start_delay_mins`` / ``end_delay_mins``: actual minus planned, in
      minutes (positive = late). ``None`` while that side has not happened.
    - ``variance_qty``: ``actual_good_qty - planned_qty``; ``None`` for work
      that has not started (a shortfall of a not-yet-started job is not a
      variance, it is the plan).
    - ``status``: ``COMPLETED`` / ``IN_PROGRESS`` / ``NOT_STARTED``.
    """
    actuals: dict[str, dict] = {}
    for ev in events:
        key = ev.get("operation_id") or ev.get("work_order_id")
        if not key:
            continue
        agg = actuals.setdefault(key, {"start": None, "end": None, "good": 0.0, "scrap": 0.0})
        occurred = ev["occurred_at"]
        event_type = ev.get("event_type")
        if event_type == JOB_STARTED:
            if agg["start"] is None or occurred < agg["start"]:
                agg["start"] = occurred
        elif event_type == JOB_COMPLETED:
            if agg["end"] is None or occurred > agg["end"]:
                agg["end"] = occurred
            payload = ev.get("payload") or {}
            agg["good"] += _num(payload.get("good_qty"))
            agg["scrap"] += _num(payload.get("scrap_qty"))

    rows: list[dict] = []
    for baseline in baselines:
        key = baseline.get("operation_id") or baseline.get("work_order_id")
        actual = actuals.get(key) or {}
        planned_start = baseline.get("planned_start")
        planned_end = baseline.get("planned_end")
        actual_start = actual.get("start")
        actual_end = actual.get("end")
        planned_qty = _num(baseline.get("planned_qty"))
        good_qty = actual.get("good", 0.0)

        if actual_end is not None:
            status = STATUS_COMPLETED
        elif actual_start is not None:
            status = STATUS_IN_PROGRESS
        else:
            status = STATUS_NOT_STARTED

        rows.append(
            {
                "work_order_id": baseline.get("work_order_id"),
                "operation_id": baseline.get("operation_id"),
                "resource_id": baseline.get("resource_id"),
                "planned_start": _iso(planned_start),
                "planned_end": _iso(planned_end),
                "planned_qty": planned_qty,
                "actual_start": _iso(actual_start),
                "actual_end": _iso(actual_end),
                "actual_good_qty": good_qty,
                "actual_scrap_qty": actual.get("scrap", 0.0),
                "start_delay_mins": _delay_mins(actual_start, planned_start),
                "end_delay_mins": _delay_mins(actual_end, planned_end),
                "variance_qty": round(good_qty - planned_qty, 4) if actual_start is not None else None,
                "status": status,
            }
        )
    return rows


def extract_oee_reference(events: list[dict], resource_id: str | None = None) -> list[dict]:
    """Latest MES-reported OEE per resource within the given events.

    These are MES's numbers, stored verbatim as a reference metric — PIS never
    recomputes them. ``is_frozen`` comes from the report itself (MES freezes
    once a window/shift is closed); ``calculated_at`` is MES's calculation
    time, not PIS's arrival time.
    """
    latest: dict[str, dict] = {}
    for ev in events:
        if ev.get("event_type") != OEE_REPORTED:
            continue
        payload = ev.get("payload") or {}
        resource = ev.get("resource_id") or payload.get("machine") or "UNKNOWN"
        if resource_id and resource != resource_id:
            continue
        occurred = ev["occurred_at"]
        current = latest.get(resource)
        if current is not None and occurred <= current["_occurred"]:
            continue
        latest[resource] = {
            "resource_id": resource,
            "mes_oee_pct": _num(payload.get("oee_pct"), None) if payload.get("oee_pct") is not None else None,
            "availability": payload.get("availability"),
            "performance": payload.get("performance"),
            "quality": payload.get("quality"),
            "calculated_at": _iso(payload.get("calculated_at")) or _iso(occurred),
            "is_frozen": bool(payload.get("is_frozen", False)),
            "window_start": _iso(ev.get("window_start")),
            "window_end": _iso(ev.get("window_end")),
            "occurred_at": _iso(occurred),
            "_occurred": occurred,
        }
    for row in latest.values():
        row.pop("_occurred")
    return sorted(latest.values(), key=lambda r: str(r["resource_id"]))


def top_downtime_reasons(events: list[dict], limit: int = 10) -> list[dict]:
    """Loss Pareto from DOWNTIME_LOGGED events: reason -> total seconds + share."""
    totals: dict[str, float] = {}
    for ev in events:
        if ev.get("event_type") != DOWNTIME_LOGGED:
            continue
        payload = ev.get("payload") or {}
        reason = payload.get("reason") or "UNSPECIFIED"
        totals[reason] = totals.get(reason, 0.0) + _num(payload.get("duration_s"))
    total = sum(totals.values())
    ranked = sorted(totals.items(), key=lambda kv: -kv[1])
    return [
        {
            "reason": reason,
            "total_s": round(seconds, 1),
            "share_pct": round(100.0 * seconds / total, 1) if total else 0.0,
        }
        for reason, seconds in ranked[:limit]
    ]