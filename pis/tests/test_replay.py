"""Pure tests for the out-of-order/disconnect replay simulator."""

import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import replay_simulator  # noqa: E402

REPORTER = ROOT.parent / "mes" / "tools" / "pis_oee_reporter.py"


@pytest.mark.skipif(not REPORTER.is_file(), reason="nested mes reporter not present")
def test_reporter_content_hashed_event_ids_are_stable():
    first = replay_simulator.build_replay_events()
    second = replay_simulator.build_replay_events()
    assert [e["event_id"] for e in first] == [e["event_id"] for e in second]
    assert len({e["event_id"] for e in first}) == len(first)
    assert all(e["event_id"].startswith("MES-OEE:") for e in first)


def test_replay_batches_cover_all_unique_events_with_duplicates():
    events = [{"event_id": f"E{i}"} for i in range(4)]
    batches = replay_simulator.plan_replay_batches(events, seed=7)
    assert batches == replay_simulator.plan_replay_batches(events, seed=7)
    assert len(batches) == 3
    counts = Counter(e["event_id"] for batch in batches for e in batch)
    assert set(counts) == {f"E{i}" for i in range(4)}
    assert all(count >= 2 for count in counts.values())
    assert sum(counts.values()) > len(events)


def test_latest_oee_is_independent_of_input_order():
    newer = {
        "event_type": "OEE_REPORTED", "resource_id": "R1",
        "occurred_at": "2026-12-17T07:30:00+00:00",
        "payload": {"oee_pct": 72.0},
    }
    older = {
        "event_type": "OEE_REPORTED", "resource_id": "R1",
        "occurred_at": "2026-12-17T06:30:00+00:00",
        "payload": {"oee_pct": 61.0},
    }
    assert replay_simulator.latest_oee_by_resource([newer, older]) == {"R1": 72.0}
    assert replay_simulator.latest_oee_by_resource([older, newer]) == {"R1": 72.0}
