"""Outbound, idempotent webhooks to ERPNext (workflow layer — no SQL).

A finalized snapshot is pushed as a ``SNAPSHOT_FINALIZED`` event. Delivery is
logged in ``pis.erpnext_webhooks`` (via ``store/webhooks.py``) keyed by a
deterministic ``event_id``:

- The same snapshot re-frozen produces the same ``event_id``; an already
  ``SENT`` delivery is never repeated (ERPNext stays idempotent under retry).
- A ``FAILED`` delivery is retried in place (payload refreshed, attempt count
  incremented) whenever the snapshot is re-frozen or the retry endpoint is
  hit — up to ``ERPNEXT_WEBHOOK_MAX_ATTEMPTS`` total attempts.

No webhook URL configured (the default) makes emission a logged no-op:
snapshots still freeze and serve; the delivery can be pushed later.

Optionally ``ERPNEXT_WEBHOOK_TOKEN`` (an ERPNext API ``key:secret`` pair) is
sent as ``Authorization: token <token>`` so the receiver — e.g. the
``pis_bridge`` app's ``receive_snapshot`` endpoint — can authenticate the
caller. PIS treats any 2xx as ``SENT``; everything else is ``FAILED``.
"""

import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone

from config import Settings, get_settings
from store import webhooks as webhook_store
from store.db import Database

logger = logging.getLogger(__name__)

TOPIC = "SNAPSHOT_FINALIZED"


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


def build_headers(payload: dict, token: str = "") -> dict:
    """Request headers for one delivery. ``token`` (an ERPNext API
    ``key:secret`` pair) adds ``Authorization: token <token>`` when set."""
    headers = {"Content-Type": "application/json", "X-Event-Id": payload["event_id"]}
    if token:
        headers["Authorization"] = f"token {token}"
    return headers


def _post(url: str, payload: dict, timeout: float, token: str = "") -> tuple[bool, str | None]:
    """One HTTP POST. Returns (ok, error_message)."""
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers=build_headers(payload, token),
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
    calculated_at = snapshot.get("calculated_at") or datetime.now(timezone.utc)

    row = webhook_store.insert_pending(
        db,
        event_id=event_id,
        snapshot_id=snapshot["id"],
        topic=TOPIC,
        payload=body,
        window_start=snapshot.get("window_start"),
        window_end=snapshot.get("window_end"),
        calculated_at=calculated_at,
    )
    if row is None:
        # Already logged. Never re-send a SENT delivery; refresh a FAILED
        # one so the retry carries the latest numbers.
        row = webhook_store.refresh_pending(
            db,
            event_id=event_id,
            snapshot_id=snapshot["id"],
            payload=body,
            window_start=snapshot.get("window_start"),
            window_end=snapshot.get("window_end"),
            calculated_at=calculated_at,
        )
    if row is None:
        return {"event_id": event_id, "emitted": False, "status": "SENT",
                "reason": "already delivered; idempotent skip"}
    status, attempt_count = row["status"], row["attempt_count"]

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
    ok, error = _post(settings.erpnext_webhook_url, payload,
                      settings.erpnext_webhook_timeout_seconds, settings.erpnext_webhook_token)
    webhook_store.record_result(db, event_id=event_id, status="SENT" if ok else "FAILED",
                                attempt_count=attempt, delivered=ok, error=error)

    if ok:
        logger.info("Webhook %s delivered to ERPNext", event_id)
        return {"event_id": event_id, "emitted": True, "status": "SENT", "attempts": attempt}
    logger.warning("Webhook %s attempt %d failed: %s", event_id, attempt, error)
    return {"event_id": event_id, "emitted": False, "status": "FAILED",
            "attempts": attempt, "error": error}


def retry_failed(db: Database, settings: Settings | None = None) -> list[dict]:
    """Re-attempt every FAILED delivery below the attempt limit. Returns a report list."""
    settings = settings or get_settings()
    pending = webhook_store.select_retryable(db, settings.erpnext_webhook_max_attempts)

    reports = []
    for row in pending:
        if not settings.erpnext_webhook_url:
            reports.append({"event_id": row["event_id"], "emitted": False,
                            "status": "FAILED", "reason": "ERPNEXT_WEBHOOK_URL not configured"})
            continue
        ok, error = _post(settings.erpnext_webhook_url, row["request_payload"],
                          settings.erpnext_webhook_timeout_seconds, settings.erpnext_webhook_token)
        webhook_store.record_result(
            db, event_id=row["event_id"], status="SENT" if ok else "FAILED",
            attempt_count=row["attempt_count"] + 1, delivered=ok, error=error,
        )
        reports.append({"event_id": row["event_id"], "emitted": ok,
                        "status": "SENT" if ok else "FAILED", **({} if ok else {"error": error})})
    return reports
