#!/usr/bin/env python3
"""Read-only webhook delivery monitor for ops/cron.

Reports pis.erpnext_webhooks status counts and flags deliveries needing
attention:

- PENDING rows older than --stale-minutes (never attempted; usually means
  ERPNEXT_WEBHOOK_URL is empty or the snapshot was never re-frozen)
- FAILED rows, split into retryable (< ERPNEXT_WEBHOOK_MAX_ATTEMPTS) and
  exhausted (>= the limit)

Exit code 0 when nothing needs attention, 1 otherwise. Never writes.

Host usage (stack up):
    cd pis
    .venv/bin/python scripts/check_webhooks.py
    .venv/bin/python scripts/check_webhooks.py --json --stale-minutes 15
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

PIS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIS_DIR))

os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_USER", "postgresUser")
os.environ.setdefault("POSTGRES_PASSWORD", "postgresPass")
os.environ.setdefault("POSTGRES_DB", "postgresDB")

from config import Settings  # noqa: E402
from store import webhooks as webhook_store  # noqa: E402
from store.db import Database  # noqa: E402


def _brief(row: dict) -> dict:
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "status": row["status"],
        "attempt_count": row["attempt_count"],
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "last_attempt_at": (
            row["last_attempt_at"].isoformat() if row.get("last_attempt_at") else None
        ),
        "last_error": row.get("last_error"),
    }


def build_report(
    status_rows: list[dict],
    attention_rows: list[dict],
    *,
    max_attempts: int,
    stale_minutes: float,
    webhook_configured: bool,
) -> dict:
    stuck_pending = [r for r in attention_rows if r["status"] == "PENDING"]
    failed = [r for r in attention_rows if r["status"] == "FAILED"]
    retryable_failed = [r for r in failed if r["attempt_count"] < max_attempts]
    exhausted_failed = [r for r in failed if r["attempt_count"] >= max_attempts]
    return {
        "healthy": not stuck_pending and not failed,
        "webhook_configured": webhook_configured,
        "max_attempts": max_attempts,
        "stale_minutes": stale_minutes,
        "status_counts": {row["status"]: row["count"] for row in status_rows},
        "stuck_pending": [_brief(r) for r in stuck_pending],
        "retryable_failed": [_brief(r) for r in retryable_failed],
        "exhausted_failed": [_brief(r) for r in exhausted_failed],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stale-minutes", type=float, default=15.0,
                        help="PENDING rows older than this need attention (default 15)")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)

    settings = Settings()
    db = Database(settings)
    status_rows = webhook_store.select_status_summary(db)
    attention_rows = webhook_store.select_attention(db, timedelta(minutes=args.stale_minutes))
    report = build_report(
        status_rows,
        attention_rows,
        max_attempts=settings.erpnext_webhook_max_attempts,
        stale_minutes=args.stale_minutes,
        webhook_configured=bool(settings.erpnext_webhook_url),
    )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("webhook_configured:", report["webhook_configured"])
        print("status_counts:", report["status_counts"])
        for label in ("stuck_pending", "retryable_failed", "exhausted_failed"):
            rows = report[label]
            print(f"{label}: {len(rows)}")
            for row in rows:
                print(
                    f"  #{row['id']} attempts={row['attempt_count']} "
                    f"created={row['created_at']} event={row['event_id']} "
                    f"error={row['last_error']}"
                )
        print("healthy:", report["healthy"])
    return 0 if report["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
