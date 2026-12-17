"""PIS (Production Intelligence System) FastAPI application.

``main`` is the entry point (``uvicorn main:app``). PIS does **not** recompute
OEE — MES owns the formula. PIS ingests MES/APS events idempotently, stores
the MES-reported OEE as a reference metric, computes schedule-vs-actual
variance against cached APS plan baselines, freezes window/shift snapshots
and pushes them to ERPNext over idempotent webhooks.
"""

import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from config import get_settings
from ingestion.routes import router as events_router
from snapshots.routes import router as snapshots_router
from store.db import Database
from summaries.routes import router as summaries_router

app = FastAPI(title="PIS Production Intelligence API")
logging.basicConfig(level=get_settings().log_level)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Bring the schema up on every start (idempotent; never destroys data)."""
    Database().ensure_schema()
    yield


app.router.lifespan_context = lifespan
app.include_router(events_router)
app.include_router(snapshots_router)
app.include_router(summaries_router)


@app.get("/api/v1/health", tags=["Operations"], summary="Liveness + database reachability")
def health() -> dict:
    db_state = "ok"
    try:
        with Database().cursor(dict_rows=False) as cur:
            cur.execute("SELECT 1")
    except Exception as exc:  # pragma: no cover - health must not crash
        db_state = f"error: {type(exc).__name__}"
    return {"status": "ok" if db_state == "ok" else "degraded", "database": db_state}


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000)