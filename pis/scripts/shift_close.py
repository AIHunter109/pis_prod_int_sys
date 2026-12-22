#!/usr/bin/env python3
"""Shift-close automation: freeze just-closed factory shifts.

Designed for cron/automation (run every few minutes):

    */5 * * * * cd /path/to/pis_prod_int_sys && \
      python3 pis/scripts/shift_close.py --lookback-minutes 60 \
      >> /var/log/pis-shift-close.log 2>&1

Reads the canonical shared calendar (GET /api/v1/calendar/shifts), finds
shift occurrences whose end falls in [since, until] (default: now minus
lookback .. now), skips windows already frozen (unless --include-existing),
and POSTs /api/v1/snapshots/freeze with scope_type SHIFT and
emit_webhook=true. Deterministic snapshot keys + webhook event_ids make
retries safe.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

PIS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PIS_DIR))

from intelligence.calendar import closed_shifts  # noqa: E402


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"expected timezone-aware ISO timestamp, got {value!r}")
    return parsed.astimezone(timezone.utc)


def _parse_time(value) -> dtime:
    if isinstance(value, dtime):
        return value
    return dtime.fromisoformat(str(value))


def normalize_shifts(rows: list[dict]) -> list[dict]:
    """Parse JSON calendar rows (time strings) for intelligence.calendar."""
    normalized = []
    for row in rows:
        if not row.get("shift_id"):
            continue
        normalized.append({
            **row,
            "days_of_week": [int(day) for day in (row.get("days_of_week") or [])],
            "start_time": _parse_time(row["start_time"]),
            "end_time": _parse_time(row["end_time"]),
            "active": bool(row.get("active", True)),
        })
    return normalized


def _auth_headers() -> dict:
    token = (os.environ.get("PIS_API_TOKEN") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _request_json(url: str, body: dict | None = None, timeout: float = 15.0) -> dict:
    headers = _auth_headers()
    data = None
    method = "GET"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
        method = "POST"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def existing_shift_windows(api_url: str) -> set[tuple]:
    query = urllib.parse.urlencode({"scope_type": "SHIFT", "limit": 500})
    payload = _request_json(f"{api_url}/snapshots?{query}")
    windows = set()
    for row in payload.get("snapshots") or []:
        if not row.get("window_start") or not row.get("window_end"):
            continue
        windows.add((
            row["scope_id"],
            _parse_iso(row["window_start"]),
            _parse_iso(row["window_end"]),
        ))
    return windows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PIS_API_URL", "http://localhost:8001/api/v1"),
    )
    parser.add_argument(
        "--lookback-minutes", type=float, default=60.0,
        help="initial window when --since is omitted (default 60)",
    )
    parser.add_argument("--since", default=None, help="UTC ISO timestamp (default: until - lookback)")
    parser.add_argument("--until", default=None, help="UTC ISO timestamp (default: now UTC)")
    parser.add_argument("--dry-run", action="store_true", help="print freeze requests without POSTing")
    parser.add_argument(
        "--include-existing", action="store_true",
        help="re-freeze windows even if a snapshot for them already exists",
    )
    args = parser.parse_args(argv)
    api_url = args.api_url.rstrip("/")

    until = _parse_iso(args.until) if args.until else datetime.now(timezone.utc)
    since = (
        _parse_iso(args.since)
        if args.since
        else until - timedelta(minutes=args.lookback_minutes)
    )
    if since > until:
        parser.error("--since must not be after --until")

    calendar_payload = _request_json(f"{api_url}/calendar/shifts")
    shifts = normalize_shifts(calendar_payload.get("shifts") or [])
    if not shifts:
        raise SystemExit("no active shifts found in /calendar/shifts")

    closures = closed_shifts(shifts, since, until)
    existing = set() if args.include_existing else existing_shift_windows(api_url)

    frozen = 0
    for closure in closures:
        shift_id = closure["shift_id"]
        window_start = closure["window_start"]
        window_end = closure["window_end"]
        label = f"{shift_id} {window_start.isoformat()}..{window_end.isoformat()}"
        if (shift_id, window_start, window_end) in existing:
            print(f"SKIP {label} (already frozen)")
            continue
        body = {
            "scope_type": "SHIFT",
            "scope_id": shift_id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "emit_webhook": True,
        }
        if args.dry_run:
            print(f"DRY-RUN {label}: {json.dumps(body)}")
            continue
        result = _request_json(f"{api_url}/snapshots/freeze", body)
        snapshot = result.get("snapshot") or {}
        delivery = result.get("webhook") or {}
        print(
            f"FROZEN {label} key={snapshot.get('snapshot_key')} "
            f"webhook={delivery.get('status', 'not-requested')}"
        )
        frozen += 1

    if not closures:
        print(f"no shifts closed in [{since.isoformat()}, {until.isoformat()}]")
    elif not args.dry_run:
        print(f"shift-close complete: {frozen} frozen, {len(closures) - frozen} skipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
