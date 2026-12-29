"""Repository for ``pis.schedule_baselines`` — the cached APS plan.

PIS never runs the scheduler: it reads APS's decoupled output snapshot
(``aps.scheduled_tasks`` joined to ``aps.operations`` / ``aps.work_orders`` /
``aps.scheduling_runs`` over the shared PostgreSQL) and caches it here so
variance always has the plan that was in force, even after APS re-runs. The
unique key ``(aps_run_id, operation_id)`` makes re-capturing a run a no-op.

Reads (`select`) dedupe with ``DISTINCT ON (work_order_id, operation_id)`` keeping
the highest ``aps_run_id``, so a frozen variance never double-counts an operation
that appears in more than one successful run.
"""

from __future__ import annotations

from store.db import Database

CAPTURE_SQL = """
INSERT INTO pis.schedule_baselines
    (aps_run_id, work_order_id, operation_id, resource_id, planned_qty,
     planned_start, planned_end, captured_at)
SELECT st.run_id,
       o.work_order_id,
       o.id,
       o.assigned_resource_id,
       wo.quantity_to_make,
       st.scheduled_start_time,
       st.scheduled_end_time,
       NOW()
FROM aps.scheduled_tasks st
JOIN aps.operations o      ON o.id = st.operation_id
JOIN aps.work_orders wo    ON wo.id = o.work_order_id
JOIN aps.scheduling_runs r ON r.id = st.run_id AND r.run_status = 'Success'
ON CONFLICT (aps_run_id, operation_id) DO NOTHING
"""

SELECT_SQL = """
SELECT DISTINCT ON (work_order_id, operation_id)
       aps_run_id, work_order_id, operation_id, resource_id, planned_qty,
       planned_start, planned_end, captured_at
FROM pis.schedule_baselines
WHERE {where}
ORDER BY work_order_id, operation_id, aps_run_id DESC NULLS LAST
"""

SELECT_KEYS_SQL = """
SELECT DISTINCT work_order_id, operation_id
FROM pis.schedule_baselines
"""

# scope_type -> baseline column
_SCOPE_COLUMN = {
    "WORK_ORDER": "work_order_id",
    "OPERATION": "operation_id",
    "RESOURCE": "resource_id",
}


def capture(db: Database) -> int:
    """Cache every task of every successful APS run not cached yet.

    Returns the number of newly captured baseline rows.
    """
    with db.cursor(dict_rows=False) as cur:
        cur.execute(CAPTURE_SQL)
        return cur.rowcount


def select(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    window_start=None,
    window_end=None,
) -> list[dict]:
    """Baselines for a scope.

    - ``WORK_ORDER`` / ``OPERATION`` / ``RESOURCE``: rows matching that key.
      When both window bounds are given, also restricted to rows whose planned
      interval overlaps ``[window_start, window_end]``. Without a window, all
      cached rows for that key.
    - ``SHIFT`` / ``WINDOW`` (or no scope): rows whose planned interval
      overlaps ``[window_start, window_end]`` — the plan that was live in the
      window. Without a window, all rows.
    """
    where = ["TRUE"]
    params: list = []
    if scope_type in _SCOPE_COLUMN and scope_id:
        where.append(f"{_SCOPE_COLUMN[scope_type]} = %s")
        params.append(scope_id)
    if window_start and window_end:
        where.append("planned_start < %s AND planned_end > %s")
        params.extend([window_end, window_start])
    sql = SELECT_SQL.format(where=" AND ".join(where))
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

def select_keys(db: Database) -> list[dict]:
    """Just the (work_order_id, operation_id) pairs in the cached APS plan.

    Consistency coverage checks only need existence, not planned dates or
    quantities, so this stays cheap even when the cached plan is large.
    """
    with db.cursor() as cur:
        cur.execute(SELECT_KEYS_SQL)
        return [dict(row) for row in cur.fetchall()]
