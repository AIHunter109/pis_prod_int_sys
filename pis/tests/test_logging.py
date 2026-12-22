"""Structured JSON logging formatter and request logging middleware tests."""

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from logging_config import JsonFormatter  # noqa: E402


def _record(**extra):
    record = logging.LogRecord("pis.http", logging.INFO, __file__, 10, "request", (), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_includes_request_fields():
    payload = json.loads(
        JsonFormatter().format(
            _record(method="GET", path="/x", status_code=200, duration_ms=1.23)
        )
    )
    assert payload["level"] == "INFO"
    assert payload["logger"] == "pis.http"
    assert payload["message"] == "request"
    assert payload["method"] == "GET"
    assert payload["path"] == "/x"
    assert payload["status_code"] == 200
    assert payload["duration_ms"] == 1.23
    assert "timestamp" in payload


def test_request_middleware_logs_status_and_duration(monkeypatch, caplog):
    monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(pis_api_token=""))
    monkeypatch.setattr(
        main,
        "Database",
        lambda: SimpleNamespace(ping=lambda: None),
    )
    client = TestClient(main.app)
    with caplog.at_level(logging.INFO, logger="pis.http"):
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    record = next(r for r in caplog.records if r.name == "pis.http")
    assert record.method == "GET"
    assert record.path == "/api/v1/health"
    assert record.status_code == 200
    assert record.duration_ms >= 0
