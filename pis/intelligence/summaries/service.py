"""Live (non-frozen) summaries: schedule-vs-actual variance, MES OEE reference, downtime Pareto.

These power the summary API consumed by Frappe Flow @tools. They compute on
read from the current baselines and events; ``is_frozen`` is always False
here — freezing is the snapshots workflow's job. All persistence goes through
``store/``; the math itself lives in :mod:`intelligence.variance`.
"""

from datetime import datetime, timezone

from intelligence import calendar as calendar_math
from intelligence import variance, consistency, spc
from intelligence.schedule import schedule_caveats, _iso_z  # or expose _iso_z publicly
from store import calendar as calendar_store
from store import baselines as baseline_store
from store import events as event_store
from store import aps_schedule as aps_schedule_store
from store.db import Database


def build_summary(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    include_calendars: bool = False
) -> dict:
    """Schedule-vs-actual variance + MES OEE reference + downtime Pareto for a scope.

    ``window_end`` caps how far "actuals" are counted (default: now). When
    both ``window_start`` and ``window_end`` are supplied, the plan side is
    the set of baselines overlapping that window for every scope (including
    work order / operation / resource). Without a window, key scopes use
    every cached plan row for that key.
    """
    if scope_type == "SHIFT" and scope_id:
        shifts = calendar_store.list_shifts(db)
        known = {row["shift_id"] for row in shifts if row.get("active", True)}
        if scope_id not in known:
            raise ValueError(
                f"unknown shift_id {scope_id!r} "
                f"(known: {', '.join(sorted(known)) or 'none'})"
            )
        if window_start is None and window_end is None:
            resolved = calendar_math.latest_shift_window(
                shifts, scope_id, datetime.now(timezone.utc)
            )
            if resolved:
                window_start, window_end = resolved
    
    effective_end = window_end or datetime.now(timezone.utc)
    plan_ws = window_start if window_start and window_end else None
    plan_we = window_end if window_start and window_end else None
    fetched = aps_schedule_store.fetch_current_schedule(
        db,
        work_order_id=scope_id if scope_type == "WORK_ORDER" else None,
        operation_id=scope_id if scope_type == "OPERATION" else None,
        resource_id=scope_id if scope_type == "RESOURCE" else None,
        window_start=plan_ws,
        window_end=plan_we,
    )
    run = fetched["run"]
    baselines = [
        {
            "aps_run_id": row["run_id"],
            "work_order_id": row["work_order_id"],
            "operation_id": row["operation_id"],
            "resource_id": row["resource_id"],
            "planned_qty": row["planned_qty"],
            "planned_start": row["scheduled_start_time"],
            "planned_end": row["scheduled_end_time"],
        }
        for row in fetched["tasks"]
    ]

    events = event_store.select_events(db, scope_type, scope_id, until=effective_end)
    plan_keys = aps_schedule_store.fetch_latest_plan_keys(db)
    consistency_flags = consistency.check_events(
        events,
        baselines=plan_keys,
        known_shift_ids=calendar_store.known_shift_ids(db),
    )
    spc_result = spc.evaluate_events(events)

    variance_rows = variance.compute_variance(baselines, events)
    oee_references = variance.extract_oee_reference(events)
    downtime = variance.top_downtime_reasons(events)

    status_counts: dict[str, int] = {}
    for row in variance_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    planned_total = sum(r["planned_qty"] for r in variance_rows)
    good_total = sum(r["actual_good_qty"] for r in variance_rows)

    generated_at = datetime.now(timezone.utc).isoformat()
    return {
        "generated_at": generated_at,
        "calculated_at": generated_at,
        "is_frozen": False,
        "scope_type": scope_type,
        "scope_id": scope_id,
        "window_start": window_start.isoformat() if window_start else None,
        "window_end": window_end.isoformat() if window_end else None,
        "variance_rows": variance_rows,
        "status_counts": status_counts,
        "planned_qty_total": planned_total,
        "actual_good_qty_total": good_total,
        "qty_variance_total": round(good_total - planned_total, 4),
        "mes_oee_references": oee_references,
        "downtime_top": downtime,
        "consistency_flags": consistency_flags,
        "consistency_flag_count": len(consistency_flags),
        "spc_flags": spc_result["flags"],
        "spc_flag_count": len(spc_result["flags"]),
        "spc_series": spc_result["series"],
        "aps_run_id": run["run_id"] if run else None,
        "aps_as_of": _iso_z(run.get("run_completed_at") or run.get("run_started_at")) if run else None,
        "caveats": schedule_caveats(run, include_calendars),
    }


def oee_reference_summary(db: Database, resource_id: str | None = None) -> dict:
    """Latest MES-reported OEE per resource. MES owns the formula; PIS only
    serves what MES reported (``OEE_REPORTED`` events). ``None`` values mean
    MES could not calculate that ratio — PIS never fills them in."""
    events = event_store.select_events(db, "RESOURCE", resource_id)
    references = variance.extract_oee_reference(events, resource_id=resource_id)
    generated_at = datetime.now(timezone.utc).isoformat()
    return {
        "generated_at": generated_at,
        "calculated_at": generated_at,
        "is_frozen": False,
        "count": len(references), 
        "references": references
    }


def downtime_summary(
    db: Database,
    resource_id: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    limit: int = 10,
) -> dict:
    """Downtime loss Pareto (reason -> total seconds + share of total)."""
    events = event_store.select_events(
        db, "RESOURCE" if resource_id else None, resource_id, until=window_end)
    if window_start:
        events = [e for e in events if e["occurred_at"] >= window_start]
    generated_at = datetime.now(timezone.utc).isoformat()
    return {
        "generated_at": generated_at,
        "calculated_at": generated_at,
        "is_frozen": False,
        "limit": limit, 
        "reasons": variance.top_downtime_reasons(events, limit=limit)
    }
