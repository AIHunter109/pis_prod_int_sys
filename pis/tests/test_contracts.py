"""Contract tests: pydantic timestamp rules and webhook payload shape."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from schemas import EventBatchIn, FreezeRequest, ProductionEventIn  # noqa: E402
from webhooks.erpnext import build_headers, build_payload  # noqa: E402

UTC = timezone.utc


def aware(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 17, 6, 0, tzinfo=UTC) + timedelta(minutes=minutes)


class TestProductionEventIn:
    def test_minimal_valid_event(self):
        ev = ProductionEventIn(
            event_id="E1", source_system="MES", event_type="JOB_STARTED",
            occurred_at=aware(),
        )
        assert ev.event_id == "E1"
        assert ev.payload == {}

    def test_naive_occurred_at_rejected(self):
        with pytest.raises(ValidationError, match="timezone-aware"):
            ProductionEventIn(
                event_id="E1", source_system="MES", event_type="JOB_STARTED",
                occurred_at=datetime(2026, 12, 17, 6, 0),  # naive
            )

    def test_naive_window_rejected(self):
        with pytest.raises(ValidationError, match="timezone-aware"):
            ProductionEventIn(
                event_id="E1", source_system="MES", event_type="OEE_REPORTED",
                occurred_at=aware(), window_start=datetime(2026, 12, 17, 6, 0),
            )

    def test_window_end_before_start_rejected(self):
        with pytest.raises(ValidationError, match="window_end"):
            ProductionEventIn(
                event_id="E1", source_system="MES", event_type="OEE_REPORTED",
                occurred_at=aware(), window_start=aware(60), window_end=aware(0),
            )

    def test_unknown_source_system_rejected(self):
        with pytest.raises(ValidationError):
            ProductionEventIn(
                event_id="E1", source_system="ERP", event_type="X", occurred_at=aware(),
            )

    def test_batch_requires_at_least_one_event(self):
        with pytest.raises(ValidationError):
            EventBatchIn(events=[])


class TestFreezeRequest:
    def test_valid(self):
        req = FreezeRequest(
            scope_type="SHIFT", scope_id="A",
            window_start=aware(0), window_end=aware(480),
        )
        assert req.emit_webhook is True

    def test_inverted_window_rejected(self):
        with pytest.raises(ValidationError):
            FreezeRequest(
                scope_type="WINDOW", scope_id="W",
                window_start=aware(60), window_end=aware(0),
            )

    def test_naive_window_rejected(self):
        with pytest.raises(ValidationError, match="timezone-aware"):
            FreezeRequest(
                scope_type="WORK_ORDER", scope_id="WO-1",
                window_start=datetime(2026, 12, 17, 6, 0), window_end=aware(60),
            )


class TestWebhookPayload:
    def test_payload_is_fully_serialisable_with_explicit_timestamps(self):
        snapshot = {
            "id": 7,
            "snapshot_key": "SHIFT:A:2026-12-17T06:00:00+00:00:2026-12-17T14:00:00+00:00",
            "scope_type": "SHIFT", "scope_id": "A",
            "window_start": aware(0), "window_end": aware(480),
            "calculated_at": aware(481),
            "planned_qty": 100.0, "actual_good_qty": 80.0, "actual_scrap_qty": 5.0,
            "schedule_variance_qty": -20.0, "schedule_variance_mins": 30,
            "mes_oee_pct": 82.5,
            "summary_data": {"status_counts": {"COMPLETED": 1}},
            "is_finalized": True,
        }
        import json
        payload = build_payload("SNAPSHOT_FINALIZED:KEY", snapshot)
        # Round-trips through JSON (what goes on the wire).
        text = json.dumps(payload)
        again = json.loads(text)
        assert again["topic"] == "SNAPSHOT_FINALIZED"
        assert again["snapshot"]["mes_oee_pct"] == 82.5
        assert again["snapshot"]["window_start"] == "2026-12-17T06:00:00+00:00"
        assert again["snapshot"]["is_finalized"] is True
        assert "emitted_at" in again

    def test_none_oee_stays_none(self):
        snapshot = {"id": 1, "snapshot_key": "K", "scope_type": "WINDOW", "scope_id": "W",
                    "window_start": None, "window_end": None, "calculated_at": None,
                    "mes_oee_pct": None, "is_finalized": True}
        payload = build_payload("E", snapshot)
        assert payload["snapshot"]["mes_oee_pct"] is None


class TestWebhookHeaders:
    def test_default_headers(self):
        headers = build_headers({"event_id": "SNAPSHOT_FINALIZED:K"})
        assert headers == {"Content-Type": "application/json", "X-Event-Id": "SNAPSHOT_FINALIZED:K"}

    def test_token_adds_authorization(self):
        headers = build_headers({"event_id": "E"}, token="abc123:def456")
        assert headers["Authorization"] == "token abc123:def456"
        assert headers["X-Event-Id"] == "E"