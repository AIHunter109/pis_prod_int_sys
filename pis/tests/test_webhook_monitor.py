"""Pure tests for the webhook delivery monitor report builder."""

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_webhooks  # noqa: E402

UTC = timezone.utc


def row(*, id=1, status="FAILED", attempt_count=1):
    return {
        "id": id,
        "event_id": f"EV-{id}",
        "status": status,
        "attempt_count": attempt_count,
        "created_at": datetime(2026, 12, 22, 7, 0, tzinfo=UTC),
        "last_attempt_at": datetime(2026, 12, 22, 7, 1, tzinfo=UTC),
        "last_error": "HTTP 500" if status == "FAILED" else None,
    }


def test_healthy_when_only_sent_and_fresh_pending():
    report = check_webhooks.build_report(
        [{"status": "SENT", "count": 3}, {"status": "PENDING", "count": 1}],
        [],
        max_attempts=3,
        stale_minutes=15,
        webhook_configured=True,
    )
    assert report["healthy"] is True
    assert report["status_counts"] == {"SENT": 3, "PENDING": 1}
    assert report["stuck_pending"] == []


def test_failed_rows_split_into_retryable_and_exhausted():
    report = check_webhooks.build_report(
        [{"status": "FAILED", "count": 2}],
        [row(id=1, attempt_count=1), row(id=2, attempt_count=3)],
        max_attempts=3,
        stale_minutes=15,
        webhook_configured=True,
    )
    assert report["healthy"] is False
    assert [r["id"] for r in report["retryable_failed"]] == [1]
    assert [r["id"] for r in report["exhausted_failed"]] == [2]


def test_stale_pending_marks_unhealthy():
    report = check_webhooks.build_report(
        [{"status": "PENDING", "count": 1}],
        [row(id=5, status="PENDING", attempt_count=0)],
        max_attempts=3,
        stale_minutes=15,
        webhook_configured=False,
    )
    assert report["healthy"] is False
    assert [r["id"] for r in report["stuck_pending"]] == [5]
    assert report["stuck_pending"][0]["created_at"] == "2026-12-22T07:00:00+00:00"
    assert report["webhook_configured"] is False
