"""Frozen schedule-vs-actual snapshots (workflow layer).

A snapshot freezes one scope (work order / operation / resource / shift /
window) over an explicit time window:

1. APS plan baselines are (re-)captured idempotently, so the comparison is
   always against a cached plan — even if APS has re-run since.
2. Variance is computed from the cached baselines overlapping the snapshot
   window (for every scope) + ingested MES events.
3. The MES-reported OEE (latest ``OEE_REPORTED`` event per resource) is stored
   verbatim as the reference metric ``mes_oee_pct`` — PIS never recomputes it.
4. The row is written with ``is_finalized = TRUE`` under a deterministic
   ``snapshot_key``, so freezing the same window twice updates the same
   snapshot instead of duplicating it.
5. Optionally the finalized snapshot is pushed to ERPNext (idempotent by
   ``event_id``; a no-op while no webhook URL is configured).

All SQL lives in ``store/``; this module is orchestration only.
"""

import hashlib
import json
import logging
from datetime import datetime

from intelligence import variance, consistency, spc
from store import calendar as calendar_store
from store import baselines as baseline_store
from store import events as event_store
from store import snapshots as snapshot_store
from store.db import Database
from webhooks.erpnext import emit_snapshot_webhook

logger = logging.getLogger(__name__)


def make_snapshot_key(scope_type: str, scope_id: str, window_start: datetime, window_end: datetime) -> str:
    """Deterministic key: same scope + same window -> same snapshot row."""
    key = f"{scope_type}:{scope_id}:{window_start.isoformat()}:{window_end.isoformat()}"
    if len(key) > 120:  # snapshot_key is VARCHAR(120)
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        key = f"{scope_type}:{scope_id[:80]}:{digest}"
    return key


def _representative_oee(oee_references: list[dict], scope_type: str | None, scope_id: str | None) -> dict | None:
    """The MES OEE to store in ``mes_oee_pct`` — MES's number, never recomputed.

    RESOURCE scope takes that resource's latest report. Otherwise only an
    unambiguous single-resource result is stored; with several resources the
    full list lives in ``summary_data`` and the column stays NULL rather than
    inventing an average PIS has no mandate to compute.
    """
    if not oee_references:
        return None
    if scope_type == "RESOURCE" and scope_id:
        for ref in oee_references:
            if ref["resource_id"] == scope_id:
                return ref
        return None
    if len(oee_references) == 1:
        return oee_references[0]
    return None


def freeze_snapshot(
    db: Database,
    scope_type: str,
    scope_id: str,
    window_start: datetime,
    window_end: datetime,
) -> dict:
    """Freeze (or re-freeze) the snapshot for one scope + window. Returns the stored row."""
    known_shifts = calendar_store.known_shift_ids(db)

    if scope_type == "SHIFT" and scope_id not in known_shifts:
        raise ValueError(
            f"unknown shift_id {scope_id!r} "
            f"(known: {', '.join(sorted(known_shifts)) or 'none'})"
        )

    captured = baseline_store.capture(db)
    baselines = baseline_store.select(db, scope_type, scope_id, window_start, window_end)
    events = event_store.select_events(db, scope_type, scope_id, until=window_end)

    consistency_flags = consistency.check_events(
        events,
        baselines=baseline_store.select_keys(db),
        known_shift_ids=known_shifts,
    )
    spc_result = spc.evaluate_events(events)

    variance_rows = variance.compute_variance(baselines, events)
    oee_references = variance.extract_oee_reference(events)
    representative = _representative_oee(oee_references, scope_type, scope_id)

    planned_total = sum(r["planned_qty"] for r in variance_rows)
    good_total = sum(r["actual_good_qty"] for r in variance_rows)
    scrap_total = sum(r["actual_scrap_qty"] for r in variance_rows)
    delay_mins = sum(r["end_delay_mins"] or 0.0 for r in variance_rows if r["status"] == "COMPLETED")

    status_counts: dict[str, int] = {}
    for row in variance_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    summary_data = json.dumps({
        "variance_rows": variance_rows,
        "status_counts": status_counts,
        "mes_oee_references": oee_references,
        "downtime_top": variance.top_downtime_reasons(events),
        "baselines_captured_this_call": captured,
        "events_considered": len(events),
        "consistency_flags": consistency_flags,
        "consistency_flag_count": len(consistency_flags),
        "spc_flags": spc_result["flags"],
        "spc_flag_count": len(spc_result["flags"]),
        "spc_series": spc_result["series"],
    })

    snapshot = snapshot_store.upsert(db, {
        "snapshot_key": make_snapshot_key(scope_type, scope_id, window_start, window_end),
        "scope_type": scope_type,
        "scope_id": scope_id,
        "window_start": window_start,
        "window_end": window_end,
        "planned_qty": planned_total,
        "actual_good_qty": good_total,
        "actual_scrap_qty": scrap_total,
        "schedule_variance_qty": round(good_total - planned_total, 4),
        "schedule_variance_mins": round(delay_mins),
        "mes_oee_pct": (float(representative["mes_oee_pct"])
                        if representative and representative["mes_oee_pct"] is not None else None),
        "summary_data": summary_data,
    })

    logger.info("Snapshot %s frozen (%s %s, %s..%s)", snapshot["snapshot_key"],
                scope_type, scope_id, window_start, window_end)
    return snapshot


def get_snapshot(db: Database, snapshot_key: str) -> dict | None:
    return snapshot_store.select_by_key(db, snapshot_key)


def list_snapshots(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    is_finalized: bool | None = None,
    limit: int = 50,
) -> list[dict]:
    return snapshot_store.select_list(db, scope_type=scope_type, scope_id=scope_id,
                                      is_finalized=is_finalized, limit=limit)


def freeze_and_maybe_emit(
    db: Database,
    scope_type: str,
    scope_id: str,
    window_start: datetime,
    window_end: datetime,
    emit_webhook: bool = True,
) -> dict:
    """Freeze, then push to ERPNext when requested and configured."""
    snapshot = freeze_snapshot(db, scope_type, scope_id, window_start, window_end)
    delivery = emit_snapshot_webhook(db, snapshot) if emit_webhook else None
    return {"snapshot": snapshot, "webhook": delivery}
