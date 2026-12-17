"""Repository for ``pis.production_events`` — the only place its SQL lives."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg2.extras import Json, execute_values

from store.db import Database

INSERT_SQL = """
INSERT INTO pis.production_events
    (event_id, source_system, event_type, work_order_id, operation_id, resource_id,
     payload, occurred_at, window_start, window_end, shift_id)
VALUES %s
ON CONFLICT (event_id) DO NOTHING
"""

SELECT_SQL = """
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


def insert_events(db: Database, events: list[dict[str, Any]]) -> int:
    """Store a batch of event rows atomically. Returns rows newly inserted
    (duplicates on ``event_id`` are ignored by the database, not counted)."""
    if not events:
        return 0
    # One statement for the whole batch (bounded by the API's 1000-event cap):
    # atomic ingest, exact rowcount.
    with db.cursor(dict_rows=False) as cur:
        execute_values(cur, INSERT_SQL,
                       [(e["event_id"], e["source_system"], e["event_type"],
                         e.get("work_order_id"), e.get("operation_id"), e.get("resource_id"),
                         Json(e.get("payload") or {}), e["occurred_at"],
                         e.get("window_start"), e.get("window_end"), e.get("shift_id"))
                        for e in events],
                       page_size=len(events))
        return cur.rowcount


def select_events(
    db: Database,
    scope_type: str | None = None,
    scope_id: str | None = None,
    until: datetime | None = None,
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
    sql = SELECT_SQL + "WHERE " + " AND ".join(where) + " ORDER BY occurred_at"
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]