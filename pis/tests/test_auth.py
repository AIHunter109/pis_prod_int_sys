"""Inbound API token auth tests (PIS_API_TOKEN)."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402


@pytest.fixture
def client():
    main.app.dependency_overrides[main.get_database] = lambda: object()
    try:
        yield TestClient(main.app)
    finally:
        main.app.dependency_overrides.clear()


@pytest.fixture
def api_token(monkeypatch):
    def set_token(token: str) -> None:
        monkeypatch.setattr(main, "get_settings", lambda: SimpleNamespace(pis_api_token=token))

    return set_token


def test_rejects_missing_token(client, api_token):
    api_token("s3cret")
    resp = client.get("/api/v1/calendar/shifts")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert resp.json() == {"detail": "Unauthorized"}


@pytest.mark.parametrize("header", ["Bearer wrong", "Token s3cret", "Bearer", "s3cret"])
def test_rejects_invalid_authorization(client, api_token, header):
    api_token("s3cret")
    resp = client.get("/api/v1/calendar/shifts", headers={"Authorization": header})
    assert resp.status_code == 401


def test_accepts_valid_bearer_token(client, api_token, monkeypatch):
    api_token("s3cret")
    monkeypatch.setattr(main.calendar_store, "list_shifts", lambda db: [])
    resp = client.get(
        "/api/v1/calendar/shifts",
        headers={"Authorization": "Bearer s3cret"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"count": 0, "shifts": []}


def test_open_when_token_unset(client, api_token, monkeypatch):
    api_token("")
    monkeypatch.setattr(main.calendar_store, "list_shifts", lambda db: [])
    resp = client.get("/api/v1/calendar/shifts")
    assert resp.status_code == 200


def test_health_always_open(client, api_token, monkeypatch):
    api_token("s3cret")
    monkeypatch.setattr(
        main,
        "Database",
        lambda: SimpleNamespace(ping=lambda: None),
    )
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "ok"}
