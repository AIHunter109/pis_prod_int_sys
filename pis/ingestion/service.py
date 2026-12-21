"""Idempotent event ingestion (workflow layer — no SQL, no wire models).

``event_id`` is the dedup key: a batch replayed after a network disconnect
never double-counts. Shift ids must exist in the shared factory calendar.
"""

import logging

from store import calendar as calendar_store
from store import events as event_store
from store.db import Database

logger = logging.getLogger(__name__)


def unknown_shift_ids(known: set[str], events: list[dict]) -> list[str]:
    """Return shift ids present in events that are not in ``known``."""
    requested = {event.get("shift_id") for event in events if event.get("shift_id")}
    return sorted(requested - set(known))


def _validate_shift_ids(db: Database, events: list[dict]) -> None:
    requested = {event.get("shift_id") for event in events if event.get("shift_id")}
    if not requested:
        return
    known = calendar_store.known_shift_ids(db)
    unknown = unknown_shift_ids(known, events)
    if unknown:
        raise ValueError(
            f"unknown shift_id(s): {', '.join(unknown)} "
            f"(known: {', '.join(sorted(known)) or 'none'})"
        )


def ingest_events(db: Database, events: list[dict]) -> tuple[int, int]:
    """Store a batch of validated event rows atomically.

    Returns ``(accepted, duplicates)``. Unknown ``shift_id`` values reject the
    whole batch before any insert.
    """
    if not events:
        return 0, 0
    _validate_shift_ids(db, events)
    accepted = event_store.insert_events(db, events)
    duplicates = len(events) - accepted
    logger.info("Ingested %d event(s), %d duplicate(s) ignored", accepted, duplicates)
    return accepted, duplicates
