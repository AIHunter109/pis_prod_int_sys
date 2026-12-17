"""Ingestion of MES/APS events with event_id idempotency (workflow layer)."""

from .service import ingest_events

__all__ = ["ingest_events"]
