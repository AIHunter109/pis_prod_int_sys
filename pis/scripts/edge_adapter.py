#!/usr/bin/env python3
"""Reference edge/PLC event adapter for PIS.

Standard-library only. Reads JSON/JSONL records, normalizes timestamps to
explicit UTC, derives deterministic event_id values when the source omits one,
and posts batches to POST /api/v1/events. It never connects to PostgreSQL or
writes PIS tables directly.

Environment:
    PIS_API_URL     default http://localhost:8001
    PIS_API_TOKEN   optional shared bearer token
    PIS_TIMEOUT     optional seconds, default 15

Usage:
    python3 scripts/edge_adapter.py --input events.jsonl --dry-run
    PIS_API_TOKEN=... python3 scripts/edge_adapter.py --input events.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc
SOURCE_SYSTEMS = {"MES", "APS", "SYSTEM"}
MAX_BATCH_SIZE = 1000
RECORD_FIELDS = {
    "event_id",
    "source_system",
    "event_type",
    "work_order_id",
    "operation_id",
    "resource_id",
    "shift_id",
    "payload",
    "occurred_at",
    "window_start",
    "window_end",
}
LENGTH_LIMITS = {
    "event_id": 100,
    "event_type": 50,
    "work_order_id": 50,
    "operation_id": 50,
    "resource_id": 50,
    "shift_id": 50,
}


def _utc_iso(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty timezone-aware ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} is not valid ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include an explicit timezone offset")
    return parsed.astimezone(UTC).isoformat()


def _optional_text(record: dict, key: str) -> str | None:
    value = record.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string when provided")
    value = value.strip()
    limit = LENGTH_LIMITS.get(key)
    if limit is not None and len(value) > limit:
        raise ValueError(f"{key} exceeds {limit} characters")
    return value


def _event_id(event: dict) -> str:
    canonical = json.dumps(
        {k: v for k, v in event.items() if k != "event_id" and v is not None},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]
    resource = (event.get("resource_id") or "UNSCOPED")[:30]
    event_type = event["event_type"][:30]
    return f"EDGE:{resource}:{event_type}:{digest}"


def build_event(record: dict, *, default_source_system: str = "MES") -> dict:
    """Validate one edge record and return a canonical PIS event payload."""
    if not isinstance(record, dict):
        raise ValueError("each edge record must be a JSON object")
    unknown = sorted(set(record) - RECORD_FIELDS)
    if unknown:
        raise ValueError(f"unknown edge record field(s): {', '.join(unknown)}")

    event_type = record.get("event_type")
    if not isinstance(event_type, str) or not event_type.strip():
        raise ValueError("event_type must be a non-empty string")
    event_type = event_type.strip()
    if len(event_type) > 50:
        raise ValueError("event_type exceeds 50 characters")

    source_system = record.get("source_system") or default_source_system
    if not isinstance(source_system, str) or source_system not in SOURCE_SYSTEMS:
        raise ValueError(
            f"source_system must be one of {sorted(SOURCE_SYSTEMS)}, got {source_system!r}"
        )

    occurred_at = record.get("occurred_at")
    if occurred_at is None:
        raise ValueError("occurred_at is required")
    occurred_at = _utc_iso(occurred_at, "occurred_at")

    window_start = record.get("window_start")
    window_end = record.get("window_end")
    if window_start is not None:
        window_start = _utc_iso(window_start, "window_start")
    if window_end is not None:
        window_end = _utc_iso(window_end, "window_end")
    if window_start and window_end:
        if datetime.fromisoformat(window_end) < datetime.fromisoformat(window_start):
            raise ValueError("window_end must not be before window_start")

    payload = record.get("payload", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    json.dumps(payload)  # fail early on non-serialisable payloads

    event = {
        "source_system": source_system,
        "event_type": event_type,
        "occurred_at": occurred_at,
        "payload": payload,
    }
    for key in ("work_order_id", "operation_id", "resource_id", "shift_id"):
        value = _optional_text(record, key)
        if value is not None:
            event[key] = value
    if window_start is not None:
        event["window_start"] = window_start
    if window_end is not None:
        event["window_end"] = window_end

    explicit_id = record.get("event_id")
    if explicit_id is not None:
        if not isinstance(explicit_id, str) or not explicit_id.strip():
            raise ValueError("event_id must be a non-empty string when provided")
        explicit_id = explicit_id.strip()
        if len(explicit_id) > 100:
            raise ValueError("event_id exceeds 100 characters")
        event["event_id"] = explicit_id
    else:
        event["event_id"] = _event_id(event)
    return event


def build_events(records: list[dict], *, default_source_system: str = "MES") -> list[dict]:
    return [build_event(record, default_source_system=default_source_system) for record in records]


def load_records(path: str | Path) -> list[dict]:
    """Load a JSON object/array or newline-delimited JSON file of records."""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"edge input file is empty: {path}")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        records = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON on line {lineno}: {exc}") from exc
        return records
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        return [parsed]
    raise ValueError("edge input must be a JSON object, array, or JSONL records")


def chunked(events: list[dict], batch_size: int = MAX_BATCH_SIZE):
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")
    for index in range(0, len(events), batch_size):
        yield events[index:index + batch_size]


def post_batch(url: str, events: list[dict], *, token: str = "", timeout: float = 15.0) -> dict:
    """POST one batch to /api/v1/events and return the decoded response."""
    endpoint = url.rstrip("/") + "/api/v1/events"
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        endpoint,
        data=json.dumps({"events": events}).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", required=True, help="JSON/JSONL edge records file")
    parser.add_argument(
        "--url",
        default=os.environ.get("PIS_API_URL", "http://localhost:8001"),
        help="PIS base URL (default: %(default)s)",
    )
    parser.add_argument(
        "--source-system",
        choices=sorted(SOURCE_SYSTEMS),
        default="MES",
        help="default source_system when a record omits it (default: %(default)s)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=MAX_BATCH_SIZE,
        help="events per request, 1..1000 (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and print request payloads without sending",
    )
    args = parser.parse_args(argv)

    try:
        records = load_records(args.input)
        events = build_events(records, default_source_system=args.source_system)
        batches = list(chunked(events, args.batch_size))
    except (OSError, ValueError) as exc:
        print(f"edge adapter validation error: {exc}", file=sys.stderr)
        return 2

    token = os.environ.get("PIS_API_TOKEN", "")
    timeout = float(os.environ.get("PIS_TIMEOUT", "15"))
    endpoint = args.url.rstrip("/") + "/api/v1/events"

    if args.dry_run:
        for batch in batches:
            print(json.dumps({"endpoint": endpoint, "events": batch}, indent=2))
        return 0

    try:
        for batch in batches:
            result = post_batch(args.url, batch, token=token, timeout=timeout)
            print(json.dumps(result))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"edge adapter POST error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
