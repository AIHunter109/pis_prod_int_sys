"""psycopg2 access for the PIS store: UTC connections + idempotent schema bootstrap."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg2
import psycopg2.extras

from config import Settings, get_settings

logger = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


class Database:
    """Thin connection wrapper. One short-lived connection per operation.

    Sessions run in UTC so naive timestamps stored by APS (TIMESTAMP columns)
    cast unambiguously to the TIMESTAMPTZ columns PIS reads.
    """

    def __init__(self, settings: Settings | None = None):
        self._settings = settings or get_settings()

    def _connect(self) -> psycopg2.connection:
        conn = psycopg2.connect(**self._settings.database_kwargs())
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SET TIME ZONE 'UTC';")
        return conn

    @contextmanager
    def connect(self) -> Iterator[psycopg2.connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def cursor(self, dict_rows: bool = True) -> Iterator[psycopg2.extras.RealDictCursor | psycopg2.cursor]:
        """A cursor whose rows come back as dicts (RealDictCursor) by default."""
        with self.connect() as conn:
            factory = psycopg2.extras.RealDictCursor if dict_rows else None
            with conn.cursor(cursor_factory=factory) as cur:
                yield cur

    def ping(self) -> None:
        """Liveness probe: one trivial round-trip. Raises when unreachable."""
        with self.cursor(dict_rows=False) as cur:
            cur.execute("SELECT 1")

    def ensure_schema(self) -> None:
        """Apply the idempotent PIS schema (store/schema.sql).

        Safe on every start: tables that already exist are left untouched, so
        volumes initialised before the PIS schema existed are upgraded in
        place without losing ingested data.
        """
        sql = SCHEMA_FILE.read_text(encoding="utf-8")
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
        logger.info("PIS schema ensured (pis.production_events, schedule_baselines, "
                    "intelligence_snapshots, erpnext_webhooks)")


def get_database() -> Database:
    """FastAPI dependency: the process Database (connections are per-operation)."""
    return Database()