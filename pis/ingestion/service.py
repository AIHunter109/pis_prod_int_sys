"""Idempotent event ingestion (workflow layer — no SQL, no wire models).

``event_id`` is the dedup key: a batch replayed after a network disconnect
never double-counts. The database enforces it (unique key + ON CONFLICT);
this module only maps validated event dicts to rows and reports the counts.
Request validation happens in the interface layer (``schemas.py``).
"""

import logging

from store import events as event_store
from store.db import Database

logger = logging.getLogger(__name__)


def ingest_events(db: Database, events: list[dict]) -> tuple[int, int]:
    """Store a batch of validated event rows atomically.

    Returns ``(accepted, duplicates)``: ``accepted`` is the number of events
    newly stored, ``duplicates`` the number ignored because their ``event_id``
    was already present.
    """
    if not events:
        return 0, 0
    accepted = event_store.insert_events(db, events)
    duplicates = len(events) - accepted
    logger.info("Ingested %d event(s), %d duplicate(s) ignored", accepted, duplicates)
    return accepted, duplicates
