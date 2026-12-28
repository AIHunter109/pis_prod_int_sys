"""Contract tests for the MES OEE reporter (pure functions, no ERPNext needed)."""

import importlib.util
from pathlib import Path

import pytest

REPORTER = Path(__file__).resolve().parents[2] / "mes" / "tools" / "pis_oee_reporter.py"

pytestmark = pytest.mark.skipif(
    not REPORTER.is_file(), reason="nested mes reporter not present"
)


@pytest.fixture(scope="module")
def reporter():
    spec = importlib.util.spec_from_file_location("pis_oee_reporter", REPORTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def oee_payload(*, as_of="2026-12-17T14:00:00+00:00", oee=0.8254,
                availability=0.9, performance=0.95, quality=0.965):
    return {
        "as_of": as_of,
        "engine_version": "1.2.3",
        "stations": [
            {
                "workstation": "LINE-1",
                "oee": oee,
                "availability": availability,
                "performance": performance,
                "quality": quality,
                "good_units": 82,
                "total_units": 85,
                "rejected_units": 3,
            },
        ],
        "issues": [],
    }


def test_oee_fraction_is_converted_to_percent(reporter):
    events = reporter.build_events(oee_payload(), "2026-12-17", "2026-12-17")
    event = events[0]
    payload = event["payload"]
    assert payload["oee_pct"] == 82.54
    # A/P/Q and unit counts pass through verbatim (fractions, not percents).
    assert payload["availability"] == 0.9
    assert payload["performance"] == 0.95
    assert payload["quality"] == 0.965
    assert payload["good_units"] == 82
    assert event["event_type"] == "OEE_REPORTED"
    assert event["source_system"] == "MES"
    assert event["resource_id"] == "LINE-1"
    assert event["occurred_at"] == "2026-12-17T14:00:00+00:00"
    assert event["window_start"] == "2026-12-17T00:00:00+00:00"
    assert event["window_end"] == "2026-12-17T23:59:59+00:00"


def test_reporter_never_recomputes_oee(reporter):
    payload = oee_payload(oee=0.5, availability=0.9, performance=0.9, quality=0.9)
    events = reporter.build_events(payload, "2026-12-17", "2026-12-17")
    # 0.9*0.9*0.9 = 0.729 would be a recomputation; reported value must win.
    assert events[0]["payload"]["oee_pct"] == 50.0


def test_skips_uncalculated_and_unnamed_stations(reporter):
    payload = oee_payload()
    payload["stations"] = [
        {"workstation": "LINE-1", "oee": None},
        {"workstation": None, "oee": 0.8},
        {"workstation": "LINE-2", "oee": 0.75, "availability": 1.0,
         "performance": 1.0, "quality": 1.0},
    ]
    events = reporter.build_events(payload, "2026-12-17", "2026-12-17")
    assert [e["resource_id"] for e in events] == ["LINE-2"]
    assert events[0]["payload"]["oee_pct"] == 75.0


def test_frozen_flag_follows_window_date(reporter):
    closed = reporter.build_events(oee_payload(), "2020-01-01", "2020-01-01")
    live = reporter.build_events(oee_payload(), "2099-01-01", "2099-01-01")
    assert closed[0]["payload"]["is_frozen"] is True
    assert live[0]["payload"]["is_frozen"] is False


def test_event_id_is_content_hash_and_stable(reporter):
    first = reporter.build_events(oee_payload(), "2026-12-17", "2026-12-17")
    second = reporter.build_events(oee_payload(), "2026-12-17", "2026-12-17")
    assert [e["event_id"] for e in first] == [e["event_id"] for e in second]
    event_id = first[0]["event_id"]
    assert event_id.startswith("MES-OEE:LINE-1:2026-12-17:2026-12-17:")
    assert len(event_id.split(":")[-1]) == 10


def test_changed_measurement_or_timestamp_changes_event_id(reporter):
    def event_id(**kwargs):
        return reporter.build_events(
            oee_payload(**kwargs), "2026-12-17", "2026-12-17"
        )[0]["event_id"]

    base = event_id()
    assert len({
        base,
        event_id(oee=0.83),
        event_id(availability=0.8),
        event_id(as_of="2026-12-17T15:00:00+00:00"),
    }) == 4


def test_station_order_does_not_change_event_ids(reporter):
    payload = oee_payload()
    payload["stations"].append({"workstation": "LINE-2", "oee": 0.7})
    forward = reporter.build_events(payload, "2026-12-17", "2026-12-17")
    payload["stations"].reverse()
    backward = reporter.build_events(payload, "2026-12-17", "2026-12-17")
    assert {e["resource_id"]: e["event_id"] for e in forward} == {
        e["resource_id"]: e["event_id"] for e in backward
    }


def test_shift_stamp_is_metadata_not_identity(reporter):
    a = reporter.build_events(oee_payload(), "2026-12-17", "2026-12-17", shift_id="A")[0]
    b = reporter.build_events(oee_payload(), "2026-12-17", "2026-12-17", shift_id="B")[0]
    # Same numbers + same as_of => same event_id even when re-stamped to another
    # shift, so a re-run never double-stores the same observation at PIS.
    assert a["event_id"] == b["event_id"]
    assert a["shift_id"] == "A"
    assert b["shift_id"] == "B"


def test_new_shift_report_with_new_calculation_is_a_new_event(reporter):
    a = reporter.build_events(
        oee_payload(as_of="2026-12-17T14:00:00+00:00"),
        "2026-12-17", "2026-12-17", shift_id="A",
    )[0]
    b = reporter.build_events(
        oee_payload(as_of="2026-12-17T22:00:00+00:00"),
        "2026-12-17", "2026-12-17", shift_id="B",
    )[0]
    assert a["event_id"] != b["event_id"]
    assert b["shift_id"] == "B"


def test_shift_id_omitted_when_not_given(reporter):
    event = reporter.build_events(oee_payload(), "2026-12-17", "2026-12-17")[0]
    assert "shift_id" not in event


def test_main_cli_runs_without_workstation_flag(reporter, monkeypatch, capsys):
    # Regression: omitting --workstation left args.workstation as None and
    # main() crashed with AttributeError before ever pulling OEE.
    monkeypatch.setenv("MES_BASE_URL", "http://mes.invalid:8000")
    monkeypatch.setenv("PIS_BASE_URL", "http://pis.invalid:8001")
    monkeypatch.delenv("PIS_SHIFT_ID", raising=False)
    captured = {}

    def fake_pull(base_url, *, from_date, to_date, days, workstations):
        captured["workstations"] = workstations
        captured["days"] = days
        return oee_payload()

    monkeypatch.setattr(reporter, "pull_oee", fake_pull)
    rc = reporter.main(["--days", "1", "--dry-run"])
    assert rc == 0
    assert captured["workstations"] is None
    assert captured["days"] == 1
    assert "LINE-1" in capsys.readouterr().out
