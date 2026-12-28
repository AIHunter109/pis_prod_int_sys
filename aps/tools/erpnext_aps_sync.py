"""Pure mappings for syncing ERPNext work orders and workstations into APS.

The eventual pull-sync reads ERPNext Work Order lists, fetches each detail
document for its child ``operations``, then writes only through APS CRUD APIs.
This module contains the boundary mappings and deliberately performs no I/O.
The eventual CLI uses ``MES_BASE_URL``, ``APS_BASE_URL``, ``MES_API_KEY`` /
``MES_API_SECRET`` (or ``ERPNEXT_WEBHOOK_TOKEN``), and optional ``MES_TZ``.

ERPNext site datetimes are naive wall-clock values. Convert them from the site
timezone (``MES_TZ``, default ``Asia/Kuala_Lumpur``) to naive UTC strings
because APS stores its timestamps as naive UTC.
"""

from __future__ import annotations

import datetime as dt
import math
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = dt.timezone.utc
DEFAULT_MES_TZ = "Asia/Kuala_Lumpur"

WORK_ORDER_STATUS = {
    "Draft": "Draft",
    "Submitted": "Approved",
    "Not Started": "Approved",
    "In Process": "In Progress",
    "Completed": "Done",
    "Stopped": "Approved",
}

OPERATION_STATUS = {
    "Pending": "Draft",
    "Work in Progress": "In Progress",
    "Completed": "Done",
}


def site_timezone(name: str | None = None) -> ZoneInfo:
    """Return the configured MES site timezone, defaulting to Kuala Lumpur."""
    timezone_name = (name or os.environ.get("MES_TZ") or DEFAULT_MES_TZ).strip()
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown MES_TZ timezone: {timezone_name!r}") from exc


def _site_datetime(value: str | dt.datetime, tz: ZoneInfo) -> dt.datetime:
    if isinstance(value, dt.datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ValueError(f"Expected an ISO-8601 datetime, got {type(value).__name__}")
    return parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed


def parse_site_dt(value: str, tz: ZoneInfo) -> str:
    """Convert a site-local datetime to naive UTC ISO-8601, to whole seconds."""
    parsed = _site_datetime(value, tz)
    return parsed.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds")


def _quantity(value) -> int:
    if isinstance(value, bool):
        raise ValueError("quantity must be a positive whole number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("quantity must be a positive whole number") from exc
    if not math.isfinite(number) or number <= 0 or not number.is_integer():
        raise ValueError("quantity must be a positive whole number")
    return int(number)


def op_duration(op: dict, qty: int) -> int:
    """Return the operation's total duration using the per-unit quantity policy."""
    minutes_per_unit = float(op.get("time_in_mins") or 0)
    if not math.isfinite(minutes_per_unit):
        raise ValueError("time_in_mins must be finite")
    return max(1, round(minutes_per_unit * qty))


def _warn(warnings: list[str], message: str) -> None:
    warnings.append(message)


def _fallback_due_date(wo: dict, tz: ZoneInfo, warnings: list[str]) -> str | None:
    start = wo.get("planned_start_date")
    if not start:
        return None

    total_minutes = 0.0
    for index, operation in enumerate(wo.get("operations") or [], start=1):
        try:
            minutes = float(operation.get("time_in_mins") or 0)
        except (TypeError, ValueError):
            _warn(warnings, f"{wo.get('name', '<unknown>')}: operation {index} has invalid time_in_mins")
            return None
        if not math.isfinite(minutes) or minutes < 0:
            _warn(warnings, f"{wo.get('name', '<unknown>')}: operation {index} has invalid time_in_mins")
            return None
        total_minutes += minutes

    try:
        due = _site_datetime(start, tz) + dt.timedelta(minutes=total_minutes)
    except (TypeError, ValueError, OverflowError):
        _warn(warnings, f"{wo.get('name', '<unknown>')}: invalid planned_start_date")
        return None
    return due.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds")


def work_order_row(wo: dict, *, tz: ZoneInfo, warnings: list[str]) -> dict | None:
    """Map one ERPNext Work Order detail into an APS work_orders row."""
    name = wo.get("name")
    status = wo.get("status")
    if status == "Cancelled":
        _warn(warnings, f"{name or '<unknown>'}: cancelled Work Order skipped")
        return None

    if not name:
        _warn(warnings, "Work Order without a name skipped")
        return None
    item_id = wo.get("production_item")
    if not item_id:
        _warn(warnings, f"{name}: missing production_item; Work Order skipped")
        return None

    try:
        quantity = _quantity(wo.get("qty"))
    except ValueError as exc:
        _warn(warnings, f"{name}: {exc}; Work Order skipped")
        return None

    mapped_status = WORK_ORDER_STATUS.get(status)
    if mapped_status is None:
        mapped_status = "Draft"
        _warn(warnings, f"{name}: unknown Work Order status {status!r}; using Draft")

    due_value = wo.get("planned_end_date")
    due_date = None
    if due_value:
        try:
            due_date = parse_site_dt(due_value, tz)
        except (TypeError, ValueError):
            _warn(warnings, f"{name}: invalid planned_end_date; trying fallback")

    if due_date is None:
        due_date = _fallback_due_date(wo, tz, warnings)
    if due_date is None:
        _warn(warnings, f"{name}: no usable planned end/start date; Work Order skipped")
        return None

    return {
        "id": name,
        "target_item_id": item_id,
        "quantity_to_make": quantity,
        "due_date": due_date,
        "status": mapped_status,
    }


def operation_rows(
    wo: dict,
    *,
    warnings: list[str],
    known_workstations: set[str] | None = None,
) -> list[dict]:
    """Map Work Order child operations; unknown workstation names are unassigned."""
    name = wo.get("name")
    if not name:
        _warn(warnings, "Operations for Work Order without a name skipped")
        return []
    try:
        quantity = _quantity(wo.get("qty"))
    except ValueError as exc:
        _warn(warnings, f"{name}: {exc}; operations skipped")
        return []

    rows = []
    for index, operation in enumerate(wo.get("operations") or [], start=1):
        raw_sequence = operation.get("sequence_id") or operation.get("idx") or index
        try:
            sequence = int(raw_sequence)
            if sequence <= 0:
                raise ValueError
        except (TypeError, ValueError):
            sequence = index
            _warn(warnings, f"{name}: invalid operation sequence; using {sequence}")

        operation_id = f"{name}-{sequence}"
        try:
            duration = op_duration(operation, quantity)
        except (TypeError, ValueError, OverflowError):
            duration = 1
            _warn(warnings, f"{operation_id}: invalid time_in_mins; using minimum 1 minute")

        raw_status = operation.get("status")
        status = OPERATION_STATUS.get(raw_status)
        if status is None:
            status = "Draft"
            _warn(warnings, f"{operation_id}: unknown operation status {raw_status!r}; using Draft")

        workstation = operation.get("workstation")
        resource_id = workstation
        if workstation and known_workstations is not None and workstation not in known_workstations:
            resource_id = None
            _warn(warnings, f"{operation_id}: unknown workstation {workstation!r}; leaving unassigned")

        rows.append({
            "id": operation_id,
            "work_order_id": name,
            "sequence_number": sequence,
            "duration_minutes": duration,
            "assigned_resource_id": resource_id,
            "status": status,
        })
    return rows


def dependency_rows(operations: list[dict]) -> list[dict]:
    """Create a sequential dependency chain from mapped operation rows."""
    ordered = sorted(
        operations,
        key=lambda operation: (operation["sequence_number"], operation["id"]),
    )
    return [
        {
            "upstream_op_id": upstream["id"],
            "downstream_op_id": downstream["id"],
        }
        for upstream, downstream in zip(ordered, ordered[1:])
    ]


def _is_disabled(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def resource_row(ws: dict) -> dict:
    """Map an ERPNext Workstation to an APS Machine resource row."""
    name = ws["name"]
    return {
        "id": name,
        "name": ws.get("workstation_name") or name,
        "resource_type": "Machine",
        "is_active": not _is_disabled(ws.get("disabled")),
    }


def item_row(item: dict) -> dict:
    """Map an ERPNext Item to an APS item row."""
    return {
        "id": item["name"],
        "name": item["item_name"],
        "sku": item["item_code"],
    }
