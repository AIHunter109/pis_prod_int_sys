"""Live summary endpoints for Frappe Flow @tools.

All endpoints are plain JSON GETs — a Frappe Flow tool calls them over HTTP
and receives one deterministic object. Nothing here is frozen: for a locked
number, freeze a snapshot instead (``POST /api/v1/snapshots/freeze``) and read
it back from ``/api/v1/snapshots``.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from analytics.summary import build_summary
from analytics.queries import load_events
from analytics.variance import extract_oee_reference, top_downtime_reasons
from store.db import Database, get_database

router = APIRouter(prefix="/api/v1/summary", tags=["Summaries"])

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
    window_start=Query(default=None, description="UTC ISO-8601, e.g. 2026-12-17T06:00:00+00:00"),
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


@router.get("/schedule-variance", summary="Live schedule-vs-actual variance for a scope")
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
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    return build_summary(db, resolved_type, resolved_id, window_start, window_end)


@router.get("/oee-reference", summary="Latest MES-reported OEE per resource (reference only)")
def oee_reference(
    resource_id: str | None = Query(default=None, max_length=50),
    db: Database = Depends(get_database),
) -> dict:
    """MES owns the OEE formula; PIS stores what MES reports (``OEE_REPORTED``
    events) and serves the latest per resource. ``None`` values mean MES could
    not calculate that ratio — PIS never fills them in."""
    events = load_events(db, "RESOURCE", resource_id)
    references = extract_oee_reference(events, resource_id=resource_id)
    return {"count": len(references), "references": references}


@router.get("/downtime", summary="Downtime loss Pareto (reason -> seconds + share)")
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
    scope_type = "RESOURCE" if resource_id else None
    events = load_events(db, scope_type, resource_id, until=window_end)
    if window_start:
        events = [e for e in events if e["occurred_at"] >= window_start]
    return {"limit": limit, "reasons": top_downtime_reasons(events, limit=limit)}


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)