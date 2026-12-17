"""Ingestion of MES/APS events with event_id idempotency."""

from .routes import router
from .service import ingest_events

__all__ = ["router", "ingest_events"]