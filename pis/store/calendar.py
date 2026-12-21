"""Repository for the canonical shared factory calendar."""

from store.db import Database

SELECT_SHIFTS_SQL = """
SELECT shift_id, name, days_of_week, start_time, end_time, active
FROM factory.shift_calendar
ORDER BY shift_id
"""


def list_shifts(db: Database) -> list[dict]:
    with db.cursor() as cur:
        cur.execute(SELECT_SHIFTS_SQL)
        return [dict(row) for row in cur.fetchall()]


def known_shift_ids(db: Database) -> set[str]:
    return {row["shift_id"] for row in list_shifts(db) if row.get("active", True)}
