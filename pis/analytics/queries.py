"""Read queries over ``pis.production_events`` for summaries and snapshots."""

from store.db import Database

BASE_SQL = """
SELECT event_id, source_system, event_type, work_order_id, operation_id, resource_id,
       payload, occurred_at, window_start, window_end, shift_id
FROM pis.production_events
"""

# scope_type -> event column
_SCOPE_COLUMN = {
    "WORK_ORDER": "work_order_id",
    "OPERATION": "operation_id",
    "RESOURCE": "resource_id",
    "SHIFT": "shift_id",
}


def load_events(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    until=None,
) -> list[dict]:
    """Events up to ``until`` that belong to a scope.

    ``WORK_ORDER`` / ``OPERATION`` / ``RESOURCE`` / ``SHIFT`` match the
    corresponding column; ``WINDOW`` (or no scope) matches everything. Late or
    early events are kept: a job planned inside a window still counts when it
    actually ran slightly outside it.
    """
    where = ["TRUE"]
    params: list = []
    if until is not None:
        where.append("occurred_at <= %s")
        params.append(until)
    if scope_type in _SCOPE_COLUMN and scope_id:
        where.append(f"{_SCOPE_COLUMN[scope_type]} = %s")
        params.append(scope_id)
    sql = BASE_SQL + "WHERE " + " AND ".join(where) + " ORDER BY occurred_at"
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]