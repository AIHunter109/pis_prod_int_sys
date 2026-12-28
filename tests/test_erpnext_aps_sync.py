import importlib.util
from pathlib import Path

import pytest


MODULE_PATH = Path(__file__).resolve().parents[1] / "aps" / "tools" / "erpnext_aps_sync.py"
SPEC = importlib.util.spec_from_file_location("erpnext_aps_sync", MODULE_PATH)
erpnext_aps_sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(erpnext_aps_sync)

TZ = erpnext_aps_sync.ZoneInfo("Asia/Kuala_Lumpur")


def work_order(**overrides):
    row = {
        "name": "MFG-WO-2026-00001",
        "production_item": "ITEM-1",
        "qty": 40,
        "planned_end_date": "2026-12-02 06:52:58.638124",
        "planned_start_date": "2026-12-01 06:00:00",
        "status": "Not Started",
        "operations": [],
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Draft", "Draft"),
        ("Submitted", "Approved"),
        ("Not Started", "Approved"),
        ("Stopped", "Approved"),
        ("In Process", "In Progress"),
        ("Completed", "Done"),
    ],
)
def test_work_order_status_mapping(source, expected):
    warnings = []
    row = erpnext_aps_sync.work_order_row(work_order(status=source), tz=TZ, warnings=warnings)
    assert row["status"] == expected
    assert warnings == []


def test_cancelled_work_order_is_skipped_and_unknown_status_defaults_to_draft():
    warnings = []
    assert erpnext_aps_sync.work_order_row(
        work_order(status="Cancelled"), tz=TZ, warnings=warnings
    ) is None
    assert "cancelled" in warnings[0]

    warnings.clear()
    row = erpnext_aps_sync.work_order_row(
        work_order(status="Unexpected"), tz=TZ, warnings=warnings
    )
    assert row["status"] == "Draft"
    assert "unknown Work Order status" in warnings[0]


def test_site_local_datetime_converts_to_naive_utc_iso():
    assert erpnext_aps_sync.parse_site_dt(
        "2026-12-02 06:52:58.638124", TZ
    ) == "2026-12-01T22:52:58"


def test_due_date_falls_back_to_start_plus_operation_durations():
    warnings = []
    row = erpnext_aps_sync.work_order_row(
        work_order(
            planned_end_date=None,
            planned_start_date="2026-12-02 06:00:00",
            operations=[{"time_in_mins": 15}, {"time_in_mins": 30}],
        ),
        tz=TZ,
        warnings=warnings,
    )
    assert row["due_date"] == "2026-12-01T22:45:00"
    assert warnings == []


def test_operation_duration_scales_by_work_order_quantity():
    operation = {"time_in_mins": 15.0}
    assert erpnext_aps_sync.op_duration(operation, 40) == 600
    assert erpnext_aps_sync.op_duration(operation, 1) == 15


def test_operation_ids_and_dependencies_form_sequence_chain():
    operations = erpnext_aps_sync.operation_rows(
        work_order(operations=[
            {"sequence_id": 1, "time_in_mins": 15, "status": "Pending"},
            {"sequence_id": 2, "time_in_mins": 20, "status": "Work in Progress"},
            {"sequence_id": 3, "time_in_mins": 25, "status": "Completed"},
        ]),
        warnings=[],
    )
    assert [row["id"] for row in operations] == [
        "MFG-WO-2026-00001-1",
        "MFG-WO-2026-00001-2",
        "MFG-WO-2026-00001-3",
    ]
    assert [row["status"] for row in operations] == ["Draft", "In Progress", "Done"]
    assert erpnext_aps_sync.dependency_rows(operations) == [
        {
            "upstream_op_id": "MFG-WO-2026-00001-1",
            "downstream_op_id": "MFG-WO-2026-00001-2",
        },
        {
            "upstream_op_id": "MFG-WO-2026-00001-2",
            "downstream_op_id": "MFG-WO-2026-00001-3",
        },
    ]


def test_unknown_operation_status_defaults_to_draft_with_warning():
    warnings = []
    rows = erpnext_aps_sync.operation_rows(
        work_order(operations=[
            {"sequence_id": 1, "time_in_mins": 15, "status": "Unexpected"}
        ]),
        warnings=warnings,
    )
    assert rows[0]["status"] == "Draft"
    assert any("unknown operation status 'Unexpected'" in warning for warning in warnings)


def test_unknown_workstation_is_unassigned_with_warning():
    warnings = []
    rows = erpnext_aps_sync.operation_rows(
        work_order(operations=[
            {"sequence_id": 1, "time_in_mins": 15, "workstation": "WS-UNKNOWN"}
        ]),
        warnings=warnings,
        known_workstations={"WS-KNOWN"},
    )
    assert rows[0]["assigned_resource_id"] is None
    assert any("unknown workstation 'WS-UNKNOWN'" in warning for warning in warnings)


def test_disabled_workstation_maps_inactive_and_item_code_maps_to_sku():
    assert erpnext_aps_sync.resource_row({
        "name": "WS-1",
        "workstation_name": "Assembly",
        "disabled": 1,
    }) == {
        "id": "WS-1",
        "name": "Assembly",
        "resource_type": "Machine",
        "is_active": False,
    }
    assert erpnext_aps_sync.item_row({
        "name": "ITEM-1",
        "item_name": "Widget",
        "item_code": "SKU-1",
    }) == {"id": "ITEM-1", "name": "Widget", "sku": "SKU-1"}
