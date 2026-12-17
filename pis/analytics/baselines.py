"""APS plan capture: freeze the latest successful schedule into ``pis.schedule_baselines``.

PIS never runs the scheduler — it reads APS's decoupled output snapshot
(``aps.scheduled_tasks`` joined to ``aps.operations`` / ``aps.work_orders`` /
``aps.scheduling_runs`` over the shared PostgreSQL) and caches it as a
baseline so variance can always be computed against the plan that was in
force, even after APS re-runs. The cache is idempotent: the unique key
``(aps_run_id, operation_id)`` means re-capturing the same run is a no-op.
"""

import logging

from store.db import Database

logger = logging.getLogger(__name__)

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
SELECT aps_run_id, work_order_id, operation_id, resource_id, planned_qty,
       planned_start, planned_end, captured_at
FROM pis.schedule_baselines
WHERE {where}
ORDER BY work_order_id, operation_id
"""

# scope_type -> baseline column
_SCOPE_COLUMN = {
    "WORK_ORDER": "work_order_id",
    "OPERATION": "operation_id",
    "RESOURCE": "resource_id",
}


def capture_baselines(db: Database) -> int:
    """Cache every task of every successful APS run that is not cached yet.

    Returns the number of newly captured baseline rows.
    """
    with db.cursor(dict_rows=False) as cur:
        cur.execute(CAPTURE_SQL)
        captured = cur.rowcount
    if captured:
        logger.info("Captured %d new schedule baseline row(s) from APS", captured)
    return captured


def load_baselines(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    window_start=None,
    window_end=None,
) -> list[dict]:
    """Baselines for a scope.

    - ``WORK_ORDER`` / ``OPERATION`` / ``RESOURCE``: rows matching that key.
    - ``SHIFT`` / ``WINDOW`` (or no scope): rows whose planned interval
      overlaps ``[window_start, window_end]`` — the plan that was live in the
      window. Without a window, all rows.
    """
    where = ["TRUE"]
    params: list = []
    if scope_type in _SCOPE_COLUMN and scope_id:
        where.append(f"{_SCOPE_COLUMN[scope_type]} = %s")
        params.append(scope_id)
    elif window_start and window_end:
        where.append("planned_start < %s AND planned_end > %s")
        params.extend([window_end, window_start])
    sql = SELECT_SQL.format(where=" AND ".join(where))
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]