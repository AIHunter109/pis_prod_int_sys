"""Query-shape tests for schedule baseline scope/window filtering (no DB)."""

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from store import baselines  # noqa: E402

UTC = timezone.utc


class FakeCursor:
    def __init__(self):
        self.sql = None
        self.params = None

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params

    def fetchall(self):
        return []


class FakeDb:
    def __init__(self):
        self.cur = FakeCursor()

    def cursor(self):
        db = self

        class _Ctx:
            def __enter__(self):
                return db.cur

            def __exit__(self, *args):
                return False

        return _Ctx()


def select_sql(*args, **kwargs):
    db = FakeDb()
    baselines.select(db, *args, **kwargs)
    return db.cur.sql, db.cur.params


def aware(hour):
    return datetime(2026, 12, 17, hour, 0, tzinfo=UTC)


def test_resource_with_window_filters_key_and_overlap():
    sql, params = select_sql("RESOURCE", "LINE-1", aware(6), aware(15))
    assert "resource_id = %s" in sql
    assert "planned_start < %s AND planned_end > %s" in sql
    assert params == ["LINE-1", aware(15), aware(6)]


def test_resource_without_window_keeps_all_rows_for_key():
    sql, params = select_sql("RESOURCE", "LINE-1")
    assert "resource_id = %s" in sql
    assert "planned_start < %s" not in sql
    assert params == ["LINE-1"]


def test_work_order_with_window_filters_overlap_too():
    sql, params = select_sql("WORK_ORDER", "WO-1", aware(6), aware(15))
    assert "work_order_id = %s" in sql
    assert "planned_start < %s AND planned_end > %s" in sql
    assert params == ["WO-1", aware(15), aware(6)]


def test_window_scope_uses_overlap_only():
    sql, params = select_sql("WINDOW", None, aware(6), aware(15))
    assert "planned_start < %s AND planned_end > %s" in sql
    assert params == [aware(15), aware(6)]

def test_capture_sql_is_idempotent_per_run_and_operation():
    sql = baselines.CAPTURE_SQL
    assert "ON CONFLICT (aps_run_id, operation_id) DO NOTHING" in sql
    assert "r.run_status = 'Success'" in sql


def test_select_keeps_only_latest_run_per_operation():
    sql, _ = select_sql("WORK_ORDER", "WO-1")
    assert "DISTINCT ON (work_order_id, operation_id)" in sql
    assert "ORDER BY work_order_id, operation_id, aps_run_id DESC NULLS LAST" in sql


def test_schema_files_declare_unique_baseline_key():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for rel in ("store/schema.sql", "postgres/init/database_schema_init.sql"):
        text = (root / rel).read_text()
        assert "uq_pis_schedule_baseline UNIQUE (aps_run_id, operation_id)" in text
