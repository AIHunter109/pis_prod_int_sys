"""Live (non-frozen) current APS schedule facade.

Selects ONE deterministic latest successful APS run (via store/aps_schedule.py)
and formats it as compact, LLM-friendly JSON with freshness + caveats.
"""

from __future__ import annotations

from datetime import datetime, timezone

from intelligence import calendar as calendar_math
from store import aps_schedule as aps_schedule_store
from store import calendar as calendar_store
from store.db import Database


def _iso_z(value) -> str | None:
    """Explicit UTC ISO-8601 with Z; naive APS timestamps are UTC."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def schedule_caveats(run: dict | None, include_calendars: bool) -> list[str]:
    if run is None:
        return ["No successful APS scheduling run with tasks found."]
    caveats: list[str] = []
    if not include_calendars:
        caveats.append(
            "APS INCLUDE_CALENDARS is disabled: schedule ignores factory shifts "
            "and may span non-working time."
        )
    if not run.get("materials_present"):
        caveats.append(
            "aps.materials is empty: schedule ignores material availability."
        )
    return caveats


def build_current_schedule(
    db: Database,
    *,
    work_order_id: str | None = None,
    operation_id: str | None = None,
    resource_id: str | None = None,
    shift_id: str | None = None,
    include_calendars: bool = False,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    generated_at = _iso_z(now)

    window_start = window_end = None
    if shift_id:
        shifts = calendar_store.list_shifts(db)
        known = {row["shift_id"] for row in shifts if row.get("active", True)}
        if shift_id not in known:
            raise ValueError(
                f"unknown shift_id {shift_id!r} "
                f"(known: {', '.join(sorted(known)) or 'none'})"
            )
        resolved = calendar_math.latest_shift_window(shifts, shift_id, now)
        if resolved is None:
            return {
                "generated_at": generated_at,
                "calculated_at": generated_at,
                "is_frozen": False,
                "run_id": None,
                "as_of": None,
                "shift_id": shift_id,
                "window_start": None,
                "window_end": None,
                "count": 0,
                "tasks": [],
                "caveats": [
                    f"shift_id {shift_id!r} has no occurrence in the last 7 days."
                ],
            }
        window_start, window_end = resolved

    fetched = aps_schedule_store.fetch_current_schedule(
        db,
        work_order_id=work_order_id,
        operation_id=operation_id,
        resource_id=resource_id,
        window_start=window_start,
        window_end=window_end,
    )
    run = fetched["run"]
    if run is None:
        return {
            "generated_at": generated_at,
            "calculated_at": generated_at,
            "is_frozen": False,
            "run_id": None,
            "as_of": None,
            "shift_id": shift_id,
            "window_start": _iso_z(window_start),
            "window_end": _iso_z(window_end),
            "count": 0,
            "tasks": [],
            "caveats": ["No successful APS scheduling run with tasks found."],
        }

    caveats: list[str] = []
    if not include_calendars:
        caveats.append(
            "APS INCLUDE_CALENDARS is disabled: schedule ignores factory shifts "
            "and may span non-working time."
        )
    if not run.get("materials_present"):
        caveats.append(
            "aps.materials is empty: schedule ignores material availability."
        )

    tasks = []
    for row in fetched["tasks"]:
        tasks.append({
            "work_order_id": row["work_order_id"],
            "operation_id": row["operation_id"],
            "resource_id": row["resource_id"],
            "resource_name": row.get("resource_name"),
            "sequence_number": row["sequence_number"],
            "duration_minutes": row["duration_minutes"],
            "scheduled_start": _iso_z(row["scheduled_start_time"]),
            "scheduled_end": _iso_z(row["scheduled_end_time"]),
            "planned_qty": row["planned_qty"],
            "status": row["status"],
        })

    missing_resource = sum(1 for task in tasks if not task["resource_id"])
    if missing_resource:
        caveats.append(
            f"{missing_resource} scheduled operation(s) have no assigned resource."
        )

    return {
        "generated_at": generated_at,
        "calculated_at": generated_at,
        "is_frozen": False,
        "run_id": run["run_id"],
        "as_of": _iso_z(run.get("run_completed_at") or run.get("run_started_at")),
        "run_started_at": _iso_z(run.get("run_started_at")),
        "run_completed_at": _iso_z(run.get("run_completed_at")),
        "shift_id": shift_id,
        "window_start": _iso_z(window_start),
        "window_end": _iso_z(window_end),
        "count": len(tasks),
        "tasks": tasks,
        "caveats": caveats,
    }
