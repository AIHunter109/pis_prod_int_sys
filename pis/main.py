"""PIS (Production Intelligence System) — Layer 1: the interface.

``main`` is the entry point (``uvicorn main:app``) and owns every HTTP route:
validation, status codes and thin handlers only. Business workflows live in
``ingestion/`` / ``intelligence/`` / ``webhooks/``; all SQL lives in ``store/``.

PIS does **not** recompute OEE — MES owns the formula. PIS ingests MES/APS
events idempotently, stores the MES-reported OEE as a reference metric,
computes schedule-vs-actual variance against cached APS plan baselines,
freezes window/shift snapshots and pushes them to ERPNext over idempotent
webhooks.
"""

import logging
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from config import get_settings
from logging_config import configure_logging
from ingestion.service import ingest_events
from intelligence.snapshots.service import freeze_and_maybe_emit, get_snapshot, list_snapshots
from intelligence.summaries.service import build_summary, downtime_summary, oee_reference_summary
from intelligence.schedule import build_current_schedule
from schemas import EventBatchIn, EventBatchOut, FreezeRequest
from store import calendar as calendar_store
from store.db import Database, get_database

app = FastAPI(title="PIS Production Intelligence API")

configure_logging(get_settings().log_level)
logger = logging.getLogger("pis.http")
PUBLIC_API_PATHS = {"/api/v1/health"}


@app.middleware("http")
async def require_api_token(request: Request, call_next):
    """Enforce shared-token auth on /api/v1/* when PIS_API_TOKEN is set.

    Health stays open so container health checks work without credentials.
    Every other API route requires ``Authorization: Bearer <token>``.
    """
    expected = get_settings().pis_api_token
    path = request.url.path
    is_api = path == "/api/v1" or path.startswith("/api/v1/")
    if expected and is_api and path not in PUBLIC_API_PATHS:
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        supplied = credential.strip()
        if (
            scheme.lower() != "bearer"
            or not supplied
            or not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
        ):
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )
    return await call_next(request)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Emit one structured access log line per request (no headers/tokens)."""
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "request_failed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status_code": 500,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        )
        raise
    logger.info(
        "request",
        extra={
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        },
    )
    return response

@asynccontextmanager
async def lifespan(application: FastAPI):
    """Bring the schema up on every start (idempotent; never destroys data)."""
    Database().ensure_schema()
    yield


app.router.lifespan_context = lifespan


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------

@app.get("/api/v1/health", tags=["Operations"], summary="Liveness + database reachability")
def health() -> dict:
    try:
        Database().ping()
        db_state = "ok"
    except Exception as exc:  # pragma: no cover - health must not crash
        db_state = f"error: {type(exc).__name__}"
    return {"status": "ok" if db_state == "ok" else "degraded", "database": db_state}

@app.get("/api/v1/calendar/shifts", tags=["Operations"],
         summary="Shared factory shift calendar")
def calendar_shifts(db: Database = Depends(get_database)) -> dict:
    shifts = calendar_store.list_shifts(db)
    return {"count": len(shifts), "shifts": shifts}


# --------------------------------------------------------------------------
# Ingestion (MES / APS / simulator -> PIS)
# --------------------------------------------------------------------------

@app.post("/api/v1/events", response_model=EventBatchOut, tags=["Ingestion"],
          summary="Ingest execution/schedule events idempotently")
def ingest_events_batch(batch: EventBatchIn, db: Database = Depends(get_database)) -> EventBatchOut:
    """Store a batch of production events.

    Deduplication is by ``event_id``: replaying a batch after a disconnect is
    safe — duplicates are counted and ignored, never double-stored. MES
    reports its computed OEE here as ``OEE_REPORTED`` events (PIS stores them
    as a reference metric and never recomputes the formula).
    """
    try:
        accepted, duplicates = ingest_events(db, [event.model_dump() for event in batch.events])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return EventBatchOut(
        accepted=accepted,
        duplicates=duplicates,
        event_ids=[event.event_id for event in batch.events],
    )


# --------------------------------------------------------------------------
# Snapshots: freeze a window/shift, list and fetch frozen snapshots
# --------------------------------------------------------------------------

@app.post("/api/v1/snapshots/freeze", tags=["Snapshots"],
          summary="Freeze a scope/window snapshot and lock it (is_finalized)")
def freeze(request: FreezeRequest, db: Database = Depends(get_database)) -> dict:
    """Compute schedule-vs-actual variance for one scope over an explicit window,
    store the MES-reported OEE reference and freeze the result.

    Freezing the same scope + window again recomputes and updates the same
    snapshot (deterministic ``snapshot_key``); an already delivered webhook is
    never re-sent.
    """
    try:
        return freeze_and_maybe_emit(
            db, request.scope_type, request.scope_id,
            request.window_start, request.window_end, request.emit_webhook,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

@app.get("/api/v1/snapshots", tags=["Snapshots"], summary="List snapshots (newest window first)")
def list_snapshots_endpoint(
    scope_type: str | None = Query(default=None, description="WORK_ORDER | OPERATION | RESOURCE | SHIFT | WINDOW"),
    scope_id: str | None = Query(default=None),
    is_finalized: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    db: Database = Depends(get_database),
) -> dict:
    rows = list_snapshots(db, scope_type=scope_type, scope_id=scope_id,
                          is_finalized=is_finalized, limit=limit)
    return {"count": len(rows), "snapshots": rows}


@app.get("/api/v1/snapshots/{snapshot_key}", tags=["Snapshots"],
         summary="Fetch one frozen snapshot by its key")
def get_snapshot_endpoint(snapshot_key: str, db: Database = Depends(get_database)) -> dict:
    snapshot = get_snapshot(db, snapshot_key)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"snapshot {snapshot_key!r} not found")
    return snapshot


# --------------------------------------------------------------------------
# Live summaries for Frappe Flow @tools
#
# All endpoints are plain JSON GETs — a Frappe Flow tool calls them over HTTP
# and receives one deterministic object. Nothing here is frozen: for a locked
# number, freeze a snapshot instead (``POST /api/v1/snapshots/freeze``) and
# read it back from ``GET /api/v1/snapshots``.
# --------------------------------------------------------------------------

ScopeParams = dict(
    scope_type=Query(
        default=None,
        description="WORK_ORDER | OPERATION | RESOURCE | SHIFT | WINDOW. "
                    "At most one scope key param may be given.",
    ),
    work_order_id=Query(default=None, max_length=50),
    operation_id=Query(default=None, max_length=50),
    resource_id=Query(default=None, max_length=50),
    shift_id=Query(default=None, max_length=50),
    window_start=Query(default=None, description="UTC ISO-8601, e.g. 2026-12-17T06:00:00Z"),
    window_end=Query(default=None, description="UTC ISO-8601; defaults to now"),
)


def _resolve_scope(
    scope_type: str | None,
    work_order_id: str | None,
    operation_id: str | None,
    resource_id: str | None,
    shift_id: str | None,
) -> tuple[str | None, str | None]:
    keys = {
        "WORK_ORDER": work_order_id,
        "OPERATION": operation_id,
        "RESOURCE": resource_id,
        "SHIFT": shift_id,
    }
    given = {k: v for k, v in keys.items() if v}
    if not given:
        return (scope_type, None) if scope_type else (None, None)
    if len(given) > 1:
        raise ValueError("give at most one of work_order_id / operation_id / resource_id / shift_id")
    (resolved_type, resolved_id), = given.items()
    if scope_type and scope_type not in ("WINDOW", resolved_type):
        raise ValueError(f"scope_type={scope_type} conflicts with the given key ({resolved_type})")
    return resolved_type, resolved_id


def _parse_window(window_start: datetime | None, window_end: datetime | None) -> tuple:
    for name, value in (("window_start", window_start), ("window_end", window_end)):
        if value is not None and value.tzinfo is None:
            raise ValueError(f"{name} must be timezone-aware UTC ISO-8601")
    if window_start and window_end and window_end < window_start:
        raise ValueError("window_end must not be before window_start")
    return window_start, window_end


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


@app.get("/api/v1/summary/schedule-variance", tags=["Summaries"],
         summary="Live schedule-vs-actual variance for a scope")
def schedule_variance(
    db: Database = Depends(get_database),
    scope_type: str | None = ScopeParams["scope_type"],
    work_order_id: str | None = ScopeParams["work_order_id"],
    operation_id: str | None = ScopeParams["operation_id"],
    resource_id: str | None = ScopeParams["resource_id"],
    shift_id: str | None = ScopeParams["shift_id"],
    window_start: datetime | None = ScopeParams["window_start"],
    window_end: datetime | None = ScopeParams["window_end"],
) -> dict:
    try:
        resolved_type, resolved_id = _resolve_scope(
            scope_type, work_order_id, operation_id, resource_id, shift_id)
        window_start, window_end = _parse_window(window_start, window_end)
        return build_summary(
            db, resolved_type, resolved_id, window_start, window_end,
            include_calendars=get_settings().include_calendars,
        )
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc


@app.get("/api/v1/summary/oee-reference", tags=["Summaries"],
         summary="Latest MES-reported OEE per resource (reference only)")
def oee_reference(
    resource_id: str | None = Query(default=None, max_length=50),
    db: Database = Depends(get_database),
) -> dict:
    """MES owns the OEE formula; PIS stores what MES reports (``OEE_REPORTED``
    events) and serves the latest per resource. ``None`` values mean MES could
    not calculate that ratio — PIS never fills them in."""
    return oee_reference_summary(db, resource_id=resource_id)


@app.get("/api/v1/summary/downtime", tags=["Summaries"],
         summary="Downtime loss Pareto (reason -> seconds + share)")
def downtime(
    resource_id: str | None = Query(default=None, max_length=50),
    window_start: datetime | None = Query(default=None),
    window_end: datetime | None = Query(default=None),
    limit: int = Query(default=10, ge=1, le=100),
    db: Database = Depends(get_database),
) -> dict:
    try:
        window_start, window_end = _parse_window(window_start, window_end)
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    return downtime_summary(db, resource_id=resource_id,
                            window_start=window_start, window_end=window_end, limit=limit)


@app.get("/api/v1/schedule/current", tags=["Summaries"],
         summary="Latest successful APS schedule (read-only)")
def schedule_current(
    db: Database = Depends(get_database),
    work_order_id: str | None = Query(default=None, max_length=50),
    operation_id: str | None = Query(default=None, max_length=50),
    resource_id: str | None = Query(default=None, max_length=50),
    shift_id: str | None = Query(default=None, max_length=50),
) -> dict:
    """Latest deterministic successful APS run, optionally filtered.

    Read-only PIS facade over APS: never calls the APS HTTP API and never
    writes back to APS. Live/provisional (is_frozen=false); freeze a snapshot
    if you need a locked plan.
    """
    try:
        return build_current_schedule(
            db,
            work_order_id=work_order_id,
            operation_id=operation_id,
            resource_id=resource_id,
            shift_id=shift_id,
            include_calendars=get_settings().include_calendars,
        )
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000)
