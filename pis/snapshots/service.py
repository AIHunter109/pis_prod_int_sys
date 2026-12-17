"""Frozen schedule-vs-actual snapshots.

A snapshot freezes one scope (work order / operation / resource / shift /
window) over an explicit time window:

1. APS plan baselines are (re-)captured idempotently, so the comparison is
   always against a cached plan — even if APS has re-run since.
2. Variance is computed from the cached baselines + ingested MES events.
3. The MES-reported OEE (latest ``OEE_REPORTED`` event per resource) is stored
   verbatim as the reference metric ``mes_oee_pct`` — PIS never recomputes it.
4. The row is written with ``is_finalized = TRUE`` under a deterministic
   ``snapshot_key``, so freezing the same window twice updates the same
   snapshot instead of duplicating it.
5. Optionally the finalized snapshot is pushed to ERPNext (idempotent by
   ``event_id``; a no-op while no webhook URL is configured).
"""

import hashlib
import json
import logging
from datetime import datetime, timezone

from analytics.baselines import capture_baselines, load_baselines
from analytics.queries import load_events
from analytics.variance import compute_variance, extract_oee_reference, top_downtime_reasons
from schemas import FreezeRequest
from store.db import Database
from webhooks.erpnext import emit_snapshot_webhook

logger = logging.getLogger(__name__)

UPSERT_SQL = """
INSERT INTO pis.intelligence_snapshots
    (snapshot_key, scope_type, scope_id, window_start, window_end, calculated_at,
     planned_qty, actual_good_qty, actual_scrap_qty, schedule_variance_qty,
     schedule_variance_mins, mes_oee_pct, summary_data, is_finalized)
VALUES (%s, %s, %s, %s, %s, NOW(), %s, %s, %s, %s, %s, %s, %s, TRUE)
ON CONFLICT (snapshot_key) DO UPDATE SET
    window_start        = EXCLUDED.window_start,
    window_end          = EXCLUDED.window_end,
    calculated_at       = NOW(),
    planned_qty         = EXCLUDED.planned_qty,
    actual_good_qty     = EXCLUDED.actual_good_qty,
    actual_scrap_qty    = EXCLUDED.actual_scrap_qty,
    schedule_variance_qty = EXCLUDED.schedule_variance_qty,
    schedule_variance_mins = EXCLUDED.schedule_variance_mins,
    mes_oee_pct         = EXCLUDED.mes_oee_pct,
    summary_data        = EXCLUDED.summary_data,
    is_finalized        = TRUE
RETURNING id, snapshot_key, scope_type, scope_id, window_start, window_end,
          calculated_at, planned_qty, actual_good_qty, actual_scrap_qty,
          schedule_variance_qty, schedule_variance_mins, mes_oee_pct,
          summary_data, is_finalized
"""

SELECT_KEY_SQL = """
SELECT id, snapshot_key, scope_type, scope_id, window_start, window_end,
       calculated_at, planned_qty, actual_good_qty, actual_scrap_qty,
       schedule_variance_qty, schedule_variance_mins, mes_oee_pct,
       summary_data, is_finalized
FROM pis.intelligence_snapshots
WHERE snapshot_key = %s
"""

LIST_SQL = """
SELECT id, snapshot_key, scope_type, scope_id, window_start, window_end,
       calculated_at, planned_qty, actual_good_qty, actual_scrap_qty,
       schedule_variance_qty, schedule_variance_mins, mes_oee_pct, is_finalized
FROM pis.intelligence_snapshots
WHERE ({where})
ORDER BY window_end DESC, id DESC
LIMIT %s
"""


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


def freeze_snapshot(db: Database, request: FreezeRequest) -> dict:
    """Freeze (or re-freeze) the snapshot for one scope + window. Returns the stored row."""
    captured = capture_baselines(db)
    baselines = load_baselines(
        db, request.scope_type, request.scope_id, request.window_start, request.window_end
    )
    events = load_events(db, request.scope_type, request.scope_id, until=request.window_end)

    variance_rows = compute_variance(baselines, events)
    oee_references = extract_oee_reference(events)
    representative = _representative_oee(oee_references, request.scope_type, request.scope_id)

    planned_total = sum(r["planned_qty"] for r in variance_rows)
    good_total = sum(r["actual_good_qty"] for r in variance_rows)
    scrap_total = sum(r["actual_scrap_qty"] for r in variance_rows)
    delay_mins = sum(r["end_delay_mins"] or 0.0 for r in variance_rows if r["status"] == "COMPLETED")

    status_counts: dict[str, int] = {}
    for row in variance_rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    summary_data = {
        "variance_rows": variance_rows,
        "status_counts": status_counts,
        "mes_oee_references": oee_references,
        "downtime_top": top_downtime_reasons(events),
        "baselines_captured_this_call": captured,
        "events_considered": len(events),
    }

    snapshot_key = make_snapshot_key(request.scope_type, request.scope_id,
                                     request.window_start, request.window_end)
    with db.cursor() as cur:
        cur.execute(UPSERT_SQL, (
            snapshot_key, request.scope_type, request.scope_id,
            request.window_start, request.window_end,
            planned_total, good_total, scrap_total,
            round(good_total - planned_total, 4), round(delay_mins),
            float(representative["mes_oee_pct"]) if representative and representative["mes_oee_pct"] is not None else None,
            json.dumps(summary_data),
        ))
        snapshot = dict(cur.fetchone())

    logger.info("Snapshot %s frozen (%s %s, %s..%s)", snapshot_key, request.scope_type,
                request.scope_id, request.window_start, request.window_end)
    return snapshot


def get_snapshot(db: Database, snapshot_key: str) -> dict | None:
    with db.cursor() as cur:
        cur.execute(SELECT_KEY_SQL, (snapshot_key,))
        row = cur.fetchone()
    return dict(row) if row else None


def list_snapshots(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    is_finalized: bool | None = None,
    limit: int = 50,
) -> list[dict]:
    where = ["TRUE"]
    params: list = []
    if scope_type:
        where.append("scope_type = %s")
        params.append(scope_type)
    if scope_id:
        where.append("scope_id = %s")
        params.append(scope_id)
    if is_finalized is not None:
        where.append("is_finalized = %s")
        params.append(is_finalized)
    params.append(limit)
    sql = LIST_SQL.format(where=" AND ".join(where))
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]


def freeze_and_maybe_emit(db: Database, request: FreezeRequest) -> dict:
    """Freeze, then push to ERPNext when requested and configured."""
    snapshot = freeze_snapshot(db, request)
    delivery = None
    if request.emit_webhook:
        delivery = emit_snapshot_webhook(db, snapshot)
    return {"snapshot": snapshot, "webhook": delivery}