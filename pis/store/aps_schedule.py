"""Read-only access to APS's latest successful schedule.

All ``aps.*`` reads needed by the current-schedule facade live here so a
future service split only swaps this module for an HTTP call.
"""

from __future__ import annotations

from store.db import Database

# Deterministic "latest successful run": tasks' created_at reflects actual
# insertion recency. Do NOT order by started_at or id -- seed/fixture runs
# 920261217/920270116 have future started_at values and huge ids.
LATEST_RUN_SQL = """
SELECT r.id AS run_id,
       r.started_at  AT TIME ZONE 'UTC' AS run_started_at,
       r.completed_at AT TIME ZONE 'UTC' AS run_completed_at,
       max(st.created_at) AS tasks_created_at,
       EXISTS (SELECT 1 FROM aps.materials) AS materials_present
FROM aps.scheduling_runs r
JOIN aps.scheduled_tasks st ON st.run_id = r.id
WHERE r.run_status = 'Success'
GROUP BY r.id, r.started_at, r.completed_at
ORDER BY max(st.created_at) DESC NULLS LAST, r.id DESC
LIMIT 1
"""

TASKS_SQL = """
SELECT st.run_id,
       o.work_order_id,
       o.id AS operation_id,
       o.assigned_resource_id AS resource_id,
       res.name AS resource_name,
       o.sequence_number,
       o.duration_minutes,
       wo.quantity_to_make AS planned_qty,
       st.scheduled_start_time AT TIME ZONE 'UTC' AS scheduled_start_time,
       st.scheduled_end_time   AT TIME ZONE 'UTC' AS scheduled_end_time,
       o.status
FROM aps.scheduled_tasks st
JOIN aps.operations o       ON o.id = st.operation_id
JOIN aps.work_orders wo     ON wo.id = o.work_order_id
LEFT JOIN aps.resources res ON res.id = o.assigned_resource_id
WHERE {where}
ORDER BY st.scheduled_start_time, o.work_order_id, o.sequence_number, o.id
"""

PLAN_KEYS_SQL = """
SELECT o.work_order_id,
       o.id AS operation_id
FROM aps.scheduled_tasks st
JOIN aps.operations o ON o.id = st.operation_id
WHERE st.run_id = %s
ORDER BY o.work_order_id, o.id
"""


def fetch_current_schedule(
    db: Database,
    *,
    work_order_id: str | None = None,
    operation_id: str | None = None,
    resource_id: str | None = None,
    window_start=None,
    window_end=None,
) -> dict:
    """Latest successful APS run metadata + its filtered scheduled tasks."""
    with db.cursor() as cur:
        cur.execute(LATEST_RUN_SQL)
        run = cur.fetchone()
        if run is None:
            return {"run": None, "tasks": []}
        run = dict(run)

        where = ["st.run_id = %s"]
        params: list = [run["run_id"]]
        if work_order_id:
            where.append("o.work_order_id = %s")
            params.append(work_order_id)
        if operation_id:
            where.append("o.id = %s")
            params.append(operation_id)
        if resource_id:
            where.append("o.assigned_resource_id = %s")
            params.append(resource_id)
        if window_start is not None:
            where.append("st.scheduled_end_time > %s")
            params.append(window_start)
        if window_end is not None:
            where.append("st.scheduled_start_time < %s")
            params.append(window_end)

        cur.execute(TASKS_SQL.format(where=" AND ".join(where)), params)
        tasks = [dict(row) for row in cur.fetchall()]
    return {"run": run, "tasks": tasks}

def fetch_latest_plan_keys(db: Database) -> list[dict]:
    """(work_order_id, operation_id) pairs from the latest successful run."""
    with db.cursor() as cur:
        cur.execute(LATEST_RUN_SQL)
        run = cur.fetchone()
        if run is None:
            return []
        cur.execute(PLAN_KEYS_SQL, [run["run_id"]])
        return [dict(row) for row in cur.fetchall()]
