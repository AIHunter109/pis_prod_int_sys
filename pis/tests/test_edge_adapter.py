"""Contract tests for the edge/PLC reference adapter (pure, no HTTP/DB)."""

import importlib.util
import json
from pathlib import Path

import pytest

EDGE = Path(__file__).resolve().parents[1] / "scripts" / "edge_adapter.py"


@pytest.fixture(scope="module")
def edge():
    spec = importlib.util.spec_from_file_location("edge_adapter", EDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def record(**overrides):
    base = {
        "event_type": "JOB_STARTED",
        "resource_id": "EDGE-LINE-1",
        "work_order_id": "WO-EDGE-1",
        "operation_id": "OP-EDGE-10",
        "occurred_at": "2026-12-30T14:30:00+08:00",
        "window_start": "2026-12-30T06:00:00Z",
        "window_end": "2026-12-30T14:00:00+00:00",
        "payload": {"note": "edge"},
    }
    base.update(overrides)
    return base


def test_build_event_normalizes_timestamps_and_is_deterministic(edge):
    event = edge.build_event(record())
    assert event["occurred_at"] == "2026-12-30T06:30:00+00:00"
    assert event["window_start"] == "2026-12-30T06:00:00+00:00"
    assert event["window_end"] == "2026-12-30T14:00:00+00:00"
    assert event["source_system"] == "MES"
    assert event["event_id"].startswith("EDGE:EDGE-LINE-1:JOB_STARTED:")
    assert len(event["event_id"]) <= 100
    assert event == edge.build_event(record())


def test_event_id_is_independent_of_json_key_order(edge):
    a = edge.build_event(record(payload={"a": 1, "b": 2}))
    b = edge.build_event(record(payload={"b": 2, "a": 1}))
    assert a["event_id"] == b["event_id"]


def test_event_id_changes_with_content(edge):
    base = edge.build_event(record())["event_id"]
    assert edge.build_event(record(payload={"note": "changed"}))["event_id"] != base
    assert edge.build_event(record(occurred_at="2026-12-30T06:31:00Z"))["event_id"] != base


def test_naive_timestamp_is_rejected(edge):
    with pytest.raises(ValueError, match="timezone"):
        edge.build_event(record(occurred_at="2026-12-30T06:30:00"))


def test_explicit_event_id_is_preserved_and_validated(edge):
    event = edge.build_event(record(event_id="PLC-EVT-001"))
    assert event["event_id"] == "PLC-EVT-001"
    with pytest.raises(ValueError, match="event_id"):
        edge.build_event(record(event_id="x" * 101))


def test_window_order_is_validated(edge):
    with pytest.raises(ValueError, match="window_end"):
        edge.build_event(record(
            window_start="2026-12-30T14:00:00Z",
            window_end="2026-12-30T06:00:00Z",
        ))


def test_chunked_respects_batch_size_and_bounds(edge):
    events = edge.build_events([record() for _ in range(5)])
    assert [len(chunk) for chunk in edge.chunked(events, 2)] == [2, 2, 1]
    with pytest.raises(ValueError):
        list(edge.chunked(events, 0))
    with pytest.raises(ValueError):
        list(edge.chunked(events, 1001))


def test_post_batch_sends_expected_request(edge, monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"accepted":1,"duplicates":0,"event_ids":["E"]}'

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["auth"] = request.get_header("Authorization")
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    monkeypatch.setattr(edge.urllib.request, "urlopen", fake_urlopen)
    event = edge.build_event(record())
    result = edge.post_batch("http://pis:8001/", [event], token="secret", timeout=5)
    assert result["accepted"] == 1
    assert captured["url"] == "http://pis:8001/api/v1/events"
    assert captured["auth"] == "Bearer secret"
    assert captured["body"] == {"events": [event]}


def test_load_records_supports_json_and_jsonl(edge, tmp_path):
    jsonl = tmp_path / "events.jsonl"
    jsonl.write_text(
        json.dumps(record()) + "\n\n"
        + json.dumps(record(occurred_at="2026-12-30T07:00:00Z")) + "\n"
    )
    assert len(edge.load_records(jsonl)) == 2

    array_file = tmp_path / "events.json"
    array_file.write_text(json.dumps([record()]))
    assert len(edge.load_records(array_file)) == 1

    single_file = tmp_path / "one.json"
    single_file.write_text(json.dumps(record()))
    assert len(edge.load_records(single_file)) == 1
