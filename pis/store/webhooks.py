"""Repository for ``pis.erpnext_webhooks`` — outbound delivery log."""

from __future__ import annotations

from datetime import datetime, timedelta

from store.db import Database

INSERT_LOG_SQL = """
INSERT INTO pis.erpnext_webhooks
    (event_id, snapshot_id, target_doctype, target_docname, webhook_topic,
     request_payload, window_start, window_end, calculated_at, status)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDING')
ON CONFLICT (event_id) DO NOTHING
RETURNING id, status, attempt_count
"""

REFRESH_SQL = """
UPDATE pis.erpnext_webhooks
SET request_payload = %s, snapshot_id = %s, window_start = %s, window_end = %s,
    calculated_at = %s, status = 'PENDING', last_error = NULL
WHERE event_id = %s AND status <> 'SENT'
RETURNING id, status, attempt_count
"""

UPDATE_RESULT_SQL = """
UPDATE pis.erpnext_webhooks
SET status = %s, attempt_count = %s, last_attempt_at = NOW(),
    delivered_at = CASE WHEN %s THEN NOW() ELSE delivered_at END,
    last_error = %s
WHERE event_id = %s
"""

SELECT_RETRYABLE_SQL = """
SELECT event_id, snapshot_id, request_payload, attempt_count
FROM pis.erpnext_webhooks
WHERE status = 'FAILED' AND attempt_count < %s
ORDER BY id
"""


def insert_pending(
    db: Database,
    *,
    event_id: str,
    snapshot_id: int,
    topic: str,
    payload: str,
    window_start: datetime | None,
    window_end: datetime | None,
    calculated_at: datetime,
) -> dict | None:
    """Log a delivery as PENDING. Returns the row, or None when the event_id
    was already logged (idempotency)."""
    with db.cursor() as cur:
        cur.execute(INSERT_LOG_SQL, (
            event_id, snapshot_id, None, None, topic, payload,
            window_start, window_end, calculated_at,
        ))
        row = cur.fetchone()
    return dict(row) if row else None


def refresh_pending(
    db: Database,
    *,
    event_id: str,
    snapshot_id: int,
    payload: str,
    window_start: datetime | None,
    window_end: datetime | None,
    calculated_at: datetime,
) -> dict | None:
    """Refresh an existing non-SENT delivery with the latest payload. Returns
    the row, or None when the delivery is already SENT (never re-sent)."""
    with db.cursor() as cur:
        cur.execute(REFRESH_SQL, (
            payload, snapshot_id, window_start, window_end, calculated_at, event_id,
        ))
        row = cur.fetchone()
    return dict(row) if row else None


def record_result(db: Database, *, event_id: str, status: str, attempt_count: int,
                    delivered: bool, error: str | None) -> None:
    with db.cursor(dict_rows=False) as cur:
        cur.execute(UPDATE_RESULT_SQL, (status, attempt_count, delivered, error, event_id))


def select_retryable(db: Database, max_attempts: int) -> list[dict]:
    with db.cursor() as cur:
        cur.execute(SELECT_RETRYABLE_SQL, (max_attempts,))
        return [dict(row) for row in cur.fetchall()]

STATUS_SUMMARY_SQL = """
SELECT status, count(*) AS count,
       min(created_at) AS oldest_created_at,
       max(last_attempt_at) AS newest_attempt_at
FROM pis.erpnext_webhooks
GROUP BY status
ORDER BY status
"""

ATTENTION_SQL = """
SELECT id, event_id, status, attempt_count, created_at, last_attempt_at, last_error
FROM pis.erpnext_webhooks
WHERE status = 'FAILED'
   OR (status = 'PENDING' AND created_at < NOW() - %s)
ORDER BY id
"""


def select_status_summary(db: Database) -> list[dict]:
    """Per-status delivery counts and age bounds for monitoring."""
    with db.cursor() as cur:
        cur.execute(STATUS_SUMMARY_SQL)
        return [dict(row) for row in cur.fetchall()]


def select_attention(db: Database, stale_after: timedelta) -> list[dict]:
    """Every FAILED row plus PENDING rows older than ``stale_after``."""
    with db.cursor() as cur:
        cur.execute(ATTENTION_SQL, (stale_after,))
        return [dict(row) for row in cur.fetchall()]
