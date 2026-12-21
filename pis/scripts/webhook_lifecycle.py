#!/usr/bin/env python3
"""Webhook lifecycle e2e: FAILED -> retry via retry_failed -> SENT -> skip.

Runs on the host against the live pis-postgres (localhost:5432) and a local
HTTP sink standing in for ERPNext. Requires the PIS stack up and an existing
WINDOW snapshot (run scripts/e2e_smoke.sh first, or pass --snapshot-key).

This script mutates the selected snapshot's pis.erpnext_webhooks row (deletes
and recreates it as FAILED, then SENT). Use it only on a development stack.
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import sys
import threading
from pathlib import Path

PIS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIS_DIR))

os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_USER", "postgresUser")
os.environ.setdefault("POSTGRES_PASSWORD", "postgresPass")
os.environ.setdefault("POSTGRES_DB", "postgresDB")

from config import Settings  # noqa: E402
from intelligence.snapshots.service import get_snapshot, list_snapshots  # noqa: E402
from store.db import Database  # noqa: E402
from webhooks.erpnext import TOPIC, emit_snapshot_webhook, retry_failed  # noqa: E402

received: list[tuple[str | None, dict]] = []


class Sink(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        received.append((self.headers.get("X-Event-Id"), json.loads(body)))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *args):
        pass


def check(name: str, condition: bool, detail: str = "") -> None:
    print(("PASS" if condition else "FAIL"), name, detail)
    if not condition:
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--snapshot-key",
        default=None,
        help="snapshot to test (default: latest WINDOW snapshot)",
    )
    args = parser.parse_args(argv)

    db = Database(Settings())
    if args.snapshot_key:
        snapshot = get_snapshot(db, args.snapshot_key)
        check("snapshot exists", snapshot is not None, args.snapshot_key)
    else:
        rows = list_snapshots(db, scope_type="WINDOW", limit=1)
        if not rows:
            check("snapshot exists", False, "no WINDOW snapshot; run scripts/e2e_smoke.sh first")
        snapshot = get_snapshot(db, rows[0]["snapshot_key"])
    key = snapshot["snapshot_key"]
    event_id = f"{TOPIC}:{key}"

    # retry_failed drains every FAILED row; refuse to hijack unrelated deliveries.
    with db.cursor() as cur:
        cur.execute(
            "SELECT event_id FROM pis.erpnext_webhooks "
            "WHERE status = 'FAILED' AND event_id <> %s",
            (event_id,),
        )
        other_failed = [row["event_id"] for row in cur.fetchall()]
    check("no unrelated FAILED deliveries", not other_failed, str(other_failed))

    # Reset just this snapshot's delivery row so the script is repeatable.
    with db.cursor(dict_rows=False) as cur:
        cur.execute("DELETE FROM pis.erpnext_webhooks WHERE event_id = %s", (event_id,))

    dead = Settings(
        erpnext_webhook_url="http://127.0.0.1:9/hook",
        erpnext_webhook_token="",
        erpnext_webhook_timeout_seconds=2,
        erpnext_webhook_max_attempts=3,
    )
    report = emit_snapshot_webhook(db, snapshot, settings=dead)
    check(
        "unreachable -> FAILED attempt 1",
        report["status"] == "FAILED" and report.get("attempts") == 1,
        str(report),
    )

    sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=sink.serve_forever, daemon=True).start()
    try:
        live = Settings(
            erpnext_webhook_url=f"http://127.0.0.1:{sink.server_address[1]}/hook",
            erpnext_webhook_token="",
            erpnext_webhook_timeout_seconds=2,
            erpnext_webhook_max_attempts=3,
        )
        reports = retry_failed(db, settings=live)
        check(
            "retry_failed delivered",
            len(reports) == 1
            and reports[0]["event_id"] == event_id
            and reports[0]["status"] == "SENT",
            str(reports),
        )
        check(
            "sink got exactly one POST",
            len(received) == 1 and received[0][0] == event_id,
            str([r[0] for r in received]),
        )
        payload = received[0][1]
        expected_oee = (
            float(snapshot["mes_oee_pct"])
            if snapshot["mes_oee_pct"] is not None
            else None
        )
        check(
            "payload topic/snapshot",
            payload.get("event_id") == event_id
            and payload.get("topic") == TOPIC
            and payload["snapshot"]["snapshot_key"] == key
            and payload["snapshot"]["is_finalized"] is True
            and payload["snapshot"]["mes_oee_pct"] == expected_oee,
            str(payload.get("topic")),
        )

        again = emit_snapshot_webhook(db, snapshot, settings=live)
        check(
            "SENT never re-sent",
            again["emitted"] is False
            and again["status"] == "SENT"
            and "already delivered" in again.get("reason", ""),
            str(again),
        )
        check("still exactly one POST", len(received) == 1)
    finally:
        sink.shutdown()
        sink.server_close()

    with db.cursor() as cur:
        cur.execute(
            "SELECT status, attempt_count, delivered_at IS NOT NULL AS delivered "
            "FROM pis.erpnext_webhooks WHERE event_id = %s",
            (event_id,),
        )
        row = cur.fetchone()
    check(
        "db row SENT/2/delivered",
        bool(row)
        and row["status"] == "SENT"
        and row["attempt_count"] == 2
        and row["delivered"],
        str(dict(row) if row else None),
    )
    print("WEBHOOK LIFECYCLE E2E DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
