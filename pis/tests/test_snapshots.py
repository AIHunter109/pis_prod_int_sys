"""Snapshot key determinism + representative-OEE selection (pure functions)."""

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.snapshots.service import _representative_oee, make_snapshot_key  # noqa: E402

UTC = timezone.utc


def ts(hour: int) -> datetime:
    return datetime(2026, 12, 17, hour, 0, tzinfo=UTC)


class TestSnapshotKey:
    def test_deterministic_and_stable(self):
        a = make_snapshot_key("SHIFT", "A", ts(6), ts(14))
        b = make_snapshot_key("SHIFT", "A", ts(6), ts(14))
        assert a == b
        assert a.startswith("SHIFT:A:")

    def test_different_window_different_key(self):
        a = make_snapshot_key("SHIFT", "A", ts(6), ts(14))
        b = make_snapshot_key("SHIFT", "A", ts(14), ts(22))
        assert a != b

    def test_long_scope_id_is_hashed_within_column_limit(self):
        key = make_snapshot_key("WORK_ORDER", "X" * 100, ts(6), ts(14))
        assert len(key) <= 120
        # Same inputs -> same key (still deterministic under hashing).
        assert key == make_snapshot_key("WORK_ORDER", "X" * 100, ts(6), ts(14))


class TestRepresentativeOee:
    refs = [
        {"resource_id": "LINE-1", "mes_oee_pct": 82.5},
        {"resource_id": "LINE-2", "mes_oee_pct": 61.0},
    ]

    def test_resource_scope_takes_that_resource(self):
        ref = _representative_oee(self.refs, "RESOURCE", "LINE-2")
        assert ref["mes_oee_pct"] == 61.0

    def test_resource_scope_missing_resource_is_none(self):
        assert _representative_oee(self.refs, "RESOURCE", "LINE-9") is None

    def test_single_resource_scope_stores_it(self):
        ref = _representative_oee([self.refs[0]], "WINDOW", "ALL")
        assert ref["mes_oee_pct"] == 82.5

    def test_ambiguous_multi_resource_stays_none(self):
        # PIS must not invent an average MES never reported.
        assert _representative_oee(self.refs, "WINDOW", "ALL") is None

    def test_no_references_is_none(self):
        assert _representative_oee([], "RESOURCE", "LINE-1") is None