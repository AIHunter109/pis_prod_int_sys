#!/usr/bin/env python3
"""Out-of-order/disconnect replay simulator for PIS ingestion.

Builds OEE events using the MES reporter's content-hashed ``event_id`` logic
(``mes/tools/pis_oee_reporter.py``), then fires shuffled + duplicated batches
(including a simulated disconnect and full replay) at PIS. Verifies store
invariants via the API + database:

- every new event_id is stored exactly once,
- replaying everything reports accepted=0 / duplicates=N,
- the latest MES OEE per resource is chosen by occurred_at, not arrival order.

Run on the host with the PIS stack up (API on localhost:8001, Postgres on
localhost:5432) using the PIS venv. Env overrides: POSTGRES_* and PIS_API_URL.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

PIS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PIS_DIR.parent
DEFAULT_REPORTER = REPO_ROOT / "mes" / "tools" / "pis_oee_reporter.py"
DEFAULT_DATE = "2026-12-17"

sys.path.insert(0, str(PIS_DIR))
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_USER", "postgresUser")
os.environ.setdefault("POSTGRES_PASSWORD", "postgresPass")
os.environ.setdefault("POSTGRES_DB", "postgresDB")

from config import Settings  # noqa: E402
from store import events as event_store  # noqa: E402
from store.db import Database  # noqa: E402


def load_reporter(path: str | Path | None = None):
    reporter_path = Path(path or os.environ.get("MES_REPORTER") or DEFAULT_REPORTER)
    if not reporter_path.is_file():
        raise FileNotFoundError(f"MES reporter not found: {reporter_path}")
    spec = importlib.util.spec_from_file_location("pis_oee_reporter", reporter_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load MES reporter: {reporter_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_replay_events(
    reporter_path: str | Path | None = None,
    *,
    date: str = DEFAULT_DATE,
    prefix: str = "SIM-LINE",
) -> list[dict]:
    """Deterministic events for two resources at two report times.

    ``event_id`` comes verbatim from the reporter's content-hash logic.
    """
    reporter = load_reporter(reporter_path)
    events: list[dict] = []
    reports = [
        (f"{date}T06:30:00+00:00", {"1": 0.8253, "2": 0.6100}),
        (f"{date}T07:30:00+00:00", {"1": 0.8500, "2": 0.7200}),
    ]
    for as_of, values in reports:
        oee = {
            "as_of": as_of,
            "engine_version": "replay-sim",
            "stations": [
                {
                    "workstation": f"{prefix}-1",
                    "oee": values["1"],
                    "availability": 0.95,
                    "performance": 0.90,
                    "quality": 0.965,
                    "good_units": 80,
                    "total_units": 85,
                    "rejected_units": 5,
                },
                {
                    "workstation": f"{prefix}-2",
                    "oee": values["2"],
                    "availability": 0.90,
                    "performance": 0.85,
                    "quality": 0.97,
                    "good_units": 60,
                    "total_units": 65,
                    "rejected_units": 5,
                },
            ],
        }
        events.extend(reporter.build_events(oee, date, date))
    return events


def plan_replay_batches(events: list[dict], seed: int = 42) -> list[list[dict]]:
    """Shuffled batches with overlap/duplicates and a final full replay.

    Batch 1 = shuffled first half + one duplicate; batch 2 = the rest + one
    duplicate + one from batch 1 (overlap across simulated reconnect); batch
    3 = every event again in a fresh shuffle (disconnect replay).
    """
    if len(events) < 2:
        raise ValueError("need at least two events to build replay batches")
    rng = random.Random(seed)
    shuffled = list(events)
    rng.shuffle(shuffled)
    mid = len(shuffled) // 2
    first = shuffled[:mid] + [shuffled[0]]
    second = shuffled[mid:] + [shuffled[-1], shuffled[0]]
    replay = list(events)
    rng.shuffle(replay)
    replay.append(replay[0])
    return [first, second, replay]


def latest_oee_by_resource(events: list[dict]) -> dict[str, float | None]:
    latest: dict[str, tuple[datetime, float | None]] = {}
    for event in events:
        if event.get("event_type") != "OEE_REPORTED":
            continue
        resource = event["resource_id"]
        occurred = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        value = event.get("payload", {}).get("oee_pct")
        if resource not in latest or occurred > latest[resource][0]:
            latest[resource] = (occurred, value)
    return {resource: value for resource, (_, value) in latest.items()}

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


def _post_events(api_url: str, events: list[dict]) -> dict:
    return _request_json(f"{api_url}/events", {"events": events})


def _check(name: str, condition: bool, detail: str = "") -> None:
    print(("PASS" if condition else "FAIL"), name, detail)
    if not condition:
        raise SystemExit(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PIS_API_URL", "http://localhost:8001/api/v1"),
    )
    parser.add_argument("--date", default=DEFAULT_DATE, help="YYYY-MM-DD event date")
    parser.add_argument("--prefix", default="SIM-LINE", help="workstation name prefix")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--reporter", default=None, help="path to mes/tools/pis_oee_reporter.py"
    )
    parser.add_argument("--dry-run", action="store_true", help="print replay plan only")
    args = parser.parse_args(argv)
    api_url = args.api_url.rstrip("/")

    events = build_replay_events(args.reporter, date=args.date, prefix=args.prefix)
    unique_ids = [e["event_id"] for e in events]
    assert len(unique_ids) == len(set(unique_ids)), "reporter produced duplicate event_ids"
    batches = plan_replay_batches(events, args.seed)

    if args.dry_run:
        print(json.dumps({
            "unique_events": len(events),
            "batches": [[e["event_id"] for e in batch] for batch in batches],
            "latest_oee": latest_oee_by_resource(events),
        }, indent=2))
        return 0

    for number, batch in enumerate(batches, start=1):
        result = _post_events(api_url, batch)
        _check(
            f"batch {number}: accepted + duplicates == sent",
            result.get("accepted", -1) + result.get("duplicates", -1) == len(batch)
            and result.get("event_ids") == [e["event_id"] for e in batch],
            f"accepted={result.get('accepted')} duplicates={result.get('duplicates')} "
            f"sent={len(batch)}",
        )

    final = _post_events(api_url, events)
    _check(
        "full replay accepted=0",
        final.get("accepted") == 0 and final.get("duplicates") == len(events),
        str(final),
    )

    db = Database(Settings())
    stored = Counter(
        e["event_id"]
        for e in event_store.select_events(db)
        if e["event_id"] in set(unique_ids)
    )
    _check(
        "each event_id stored exactly once",
        set(stored) == set(unique_ids) and all(count == 1 for count in stored.values()),
        str(dict(stored)),
    )

    for resource, expected in latest_oee_by_resource(events).items():
        url = f"{api_url}/summary/oee-reference?" + urllib.parse.urlencode(
            {"resource_id": resource}
        )
        summary = _request_json(url)
        refs = summary.get("references") or []
        got = refs[0].get("mes_oee_pct") if refs else None
        ok = (
            len(refs) == 1
            and got is not None
            and abs(float(got) - float(expected)) < 1e-6
        )
        _check(
            f"latest OEE for {resource} independent of arrival order",
            ok,
            f"got={got} expected={expected}",
        )
    print("OUT-OF-ORDER REPLAY E2E DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
