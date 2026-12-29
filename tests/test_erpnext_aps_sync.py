import importlib.util
import json
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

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


def test_operation_duration_uses_erpnext_total_without_rescaling():
    assert erpnext_aps_sync.op_duration({"time_in_mins": 15.0}) == 15
    assert erpnext_aps_sync.op_duration({"time_in_mins": 400.0}) == 400
    assert erpnext_aps_sync.op_duration({"time_in_mins": 0}) == 1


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


def test_job_card_workstation_assigns_operation_row_with_none_workstation():
    warnings = []
    rows = erpnext_aps_sync.operation_rows(
        work_order(operations=[
            {"name": "row-hash-1", "sequence_id": 1, "time_in_mins": 15,
             "workstation": None, "status": "Pending"},
        ]),
        warnings=warnings,
        known_workstations={"WS-1"},
        job_card_workstations={"row-hash-1": "WS-1"},
    )
    assert rows[0]["assigned_resource_id"] == "WS-1"
    assert warnings == []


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


def test_erp_headers_support_api_credentials_and_webhook_token(monkeypatch):
    monkeypatch.setenv("MES_API_KEY", "api-key")
    monkeypatch.setenv("MES_API_SECRET", "api-secret")
    monkeypatch.delenv("ERPNEXT_WEBHOOK_TOKEN", raising=False)
    assert erpnext_aps_sync.erp_headers() == {
        "Authorization": "token api-key:api-secret"
    }

    monkeypatch.delenv("MES_API_KEY")
    monkeypatch.delenv("MES_API_SECRET")
    monkeypatch.setenv("ERPNEXT_WEBHOOK_TOKEN", "fallback-key:fallback-secret")
    assert erpnext_aps_sync.erp_headers() == {
        "Authorization": "token fallback-key:fallback-secret"
    }


def test_erp_get_json_encodes_structured_query_parameters(monkeypatch):
    monkeypatch.setenv("MES_API_KEY", "key")
    monkeypatch.setenv("MES_API_SECRET", "secret")
    with patch.object(erpnext_aps_sync, "_get_json", return_value={"data": []}) as get_json:
        erpnext_aps_sync._erp_get(
            "http://erp.local/",
            "/api/resource/Work Order",
            {"fields": ["name", "modified"], "filters": [["modified", ">", "2026-12-01"]]},
        )
    url = get_json.call_args.args[0]
    query = parse_qs(urlparse(url).query)
    assert json.loads(query["fields"][0]) == ["name", "modified"]
    assert json.loads(query["filters"][0]) == [["modified", ">", "2026-12-01"]]
    assert get_json.call_args.kwargs["headers"] == {
        "Authorization": "token key:secret"
    }


def test_site_timezone_uses_erpnext_setting_then_mes_tz_fallback(monkeypatch):
    with patch.object(
        erpnext_aps_sync,
        "_erp_get",
        return_value={"data": {"time_zone": "Asia/Tokyo"}},
    ):
        assert erpnext_aps_sync.site_timezone("http://erp.local").key == "Asia/Tokyo"

    monkeypatch.setenv("MES_TZ", "Asia/Kuala_Lumpur")
    with patch.object(erpnext_aps_sync, "_erp_get", side_effect=RuntimeError("offline")):
        with pytest.warns(RuntimeWarning, match="using MES_TZ"):
            assert erpnext_aps_sync.site_timezone("http://erp.local").key == "Asia/Kuala_Lumpur"


def test_list_work_orders_paginates_and_preserves_since_filter():
    page_one = [{"name": f"WO-{index}", "modified": "2026-12-01 00:00:00"} for index in range(100)]
    page_two = [{"name": "WO-100", "modified": "2026-12-02 00:00:00"}]
    with patch.object(
        erpnext_aps_sync,
        "_erp_get",
        side_effect=[{"data": page_one}, {"data": page_two}],
    ) as erp_get:
        rows = erpnext_aps_sync.list_work_orders("http://erp.local", "2026-12-01T00:00:00Z")
    assert len(rows) == 101
    assert erp_get.call_args_list[0].args[2] == {
        "fields": erpnext_aps_sync.WORK_ORDER_FIELDS,
        "limit_page_length": 100,
        "limit_start": 0,
        "filters": [["modified", ">", "2026-12-01T00:00:00Z"]],
        "order_by": "modified asc",
    }
    assert erp_get.call_args_list[1].args[2]["limit_start"] == 100


def test_pull_all_maps_in_foreign_key_order_and_tracks_raw_cursor():
    listed_work_orders = [
        {"name": "WO-1", "modified": "2026-12-01 00:00:00.000000"},
        {"name": "WO-2", "modified": "2026-12-02 00:00:00.000000"},
    ]
    details = {
            "WO-1": work_order(
                name="WO-1",
                operations=[
                    {"sequence_id": 1, "time_in_mins": 15, "workstation": "WS-1", "status": "Pending"},
                    {"sequence_id": 2, "time_in_mins": 30, "workstation": "WS-1", "status": "Pending"},
                ],
            ),
            "WO-2": work_order(
                name="WO-2",
                operations=[{"name": "op-row-2", "sequence_id": 1,
                             "time_in_mins": 10, "status": "Pending"}],
            ),
        }
    warnings = []
    metadata = {}
    with (
        patch.object(erpnext_aps_sync, "list_work_orders", return_value=listed_work_orders),
        patch.object(erpnext_aps_sync, "list_workstations", return_value=[
            {"name": "WS-1", "workstation_name": "Assembly", "disabled": 0}
        ]),
        patch.object(erpnext_aps_sync, "list_items", return_value=[
            {"name": "ITEM-1", "item_name": "Widget", "item_code": "SKU-1"}
        ]),
        patch.object(erpnext_aps_sync, "list_job_cards", return_value=[
            {"name": "JC-1", "work_order": "WO-2", "operation_id": "op-row-2",
             "workstation": "WS-1"}
        ]),
        patch.object(erpnext_aps_sync, "site_timezone", return_value=TZ),
        patch.object(erpnext_aps_sync, "get_work_order", side_effect=lambda _base, name: details[name]),
    ):
        tables = erpnext_aps_sync.pull_all(
            "http://erp.local",
            warnings=warnings,
            metadata=metadata,
        )
    assert list(tables) == [
        "resources",
        "items",
        "work_orders",
        "operations",
        "operation_dependencies",
    ]
    assert len(tables["work_orders"]) == 2
    assert len(tables["operations"]) == 3
    assert {row["id"]: row["assigned_resource_id"] for row in tables["operations"]} == {
        "WO-1-1": "WS-1",
        "WO-1-2": "WS-1",
        "WO-2-1": "WS-1",
    }
    assert tables["operation_dependencies"] == [{
        "upstream_op_id": "WO-1-1",
        "downstream_op_id": "WO-1-2",
    }]
    assert metadata["max_modified"] == "2026-12-02 00:00:00.000000"
    assert warnings == []


def test_fetch_aps_indexes_rows_by_id():
    with patch.object(
        erpnext_aps_sync,
        "_get_json",
        return_value={"count": 1, "data": [{"id": "WO-1", "quantity_to_make": 5}]},
    ) as get_json:
        rows = erpnext_aps_sync.fetch_aps("http://aps.local/", "work_orders")
    assert rows == {"WO-1": {"id": "WO-1", "quantity_to_make": 5}}
    assert get_json.call_args.args[0] == "http://aps.local/api/v1/work_orders"


def test_diff_table_normalizes_numeric_and_boolean_api_values():
    desired = [
        {"id": "WO-1", "quantity_to_make": 40, "status": "Approved"},
        {"id": "OP-1", "duration_minutes": 600, "is_active": False},
        {"id": "NEW", "quantity_to_make": 1},
    ]
    current = {
        "WO-1": {"id": "WO-1", "quantity_to_make": "40", "status": "Approved"},
        "OP-1": {"id": "OP-1", "duration_minutes": "599", "is_active": 0},
    }
    result = erpnext_aps_sync.diff_table(desired, current)
    assert result == {
        "new": [{"id": "NEW", "quantity_to_make": 1}],
        "changed": [("OP-1", {"duration_minutes": ("599", 600)})],
        "unchanged": 1,
    }


def test_dry_run_is_default_and_never_writes(tmp_path):
    state_path = tmp_path / "state.json"
    empty_tables = {table: [] for table in erpnext_aps_sync.TABLE_ORDER}
    with (
        patch.object(erpnext_aps_sync, "pull_all", return_value=empty_tables),
        patch.object(erpnext_aps_sync, "fetch_aps", return_value={}),
        patch.object(erpnext_aps_sync, "apply_table") as apply_table,
    ):
        assert erpnext_aps_sync.main([
            "--mes-url", "http://erp.local",
            "--aps-url", "http://aps.local",
            "--state", str(state_path),
        ]) == 0
        assert not state_path.exists()
        apply_table.assert_not_called()


def test_apply_posts_new_rows_and_puts_only_changed_fields(tmp_path):
    state_path = tmp_path / "state.json"
    desired = {table: [] for table in erpnext_aps_sync.TABLE_ORDER}
    desired["work_orders"] = [
        {"id": "WO-1", "target_item_id": "ITEM-1", "quantity_to_make": 40,
         "due_date": "2026-12-01T22:52:58", "status": "Approved"},
        {"id": "WO-2", "target_item_id": "ITEM-1", "quantity_to_make": 25,
         "due_date": "2026-12-01T22:52:58", "status": "Approved"},
    ]
    current = {"work_orders": {
        "WO-1": {"id": "WO-1", "target_item_id": "ITEM-1", "quantity_to_make": 10,
                 "due_date": "2026-12-01T22:52:58", "status": "Approved"},
    }}
    calls = []

    def fake_send(method, url, body):
        calls.append((method, url, body))
        return {"success": True}

    def fake_pull_all(base, since=None, *, warnings=None, metadata=None):
        if metadata is not None:
            metadata["max_modified"] = "2026-12-03 14:11:11.832466"
        return desired

    with (
        patch.object(erpnext_aps_sync, "pull_all", side_effect=fake_pull_all),
        patch.object(erpnext_aps_sync, "fetch_aps",
                     side_effect=lambda _base, table: current.get(table, {})),
        patch.object(erpnext_aps_sync, "_send_json", side_effect=fake_send),
    ):
        assert erpnext_aps_sync.main([
            "--apply",
            "--tables", "work_orders",
            "--mes-url", "http://erp.local",
            "--aps-url", "http://aps.local",
            "--state", str(state_path),
        ]) == 0

    assert calls == [
        ("POST", "http://aps.local/api/v1/work_orders", desired["work_orders"][1]),
        ("PUT", "http://aps.local/api/v1/work_orders?id_value=WO-1",
         {"quantity_to_make": 40}),
    ]
    assert not state_path.exists()  # partial --tables run never advances the cursor


def test_apply_creates_rows_and_advances_cursor_only_after_full_run(tmp_path):
    state_path = tmp_path / "state.json"
    desired = {table: [] for table in erpnext_aps_sync.TABLE_ORDER}
    desired["resources"] = [{"id": "P1-GKA-01", "name": "P1-GKA-01",
                             "resource_type": "Machine", "is_active": True}]
    desired["operation_dependencies"] = [
        {"upstream_op_id": "WO-1-1", "downstream_op_id": "WO-1-2"},
    ]
    calls = []

    def fake_send(method, url, body):
        calls.append((method, url, body))
        return {"success": True}

    def fake_pull_all(base, since=None, *, warnings=None, metadata=None):
        if metadata is not None:
            metadata["max_modified"] = "2026-12-03 14:11:11.832466"
        return desired

    with (
        patch.object(erpnext_aps_sync, "pull_all", side_effect=fake_pull_all),
        patch.object(erpnext_aps_sync, "fetch_aps", return_value={}),
        patch.object(erpnext_aps_sync, "_send_json", side_effect=fake_send),
    ):
        assert erpnext_aps_sync.main([
            "--apply",
            "--mes-url", "http://erp.local",
            "--aps-url", "http://aps.local",
            "--state", str(state_path),
        ]) == 0

    assert calls == [
        ("POST", "http://aps.local/api/v1/resources", desired["resources"][0]),
        ("POST", "http://aps.local/api/v1/operation_dependencies",
         desired["operation_dependencies"][0]),
    ]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["modified"] == "2026-12-03 14:11:11.832466"
    assert state["updated_at"].endswith("Z")


def test_apply_failure_aborts_and_keeps_cursor_unchanged(tmp_path, capsys):
    state_path = tmp_path / "state.json"
    empty_tables = {table: [] for table in erpnext_aps_sync.TABLE_ORDER}

    def fake_pull_all(base, since=None, *, warnings=None, metadata=None):
        if metadata is not None:
            metadata["max_modified"] = "2026-12-03 14:11:11.832466"
        return empty_tables

    with (
        patch.object(erpnext_aps_sync, "pull_all", side_effect=fake_pull_all),
        patch.object(erpnext_aps_sync, "fetch_aps", return_value={}),
        patch.object(erpnext_aps_sync, "apply_table",
                     side_effect=RuntimeError("APS exploded")),
    ):
        assert erpnext_aps_sync.main([
            "--apply",
            "--mes-url", "http://erp.local",
            "--aps-url", "http://aps.local",
            "--state", str(state_path),
        ]) == 1
    assert not state_path.exists()
    assert "ERPNext APS sync failed: APS exploded" in capsys.readouterr().err


def test_apply_table_aborts_when_aps_rejects_row():
    with patch.object(erpnext_aps_sync, "_send_json", return_value={"success": False}):
        with pytest.raises(RuntimeError, match="APS rejected new work_orders row"):
            erpnext_aps_sync.apply_table(
                "http://aps.local", "work_orders",
                {"new": [{"id": "WO-1", "status": "Draft"}], "changed": [], "unchanged": 0},
            )


def test_apply_table_refuses_in_place_update_of_dependency_rows():
    with pytest.raises(RuntimeError, match="cannot be updated in place"):
        erpnext_aps_sync.apply_table(
            "http://aps.local",
            "operation_dependencies",
            {"new": [], "changed": [("A|B", {"upstream_op_id": ("A", "B")})], "unchanged": 0},
        )

def test_dependency_rows_use_composite_keys_for_fetch_and_diff():
    payload = {"count": 2, "data": [
        {"upstream_op_id": "WO-1-1", "downstream_op_id": "WO-1-2"},
        {"upstream_op_id": "WO-1-2", "downstream_op_id": "WO-1-3"},
    ]}
    with patch.object(erpnext_aps_sync, "_get_json", return_value=payload):
        rows = erpnext_aps_sync.fetch_aps("http://aps.local", "operation_dependencies")
    desired = [
        {"upstream_op_id": "WO-1-1", "downstream_op_id": "WO-1-2"},
        {"upstream_op_id": "WO-1-2", "downstream_op_id": "WO-1-3"},
        {"upstream_op_id": "WO-2-1", "downstream_op_id": "WO-2-2"},
    ]
    result = erpnext_aps_sync.diff_table(desired, rows, table="operation_dependencies")
    assert len(result["new"]) == 1
    assert result["changed"] == []
    assert result["unchanged"] == 2
