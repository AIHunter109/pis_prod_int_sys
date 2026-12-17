"""Outbound, idempotent webhooks to ERPNext.

A finalized snapshot is pushed as a ``SNAPSHOT_FINALIZED`` event. Delivery is
logged in ``pis.erpnext_webhooks`` keyed by a deterministic ``event_id``:

- The same snapshot re-frozen produces the same ``event_id``; an already
  ``SENT`` delivery is never repeated (ERPNext stays idempotent under retry).
- A ``FAILED`` delivery is retried in place (payload refreshed, attempt count
  incremented) whenever the snapshot is re-frozen or the retry endpoint is
  hit — up to ``ERPNEXT_WEBHOOK_MAX_ATTEMPTS`` total attempts.

No webhook URL configured (the default) makes emission a logged no-op:
snapshots still freeze and serve; the delivery can be pushed later.
"""

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone

from config import Settings, get_settings
from store.db import Database

logger = logging.getLogger(__name__)

TOPIC = "SNAPSHOT_FINALIZED"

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


def build_payload(event_id: str, snapshot: dict) -> dict:
    """The wire payload ERPNext receives. Every timestamp explicit UTC ISO-8601."""
    return {
        "event_id": event_id,
        "topic": TOPIC,
        "source": "PIS",
        "emitted_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": {
            "snapshot_key": snapshot["snapshot_key"],
            "scope_type": snapshot["scope_type"],
            "scope_id": snapshot["scope_id"],
            "window_start": _iso(snapshot.get("window_start")),
            "window_end": _iso(snapshot.get("window_end")),
            "calculated_at": _iso(snapshot.get("calculated_at")),
            "planned_qty": _f(snapshot.get("planned_qty")),
            "actual_good_qty": _f(snapshot.get("actual_good_qty")),
            "actual_scrap_qty": _f(snapshot.get("actual_scrap_qty")),
            "schedule_variance_qty": _f(snapshot.get("schedule_variance_qty")),
            "schedule_variance_mins": snapshot.get("schedule_variance_mins"),
            "mes_oee_pct": _f(snapshot.get("mes_oee_pct")),
            "summary_data": snapshot.get("summary_data") or {},
            "is_finalized": bool(snapshot.get("is_finalized")),
        },
    }


def _iso(value) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


def _f(value):
    return float(value) if value is not None else None


def _post(url: str, payload: dict, timeout: float) -> tuple[bool, str | None]:
    """One HTTP POST. Returns (ok, error_message)."""
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-Event-Id": payload["event_id"]},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            ok = 200 <= response.status < 300
            return ok, None if ok else f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def emit_snapshot_webhook(
    db: Database,
    snapshot: dict,
    settings: Settings | None = None,
) -> dict:
    """Deliver (or re-attempt) the webhook for one snapshot row.

    ``snapshot`` must carry at least ``id`` and ``snapshot_key`` plus the wire
    fields. Returns a small delivery report for the API response.
    """
    settings = settings or get_settings()
    event_id = f"{TOPIC}:{snapshot['snapshot_key']}"
    payload = build_payload(event_id, snapshot)
    body = json.dumps(payload)

    with db.cursor() as cur:
        cur.execute(INSERT_LOG_SQL, (
            event_id, snapshot["id"], None, None, TOPIC, body,
            snapshot.get("window_start"), snapshot.get("window_end"),
            snapshot.get("calculated_at") or datetime.now(timezone.utc),
        ))
        row = cur.fetchone()
        if row is None:
            # Already logged. Never re-send a SENT delivery; refresh a FAILED
            # one so the retry carries the latest numbers.
            cur.execute(REFRESH_SQL, (
                body, snapshot["id"], snapshot.get("window_start"),
                snapshot.get("window_end"),
                snapshot.get("calculated_at") or datetime.now(timezone.utc),
                event_id,
            ))
            row = cur.fetchone()
        if row is None:
            return {"event_id": event_id, "emitted": False, "status": "SENT",
                    "reason": "already delivered; idempotent skip"}
        row_id, status, attempt_count = row["id"], row["status"], row["attempt_count"]

    if status == "SENT":
        return {"event_id": event_id, "emitted": False, "status": "SENT",
                "reason": "already delivered; idempotent skip"}

    if not settings.erpnext_webhook_url:
        logger.info("Webhook URL not configured; delivery %s queued as PENDING", event_id)
        return {"event_id": event_id, "emitted": False, "status": "PENDING",
                "reason": "ERPNEXT_WEBHOOK_URL not configured"}

    if attempt_count >= settings.erpnext_webhook_max_attempts:
        return {"event_id": event_id, "emitted": False, "status": status or "FAILED",
                "reason": f"attempt limit reached ({attempt_count})"}

    attempt = attempt_count + 1
    ok, error = _post(settings.erpnext_webhook_url, payload, settings.erpnext_webhook_timeout_seconds)
    with db.cursor(dict_rows=False) as cur:
        cur.execute(UPDATE_RESULT_SQL, ("SENT" if ok else "FAILED", attempt, ok, error, event_id))

    if ok:
        logger.info("Webhook %s delivered to ERPNext", event_id)
        return {"event_id": event_id, "emitted": True, "status": "SENT", "attempts": attempt}
    logger.warning("Webhook %s attempt %d failed: %s", event_id, attempt, error)
    return {"event_id": event_id, "emitted": False, "status": "FAILED",
            "attempts": attempt, "error": error}


def retry_failed(db: Database, settings: Settings | None = None) -> list[dict]:
    """Re-attempt every FAILED delivery below the attempt limit. Returns a report list."""
    settings = settings or get_settings()
    with db.cursor() as cur:
        cur.execute(
            "SELECT event_id, snapshot_id, request_payload FROM pis.erpnext_webhooks "
            "WHERE status = 'FAILED' AND attempt_count < %s ORDER BY id",
            (settings.erpnext_webhook_max_attempts,),
        )
        pending = [dict(r) for r in cur.fetchall()]

    reports = []
    for row in pending:
        if not settings.erpnext_webhook_url:
            reports.append({"event_id": row["event_id"], "emitted": False,
                            "status": "FAILED", "reason": "ERPNEXT_WEBHOOK_URL not configured"})
            continue
        payload = row["request_payload"]
        ok, error = _post(settings.erpnext_webhook_url, payload, settings.erpnext_webhook_timeout_seconds)
        with db.cursor(dict_rows=False) as cur:
            cur.execute(UPDATE_RESULT_SQL, (
                "SENT" if ok else "FAILED", row_attempt(db, row["event_id"]) + 1, ok, error, row["event_id"],
            ))
        reports.append({"event_id": row["event_id"], "emitted": ok,
                        "status": "SENT" if ok else "FAILED", **({} if ok else {"error": error})})
    return reports


def row_attempt(db: Database, event_id: str) -> int:
    with db.cursor() as cur:
        cur.execute("SELECT attempt_count FROM pis.erpnext_webhooks WHERE event_id = %s", (event_id,))
        row = cur.fetchone()
    return int(row["attempt_count"]) if row else 0