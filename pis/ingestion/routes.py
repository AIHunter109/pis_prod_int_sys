"""Event ingestion endpoints (MES / APS / simulator -> PIS)."""

from fastapi import APIRouter, Depends

from schemas import EventBatchIn, EventBatchOut
from store.db import Database, get_database

from .service import ingest_events

router = APIRouter(prefix="/api/v1/events", tags=["Ingestion"])


@router.post("", response_model=EventBatchOut, summary="Ingest execution/schedule events idempotently")
def ingest_events_batch(batch: EventBatchIn, db: Database = Depends(get_database)) -> EventBatchOut:
    """Store a batch of production events.

    Deduplication is by ``event_id``: replaying a batch after a disconnect is
    safe — duplicates are counted and ignored, never double-stored. MES
    reports its computed OEE here as ``OEE_REPORTED`` events (PIS stores them
    as a reference metric and never recomputes the formula).
    """
    accepted, duplicates = ingest_events(db, batch.events)
    return EventBatchOut(
        accepted=accepted,
        duplicates=duplicates,
        event_ids=[e.event_id for e in batch.events],
    )