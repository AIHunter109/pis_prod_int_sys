"""Idempotent event ingestion.

``event_id`` is the dedup key: a batch replayed after a network disconnect
never double-counts (INSERT ... ON CONFLICT (event_id) DO NOTHING, single
statement, so the batch is atomic).
"""

import logging

from psycopg2.extras import Json, execute_values

from schemas import ProductionEventIn
from store.db import Database

logger = logging.getLogger(__name__)

INSERT_SQL = """
INSERT INTO pis.production_events
    (event_id, source_system, event_type, work_order_id, operation_id, resource_id,
     payload, occurred_at, window_start, window_end, shift_id)
VALUES %s
ON CONFLICT (event_id) DO NOTHING
"""


def ingest_events(db: Database, events: list[ProductionEventIn]) -> tuple[int, int]:
    """Store a batch of events. Returns ``(accepted, duplicates)``."""
    if not events:
        return 0, 0
    rows = [
        (
            e.event_id,
            e.source_system,
            e.event_type,
            e.work_order_id,
            e.operation_id,
            e.resource_id,
            Json(e.payload),
            e.occurred_at,
            e.window_start,
            e.window_end,
            e.shift_id,
        )
        for e in events
    ]
    # One statement for the whole batch (max 1000 rows x 11 columns is far
    # below PostgreSQL's parameter limit): atomic ingest, exact rowcount.
    with db.cursor(dict_rows=False) as cur:
        execute_values(cur, INSERT_SQL, rows, page_size=len(rows))
        accepted = cur.rowcount
    duplicates = len(events) - accepted
    logger.info("Ingested %d event(s), %d duplicate(s) ignored", accepted, duplicates)
    return accepted, duplicates