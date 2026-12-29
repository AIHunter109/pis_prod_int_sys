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

import argparse
import datetime as dt
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import warnings as pywarnings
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

JOB_CARD_FIELDS = ["name", "work_order", "operation_id", "workstation"]


def _zoneinfo(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {timezone_name!r}") from exc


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


def op_duration(op: dict) -> int:
    """Operation duration in minutes.

    ERPNext's Work Order Operation ``time_in_mins`` is already the total for
    the Work Order quantity (BOM time per unit x qty), so use it as-is.
    """
    minutes = float(op.get("time_in_mins") or 0)
    if not math.isfinite(minutes):
        raise ValueError("time_in_mins must be finite")
    return max(1, round(minutes))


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
    job_card_workstations: dict[str, str] | None = None,
) -> list[dict]:
    """Map Work Order child operations.

    Workstation resolution: the operation row's own ``workstation`` when set,
    otherwise the linked Job Card's workstation (child row ``name`` == Job
    Card ``operation_id``). Unknown workstations stay unassigned with a
    warning.
    """
    name = wo.get("name")
    if not name:
        _warn(warnings, "Operations for Work Order without a name skipped")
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
            duration = op_duration(operation)
        except (TypeError, ValueError, OverflowError):
            duration = 1
            _warn(warnings, f"{operation_id}: invalid time_in_mins; using minimum 1 minute")

        raw_status = operation.get("status")
        status = OPERATION_STATUS.get(raw_status)
        if status is None:
            status = "Draft"
            _warn(warnings, f"{operation_id}: unknown operation status {raw_status!r}; using Draft")

        row_name = operation.get("name")
        workstation = operation.get("workstation") or (
            (job_card_workstations or {}).get(row_name) if row_name else None
        )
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


TABLE_ORDER = (
    "resources",
    "items",
    "work_orders",
    "operations",
    "operation_dependencies",
)
TABLE_ALIASES = {
    "wo": "work_orders",
    "ops": "operations",
    "dependencies": "operation_dependencies",
}
TABLE_LABELS = {"operation_dependencies": "dependencies"}
TABLE_KEYS = {"operation_dependencies": ("upstream_op_id", "downstream_op_id")}
WORK_ORDER_FIELDS = [
    "name",
    "production_item",
    "qty",
    "status",
    "planned_start_date",
    "planned_end_date",
    "modified",
]
WORKSTATION_FIELDS = ["name", "workstation_name", "disabled", "workstation_type"]
ITEM_FIELDS = ["name", "item_name", "item_code"]
PAGE_LENGTH = 100

def _row_key(row: dict, key_fields: tuple[str, ...]) -> str:
    try:
        return "|".join(str(row[field]) for field in key_fields)
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"row is missing key field(s) {key_fields}") from exc

def _sync_timeout() -> float:
    value = os.environ.get("SYNC_TIMEOUT", "15")
    try:
        timeout = float(value)
    except ValueError as exc:
        raise ValueError(f"SYNC_TIMEOUT must be a positive number, got {value!r}") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(f"SYNC_TIMEOUT must be a positive number, got {value!r}")
    return timeout


def erp_headers() -> dict[str, str]:
    """Build the ERPNext token-auth header from configured credentials."""
    api_key = os.environ.get("MES_API_KEY", "").strip()
    api_secret = os.environ.get("MES_API_SECRET", "").strip()
    if api_key and api_secret:
        token = f"{api_key}:{api_secret}"
    elif api_key or api_secret:
        raise ValueError("Set both MES_API_KEY and MES_API_SECRET")
    else:
        token = os.environ.get("ERPNEXT_WEBHOOK_TOKEN", "").strip()
        if ":" not in token:
            raise ValueError(
                "Set MES_API_KEY and MES_API_SECRET, or ERPNEXT_WEBHOOK_TOKEN as key:secret"
            )
        key, secret = token.split(":", 1)
        if not key or not secret:
            raise ValueError("ERPNEXT_WEBHOOK_TOKEN must contain a non-empty key:secret pair")
    return {"Authorization": f"token {token}"}


def _get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> dict:
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=_sync_timeout() if timeout is None else timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"GET {url} failed with HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GET {url} failed: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GET {url} returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"GET {url} returned JSON that is not an object")
    return result


def _erp_get(base: str, path: str, params: dict | None = None) -> dict:
    """GET an ERPNext resource, JSON-encoding structured query parameters."""
    encoded_params = {}
    for key, value in (params or {}).items():
        encoded_params[key] = (
            json.dumps(value, separators=(",", ":"))
            if isinstance(value, (list, dict))
            else str(value)
        )
    url = f"{base.rstrip('/')}/{urllib.parse.quote(path.lstrip('/'), safe='/')}"
    if encoded_params:
        url = f"{url}?{urllib.parse.urlencode(encoded_params)}"
    return _get_json(url, headers=erp_headers())


def site_timezone(base: str) -> ZoneInfo:
    """Read the ERPNext site's timezone, falling back to ``MES_TZ`` if needed."""
    fallback_name = os.environ.get("MES_TZ", DEFAULT_MES_TZ).strip()
    try:
        response = _erp_get(
            base,
            "/api/resource/System Settings/System Settings",
            {"fields": ["time_zone"]},
        )
        timezone_name = (response.get("data") or {}).get("time_zone")
        if timezone_name:
            try:
                return _zoneinfo(timezone_name)
            except ValueError:
                if not os.environ.get("MES_TZ"):
                    raise
                pywarnings.warn(
                    f"ERPNext returned unknown timezone {timezone_name!r}; "
                    f"using MES_TZ={fallback_name!r}",
                    RuntimeWarning,
                )
        else:
            raise RuntimeError("System Settings response did not contain time_zone")
    except (RuntimeError, ValueError, TypeError) as exc:
        if not os.environ.get("MES_TZ"):
            raise
        pywarnings.warn(
            f"Could not read ERPNext site timezone ({exc}); using MES_TZ={fallback_name!r}",
            RuntimeWarning,
        )
    return _zoneinfo(fallback_name)


def _resource_list(
    base: str,
    doctype: str,
    fields: list[str],
    *,
    filters: list | None = None,
    order_by: str | None = None,
) -> list[dict]:
    rows = []
    start = 0
    while True:
        params = {
            "fields": fields,
            "limit_page_length": PAGE_LENGTH,
            "limit_start": start,
        }
        if filters:
            params["filters"] = filters
        if order_by:
            params["order_by"] = order_by
        response = _erp_get(base, f"/api/resource/{doctype}", params)
        page = response.get("data")
        if not isinstance(page, list):
            raise RuntimeError(f"ERPNext {doctype} list response did not contain a data list")
        rows.extend(page)
        if len(page) < PAGE_LENGTH:
            return rows
        start += len(page)


def list_work_orders(base: str, since: str | None = None) -> list[dict]:
    filters = [["modified", ">", since]] if since else None
    return _resource_list(
        base,
        "Work Order",
        WORK_ORDER_FIELDS,
        filters=filters,
        order_by="modified asc",
    )


def get_work_order(base: str, name: str) -> dict:
    encoded_name = urllib.parse.quote(name, safe="")
    response = _erp_get(base, f"/api/resource/Work Order/{encoded_name}")
    work_order = response.get("data")
    if not isinstance(work_order, dict):
        raise RuntimeError(f"ERPNext Work Order {name!r} response did not contain a document")
    operations = work_order.get("operations")
    if operations is not None and not isinstance(operations, list):
        raise RuntimeError(f"ERPNext Work Order {name!r} operations is not a list")
    work_order["operations"] = operations or []
    return work_order


def list_workstations(base: str) -> list[dict]:
    return _resource_list(base, "Workstation", WORKSTATION_FIELDS)


def list_job_cards(base: str) -> list[dict]:
    return _resource_list(base, "Job Card", JOB_CARD_FIELDS)


def job_card_workstations(job_cards: list[dict]) -> dict[str, dict[str, str]]:
    """Index Job Card assignments as work_order -> {operation_id: workstation}."""
    index: dict[str, dict[str, str]] = {}
    for card in job_cards:
        work_order = card.get("work_order")
        operation_id = card.get("operation_id")
        workstation = card.get("workstation")
        if work_order and operation_id and workstation:
            index.setdefault(work_order, {})[operation_id] = workstation
    return index


def list_items(base: str) -> list[dict]:
    return _resource_list(base, "Item", ITEM_FIELDS)


def pull_all(
    base: str,
    since: str | None = None,
    *,
    warnings: list[str] | None = None,
    metadata: dict | None = None,
) -> dict[str, list[dict]]:
    """Pull and map all source rows; metadata receives the maximum raw cursor."""
    warnings = warnings if warnings is not None else []
    metadata = metadata if metadata is not None else {}
    work_orders = list_work_orders(base, since)
    max_modified = max(
        (row["modified"] for row in work_orders if row.get("modified")),
        default=None,
    )
    workstations = list_workstations(base)
    items = list_items(base)
    try:
        job_cards = list_job_cards(base)
    except (RuntimeError, TypeError, ValueError) as exc:
        job_cards = []
        _warn(warnings, f"Job Card pull failed ({exc}); "
                        "falling back to Work Order operation workstation fields")
    card_workstations = job_card_workstations(job_cards)
    known_workstations = {row["name"] for row in workstations if row.get("name")}
    tz = site_timezone(base)

    tables = {
        "resources": [resource_row(row) for row in workstations],
        "items": [item_row(row) for row in items],
        "work_orders": [],
        "operations": [],
        "operation_dependencies": [],
    }

    for listed_work_order in work_orders:
        name = listed_work_order.get("name")
        if not name:
            _warn(warnings, "ERPNext returned a Work Order without a name; skipped")
            continue
        detail = get_work_order(base, name)
        mapped_work_order = work_order_row(detail, tz=tz, warnings=warnings)
        if mapped_work_order is None:
            continue
        mapped_operations = operation_rows(
            detail,
            warnings=warnings,
            known_workstations=known_workstations,
            job_card_workstations=card_workstations.get(name),
        )
        tables["work_orders"].append(mapped_work_order)
        tables["operations"].extend(mapped_operations)
        tables["operation_dependencies"].extend(dependency_rows(mapped_operations))

    metadata["max_modified"] = max_modified
    return tables


def fetch_aps(aps_base: str, table: str) -> dict[str, dict]:
    """Fetch one APS table and index its rows by its primary key."""
    path = f"{aps_base.rstrip('/')}/api/v1/{urllib.parse.quote(table, safe='')}"
    response = _get_json(path)
    rows = response.get("data")
    if not isinstance(rows, list):
        raise RuntimeError(f"APS {table} response did not contain a data list")
    key_fields = TABLE_KEYS.get(table, ("id",))
    return {_row_key(row, key_fields): row for row in rows}

def _normalize_like(value, expected):
    if expected is None:
        return value
    if isinstance(expected, bool):
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on"}:
                return True
            if normalized in {"false", "0", "no", "off"}:
                return False
        if isinstance(value, (bool, int)):
            return bool(value)
        return value
    if isinstance(expected, int) and not isinstance(expected, bool):
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return value
    if isinstance(expected, float):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            return value
    if isinstance(expected, str):
        return str(value) if value is not None else None
    return value


def diff_table(desired: list[dict], current: dict[str, dict], *, table: str = "") -> dict:
    """Classify desired rows as new, changed, or unchanged against APS rows."""
    key_fields = TABLE_KEYS.get(table, ("id",))
    new = []
    changed = []
    unchanged = 0
    for desired_row in desired:
        row_id = _row_key(desired_row, key_fields)
        current_row = current.get(row_id)
        if current_row is None:
            new.append(desired_row)
            continue
        differences = {}
        for field, new_value in desired_row.items():
            old_value = current_row.get(field)
            if _normalize_like(old_value, new_value) != _normalize_like(new_value, new_value):
                differences[field] = (old_value, new_value)
        if differences:
            changed.append((row_id, differences))
        else:
            unchanged += 1
    return {"new": new, "changed": changed, "unchanged": unchanged}


def _aps_url(aps_base: str, table: str, row_id: str | None = None) -> str:
    url = f"{aps_base.rstrip('/')}/api/v1/{urllib.parse.quote(table, safe='')}"
    if row_id is not None:
        return f"{url}?{urllib.parse.urlencode({'id_value': row_id})}"
    return url


def _send_json(method: str, url: str, body: dict) -> dict:
    """Send a JSON write request to the APS CRUD API; return the decoded response."""
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=_sync_timeout()) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"{method} {url} failed with HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {url} failed: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{method} {url} returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"{method} {url} returned JSON that is not an object")
    return result


def apply_table(aps_base: str, table: str, result: dict) -> dict[str, int]:
    """POST new rows and PUT changed rows for one table; abort on first error."""
    key_fields = TABLE_KEYS.get(table, ("id",))
    created = 0
    updated = 0
    for row in result["new"]:
        response = _send_json("POST", _aps_url(aps_base, table), row)
        if not response.get("success"):
            raise RuntimeError(
                f"APS rejected new {table} row {_row_key(row, key_fields)}: {response}"
            )
        created += 1
    for row_id, changes in result["changed"]:
        if table in TABLE_KEYS:
            raise RuntimeError(
                f"{table} rows are keyed by {key_fields} and cannot be updated in place"
            )
        payload = {field: new for field, (_old, new) in changes.items()}
        response = _send_json("PUT", _aps_url(aps_base, table, row_id), payload)
        if not response.get("success"):
            raise RuntimeError(f"APS rejected update of {table} {row_id!r}: {response}")
        updated += 1
    return {"created": created, "updated": updated}


def _read_cursor(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as state_file:
            state = json.load(state_file)
    except FileNotFoundError:
        return None
    if not isinstance(state, dict):
        raise ValueError(f"State file {path!r} must contain a JSON object")
    cursor = state.get("modified")
    if cursor is not None and not isinstance(cursor, str):
        raise ValueError(f"State file {path!r} has a non-string modified cursor")
    return cursor


def _write_cursor(path: str, cursor: str) -> None:
    state = {
        "modified": cursor,
        "updated_at": dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, indent=2, sort_keys=True)
        state_file.write("\n")
    os.replace(tmp_path, path)


def _parse_tables(values: list[str] | None) -> list[str]:
    if not values:
        return list(TABLE_ORDER)
    selected = []
    for value in values:
        for raw_name in value.split(","):
            name = raw_name.strip()
            name = TABLE_ALIASES.get(name, name)
            if name not in TABLE_ORDER:
                raise ValueError(
                    f"Unknown table {name!r}; choose from wo, ops, resources, items, dependencies"
                )
            if name not in selected:
                selected.append(name)
    return [name for name in TABLE_ORDER if name in selected]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sync ERPNext records into APS.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", dest="dry_run", default=True,
                       help="Preview the diff only (default; writes nothing).")
    modes.add_argument("--apply", action="store_true",
                       help="Write new/changed rows through the APS CRUD API.")
    parser.add_argument("--tables", nargs="+", help="Comma-separated table names or aliases.")
    parser.add_argument("--since", help="Only include Work Orders modified after this value.")
    parser.add_argument("--state", default=".aps_sync_state.json", help="Cursor state path.")
    parser.add_argument("--mes-url", default=os.environ.get("MES_BASE_URL"))
    parser.add_argument("--aps-url", default=os.environ.get("APS_BASE_URL"))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.mes_url or not args.aps_url:
        print("MES URL and APS URL are required (--mes-url/--aps-url or environment variables).", file=sys.stderr)
        return 1

    try:
        tables = _parse_tables(args.tables)
        since = args.since if args.since is not None else _read_cursor(args.state)
        warning_list = []
        metadata = {}
        desired_tables = pull_all(
            args.mes_url,
            since,
            warnings=warning_list,
            metadata=metadata,
        )
        results = {}
        for table in tables:
            current = fetch_aps(args.aps_url, table)
            result = diff_table(desired_tables[table], current, table=table)
            results[table] = result
            label = TABLE_LABELS.get(table, table)
            print(
                f"{label}: {len(result['new'])} new | "
                f"{len(result['changed'])} changed | {result['unchanged']} unchanged"
            )

        if args.apply:
            for table in tables:
                label = TABLE_LABELS.get(table, table)
                summary = apply_table(args.aps_url, table, results[table])
                print(f"applied {label}: {summary['created']} created | {summary['updated']} updated")
            if args.tables:
                print("state cursor not advanced for a partial --tables run")
            elif metadata.get("max_modified"):
                _write_cursor(args.state, metadata["max_modified"])
                print(f"state cursor advanced to {metadata['max_modified']}")

        for warning in warning_list:
            print(f"WARNING: {warning}")
        return 0
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        print(f"ERPNext APS sync failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
