"""Pure data-consistency rules for PIS production events.

No database, no frappe — plain dicts in, plain dicts out, so the rules are
unit-testable and can be reused by live summaries and frozen snapshots.

Two deliberate boundaries:

- **Advisory only.** Flags never reject ingestion and never rewrite data.
  The API contract (``schemas.py``) still owns hard validation; these rules
  catch suspicious *content* that arrived through a valid envelope.
- **MES owns OEE.** ``oee_pct`` and its A/P/Q components are checked for
  plausible ranges only. PIS never recomputes the formula.

Event/baseline shapes match :mod:`intelligence.variance`:

- events: ``event_id``, ``event_type``, ``occurred_at``, ``window_start``,
  ``window_end``, ``work_order_id``, ``operation_id``, ``resource_id``,
  ``shift_id``, ``payload``.
- baselines: cached APS plan rows (``work_order_id`` / ``operation_id``).

Passing ``baselines=None`` means "no plan data available", so baseline
coverage is not judged. Passing ``baselines=[]`` means "the plan is empty",
so every execution event is reported as uncovered — the distinction matters
while APS has not run yet.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

JOB_STARTED = "JOB_STARTED"
JOB_COMPLETED = "JOB_COMPLETED"
OEE_REPORTED = "OEE_REPORTED"

EXECUTION_EVENT_TYPES = frozenset({JOB_STARTED, JOB_COMPLETED})

SEVERITY_ERROR = "ERROR"
SEVERITY_WARNING = "WARNING"

# Stable flag vocabulary: 2B/Flow may surface these codes verbatim.
NEGATIVE_QUANTITY = "NEGATIVE_QUANTITY"
INVALID_QUANTITY = "INVALID_QUANTITY"
OEE_OUT_OF_RANGE = "OEE_OUT_OF_RANGE"
OEE_COMPONENT_OUT_OF_RANGE = "OEE_COMPONENT_OUT_OF_RANGE"
EVENT_OUTSIDE_WINDOW = "EVENT_OUTSIDE_WINDOW"
STALE_EVENT = "STALE_EVENT"
UNKNOWN_WORK_ORDER = "UNKNOWN_WORK_ORDER"
UNKNOWN_OPERATION = "UNKNOWN_OPERATION"
UNKNOWN_SHIFT = "UNKNOWN_SHIFT"

FLAG_CODES = (
    NEGATIVE_QUANTITY,
    INVALID_QUANTITY,
    OEE_OUT_OF_RANGE,
    OEE_COMPONENT_OUT_OF_RANGE,
    EVENT_OUTSIDE_WINDOW,
    STALE_EVENT,
    UNKNOWN_WORK_ORDER,
    UNKNOWN_OPERATION,
    UNKNOWN_SHIFT,
)

_QUANTITY_KEYS = ("good_qty", "scrap_qty")
_OEE_COMPONENT_KEYS = ("availability", "performance", "quality")

_SCOPE_KEYS = (
    ("OPERATION", "operation_id"),
    ("WORK_ORDER", "work_order_id"),
    ("RESOURCE", "resource_id"),
    ("SHIFT", "shift_id"),
)


def _scope(event: dict) -> tuple[str | None, str | None]:
    for scope_type, key in _SCOPE_KEYS:
        value = event.get(key)
        if value:
            return scope_type, value
    return None, None


def _flag(
    code: str,
    severity: str,
    message: str,
    event: dict,
    scope_type: str | None,
    scope_id: str | None,
) -> dict:
    """One advisory flag. Shape is stable — do not rename keys casually."""
    return {
        "code": code,
        "severity": severity,
        "event_id": event.get("event_id"),
        "scope_type": scope_type,
        "scope_id": scope_id,
        "message": message,
    }


def _as_number(value: Any) -> tuple[float | None, bool]:
    """Return ``(number, ok)``; bools, NaN/inf and non-numeric strings fail.

    Callers skip ``None`` before calling this: ``None`` means "not reported",
    which is not a consistency problem.
    """
    if isinstance(value, bool):
        return None, False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, False
    if not math.isfinite(number):
        return None, False
    return number, True


def _as_datetime(value: Any) -> datetime | None:
    """Coerce DB datetimes / ISO strings to aware datetimes; naive ones fail."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo is not None else None


def check_events(
    events: list[dict],
    *,
    baselines: list[dict] | None = None,
    known_shift_ids: set[str] | None = None,
    now: datetime | None = None,
    max_event_age: timedelta | None = None,
) -> list[dict]:
    """Return advisory consistency flags for a batch of production events.

    Rules (one flag per bad value unless noted):

    - ``NEGATIVE_QUANTITY`` / ``INVALID_QUANTITY`` — ``good_qty`` / ``scrap_qty``
      present in the payload but negative or not a finite number.
    - ``OEE_OUT_OF_RANGE`` — ``oee_pct`` outside ``0..100``.
    - ``OEE_COMPONENT_OUT_OF_RANGE`` — ``availability`` / ``performance`` /
      ``quality`` outside ``0..1``.
    - ``EVENT_OUTSIDE_WINDOW`` — ``occurred_at`` outside its declared
      ``[window_start, window_end]``.
    - ``STALE_EVENT`` — ``occurred_at`` older than ``max_event_age`` relative
      to ``now`` (skipped unless both are supplied).
    - ``UNKNOWN_OPERATION`` / ``UNKNOWN_WORK_ORDER`` — execution event whose
      key has no APS baseline (skipped when ``baselines is None``).
    - ``UNKNOWN_SHIFT`` — ``shift_id`` not in ``known_shift_ids`` (skipped
      when ``known_shift_ids is None``).

    Flags are sorted deterministically so API payloads and snapshots are stable.
    """
    baseline_work_orders: set[str] | None = None
    baseline_operations: set[str] | None = None
    if baselines is not None:
        baseline_work_orders = {b["work_order_id"] for b in baselines if b.get("work_order_id")}
        baseline_operations = {b["operation_id"] for b in baselines if b.get("operation_id")}

    reference_now = _as_datetime(now)

    flags: list[dict] = []
    for event in events:
        scope_type, scope_id = _scope(event)
        payload = event.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        event_type = event.get("event_type")
        occurred = _as_datetime(event.get("occurred_at"))

        # --- quantities: physically impossible or malformed counts ---------
        for key in _QUANTITY_KEYS:
            if key not in payload or payload[key] is None:
                continue
            number, ok = _as_number(payload[key])
            if not ok:
                flags.append(_flag(
                    INVALID_QUANTITY, SEVERITY_ERROR,
                    f"{key} is not a finite number: {payload[key]!r}",
                    event, scope_type, scope_id,
                ))
            elif number < 0:
                flags.append(_flag(
                    NEGATIVE_QUANTITY, SEVERITY_ERROR,
                    f"{key} is negative ({number:g})",
                    event, scope_type, scope_id,
                ))

        # --- MES OEE reference: range only, never recomputed ---------------
        if payload.get("oee_pct") is not None:
            number, ok = _as_number(payload["oee_pct"])
            if not ok or not 0.0 <= number <= 100.0:
                shown = "not a finite number" if not ok else f"{number:g}"
                flags.append(_flag(
                    OEE_OUT_OF_RANGE, SEVERITY_WARNING,
                    f"oee_pct outside 0..100 ({shown})",
                    event, scope_type, scope_id,
                ))
        for key in _OEE_COMPONENT_KEYS:
            if payload.get(key) is None:
                continue
            number, ok = _as_number(payload[key])
            if not ok or not 0.0 <= number <= 1.0:
                shown = "not a finite number" if not ok else f"{number:g}"
                flags.append(_flag(
                    OEE_COMPONENT_OUT_OF_RANGE, SEVERITY_WARNING,
                    f"{key} outside 0..1 ({shown})",
                    event, scope_type, scope_id,
                ))

        # --- event claimed a window it does not fall inside -----------------
        window_start = _as_datetime(event.get("window_start"))
        window_end = _as_datetime(event.get("window_end"))
        if occurred and window_start and window_end:
            if not window_start <= occurred <= window_end:
                flags.append(_flag(
                    EVENT_OUTSIDE_WINDOW, SEVERITY_WARNING,
                    f"occurred_at {occurred.isoformat()} outside window "
                    f"[{window_start.isoformat()}, {window_end.isoformat()}]",
                    event, scope_type, scope_id,
                ))

        # --- delayed replay / outage burst ---------------------------------
        if reference_now and max_event_age is not None and occurred:
            if occurred < reference_now - max_event_age:
                flags.append(_flag(
                    STALE_EVENT, SEVERITY_WARNING,
                    f"occurred_at {occurred.isoformat()} is older than {max_event_age}",
                    event, scope_type, scope_id,
                ))

        # --- execution event with no plan behind it ------------------------
        if event_type in EXECUTION_EVENT_TYPES and baselines is not None:
            operation_id = event.get("operation_id")
            work_order_id = event.get("work_order_id")
            if operation_id and operation_id not in baseline_operations:
                flags.append(_flag(
                    UNKNOWN_OPERATION, SEVERITY_WARNING,
                    f"operation_id {operation_id!r} has no APS schedule baseline",
                    event, scope_type, scope_id,
                ))
            elif work_order_id and work_order_id not in baseline_work_orders:
                flags.append(_flag(
                    UNKNOWN_WORK_ORDER, SEVERITY_WARNING,
                    f"work_order_id {work_order_id!r} has no APS schedule baseline",
                    event, scope_type, scope_id,
                ))

        # --- shift id outside the shared calendar --------------------------
        if known_shift_ids is not None:
            shift_id = event.get("shift_id")
            if shift_id and shift_id not in known_shift_ids:
                flags.append(_flag(
                    UNKNOWN_SHIFT, SEVERITY_WARNING,
                    f"shift_id {shift_id!r} is not in the active factory calendar",
                    event, scope_type, scope_id,
                ))

    flags.sort(key=lambda f: (
        f["code"],
        str(f["event_id"] or ""),
        f["scope_type"] or "",
        f["scope_id"] or "",
        f["message"],
    ))
    return flags
