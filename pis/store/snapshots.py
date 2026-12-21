"""Repository for ``pis.intelligence_snapshots`` — frozen variance snapshots."""

from __future__ import annotations

from store.db import Database

UPSERT_SQL = """
INSERT INTO pis.intelligence_snapshots
    (snapshot_key, scope_type, scope_id, window_start, window_end, calculated_at,
     planned_qty, actual_good_qty, actual_scrap_qty, schedule_variance_qty,
     schedule_variance_mins, mes_oee_pct, summary_data, is_finalized)
VALUES (%s, %s, %s, %s, %s, NOW(), %s, %s, %s, %s, %s, %s, %s, TRUE)
ON CONFLICT (snapshot_key) DO UPDATE SET
    window_start          = EXCLUDED.window_start,
    window_end            = EXCLUDED.window_end,
    calculated_at         = NOW(),
    planned_qty           = EXCLUDED.planned_qty,
    actual_good_qty       = EXCLUDED.actual_good_qty,
    actual_scrap_qty      = EXCLUDED.actual_scrap_qty,
    schedule_variance_qty = EXCLUDED.schedule_variance_qty,
    schedule_variance_mins = EXCLUDED.schedule_variance_mins,
    mes_oee_pct           = EXCLUDED.mes_oee_pct,
    summary_data          = EXCLUDED.summary_data,
    is_finalized          = TRUE
RETURNING id, snapshot_key, scope_type, scope_id, window_start, window_end,
          calculated_at, planned_qty, actual_good_qty, actual_scrap_qty,
          schedule_variance_qty, schedule_variance_mins, mes_oee_pct,
          summary_data, is_finalized
"""

_COLUMNS = """id, snapshot_key, scope_type, scope_id, window_start, window_end,
       calculated_at, planned_qty, actual_good_qty, actual_scrap_qty,
       schedule_variance_qty, schedule_variance_mins, mes_oee_pct,
       summary_data, is_finalized"""

SELECT_KEY_SQL = f"SELECT {_COLUMNS} FROM pis.intelligence_snapshots WHERE snapshot_key = %s"

LIST_SQL = f"""
SELECT {_COLUMNS}
FROM pis.intelligence_snapshots
WHERE ({{where}})
ORDER BY window_end DESC, id DESC
LIMIT %s
"""


def upsert(db: Database, row: dict) -> dict:
    """Insert or refresh the snapshot identified by ``snapshot_key``; always finalized."""
    with db.cursor() as cur:
        cur.execute(UPSERT_SQL, (
            row["snapshot_key"], row["scope_type"], row["scope_id"],
            row["window_start"], row["window_end"],
            row["planned_qty"], row["actual_good_qty"], row["actual_scrap_qty"],
            row["schedule_variance_qty"], row["schedule_variance_mins"],
            row["mes_oee_pct"], row["summary_data"],
        ))
        return dict(cur.fetchone())


def select_by_key(db: Database, snapshot_key: str) -> dict | None:
    with db.cursor() as cur:
        cur.execute(SELECT_KEY_SQL, (snapshot_key,))
        row = cur.fetchone()
    return dict(row) if row else None


def select_list(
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