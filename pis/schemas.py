"""Request/response models for the PIS API.

Every timestamp on the wire is explicit UTC ISO-8601 — the PIS timestamp
contract (never rely on implicit arrival time):

- ``event_id``: unique/deterministic key per event so retries after a
  disconnect never double-count.
- ``occurred_at``: when the underlying shop-floor event actually happened.
- ``window_start`` / ``window_end`` + ``shift_id``: exact bounds and shift a
  summary or snapshot covers.
- ``calculated_at`` + ``is_frozen``: when a summary was computed and whether
  the window is locked (``true``) or still live (``false``).
- ``emitted_at``: when a webhook was sent (set by the emitter, not the client).

Naive datetimes are rejected: every timestamp must carry an explicit offset.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

SourceSystem = Literal["MES", "APS", "SYSTEM"]
ScopeType = Literal["WORK_ORDER", "OPERATION", "RESOURCE", "SHIFT", "WINDOW"]


def _require_aware(value: datetime | None, name: str) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise ValueError(
            f"{name} must be timezone-aware UTC ISO-8601, e.g. 2026-12-17T06:00:00+00:00"
        )
    return value


class ProductionEventIn(BaseModel):
    """One execution/schedule event as sent by MES, APS or the simulator."""

    event_id: str = Field(
        min_length=1,
        max_length=100,
        description="Caller-generated idempotency key; duplicates are ignored on ingest.",
    )
    source_system: SourceSystem
    event_type: str = Field(
        min_length=1,
        max_length=50,
        description="e.g. JOB_STARTED, JOB_COMPLETED, DOWNTIME_LOGGED, OEE_REPORTED.",
    )
    work_order_id: str | None = Field(default=None, max_length=50)
    operation_id: str | None = Field(default=None, max_length=50)
    resource_id: str | None = Field(
        default=None,
        max_length=50,
        description="Workstation / resource the event belongs to.",
    )
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description="Normalized metrics: good/scrap qty, downtime reason, MES OEE, ...",
    )
    occurred_at: datetime
    window_start: datetime | None = None
    window_end: datetime | None = None
    shift_id: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def _check_timestamps(self) -> "ProductionEventIn":
        _require_aware(self.occurred_at, "occurred_at")
        _require_aware(self.window_start, "window_start")
        _require_aware(self.window_end, "window_end")
        if self.window_start and self.window_end and self.window_end < self.window_start:
            raise ValueError("window_end must not be before window_start")
        return self


class EventBatchIn(BaseModel):
    events: list[ProductionEventIn] = Field(min_length=1, max_length=1000)


class EventBatchOut(BaseModel):
    accepted: int = Field(description="Events newly stored (not seen before).")
    duplicates: int = Field(description="Events ignored because their event_id was already stored.")
    event_ids: list[str] = Field(description="All event_ids in the batch, in order.")


class FreezeRequest(BaseModel):
    """Freeze a window/shift snapshot for one scope and lock it (is_finalized)."""

    scope_type: ScopeType
    scope_id: str = Field(min_length=1, max_length=100)
    window_start: datetime
    window_end: datetime
    emit_webhook: bool = Field(
        default=True,
        description="Push the finalized snapshot to ERPNext (no-op when no webhook URL is configured).",
    )

    @model_validator(mode="after")
    def _check_window(self) -> "FreezeRequest":
        _require_aware(self.window_start, "window_start")
        _require_aware(self.window_end, "window_end")
        if self.window_end < self.window_start:
            raise ValueError("window_end must not be before window_start")
        return self