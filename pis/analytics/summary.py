"""Live (non-frozen) summaries: schedule-vs-actual variance, MES OEE reference, downtime Pareto.

These power the summary API consumed by Frappe Flow @tools. They compute on
read from the current baselines and events; ``is_frozen`` is always False
here — freezing is the snapshots service's job.
"""

from datetime import datetime, timezone

from analytics.baselines import load_baselines
from analytics.queries import load_events
from analytics.variance import compute_variance, extract_oee_reference, top_downtime_reasons
from store.db import Database


def build_summary(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> dict:
    """Schedule-vs-actual variance + MES OEE reference + downtime Pareto for a scope.

    ``window_end`` caps how far "actuals" are counted (default: now). For
    SHIFT/WINDOW scopes the plan side is the set of baselines overlapping the
    window; for key scopes (work order / operation / resource) it is every
    cached plan row for that key.
    """
    effective_end = window_end or datetime.now(timezone.utc)
    baselines = load_baselines(db, scope_type, scope_id, window_start, window_end)
    events = load_events(db, scope_type, scope_id, until=effective_end)

    variance_rows = compute_variance(baselines, events)
    oee_references = extract_oee_reference(events)
    downtime = top_downtime_reasons(events)

    status_counts: dict[str, int] = {}
    for row in variance_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    planned_total = sum(r["planned_qty"] for r in variance_rows)
    good_total = sum(r["actual_good_qty"] for r in variance_rows)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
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
    }