"""Snapshot endpoints: freeze a window/shift, list and fetch frozen snapshots."""

from fastapi import APIRouter, Depends, HTTPException, Query

from schemas import FreezeRequest
from store.db import Database, get_database

from .service import freeze_and_maybe_emit, get_snapshot, list_snapshots

router = APIRouter(prefix="/api/v1/snapshots", tags=["Snapshots"])


@router.post("/freeze", summary="Freeze a scope/window snapshot and lock it (is_finalized)")
def freeze(request: FreezeRequest, db: Database = Depends(get_database)) -> dict:
    """Compute schedule-vs-actual variance for one scope over an explicit window,
    store the MES-reported OEE reference and freeze the result.

    Freezing the same scope + window again recomputes and updates the same
    snapshot (deterministic ``snapshot_key``); an already delivered webhook is
    never re-sent.
    """
    return freeze_and_maybe_emit(db, request)


@router.get("", summary="List snapshots (newest window first)")
def list_(
    scope_type: str | None = Query(default=None, description="WORK_ORDER | OPERATION | RESOURCE | SHIFT | WINDOW"),
    scope_id: str | None = Query(default=None),
    is_finalized: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    db: Database = Depends(get_database),
) -> dict:
    rows = list_snapshots(db, scope_type=scope_type, scope_id=scope_id,
                          is_finalized=is_finalized, limit=limit)
    return {"count": len(rows), "snapshots": rows}


@router.get("/{snapshot_key}", summary="Fetch one frozen snapshot by its key")
def get(snapshot_key: str, db: Database = Depends(get_database)) -> dict:
    snapshot = get_snapshot(db, snapshot_key)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"snapshot {snapshot_key!r} not found")
    return snapshot