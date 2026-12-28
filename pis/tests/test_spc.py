"""Pure tests for the PIS SPC rule engine (no database)."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intelligence.spc import (  # noqa: E402
    SPC_CONTROL_LIMIT_HIGH,
    SPC_CONTROL_LIMIT_LOW,
    SPC_FLAG_CODES,
    SPC_FOUR_OF_FIVE_HIGH,
    SPC_FOUR_OF_FIVE_LOW,
    SPC_RUN_ABOVE_MEAN,
    SPC_RUN_BELOW_MEAN,
    SPC_THRESHOLD_BREACH,
    SPC_TREND_DOWN,
    SPC_TREND_UP,
    SPC_TWO_OF_THREE_HIGH,
    SPC_TWO_OF_THREE_LOW,
    check_series,
    control_limits,
    extract_series,
    rolling_stats,
    spc_flags,
)

UTC = timezone.utc


def ts(minutes: int = 0) -> datetime:
    return datetime(2026, 12, 17, 6, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def oee_event(value, occurred=None, *, event_id="EV-1", resource_id="LINE-1", payload=None):
    body = {"oee_pct": value} if payload is None else payload
    return {
        "event_id": event_id,
        "event_type": "OEE_REPORTED",
        "occurred_at": occurred or ts(),
        "resource_id": resource_id,
        "operation_id": None,
        "work_order_id": None,
        "shift_id": None,
        "payload": body,
    }


def points(values):
    return [
        {
            "event_id": f"P{i}",
            "scope_type": "RESOURCE",
            "scope_id": "LINE-1",
            "resource_id": "LINE-1",
            "occurred_at": ts(i),
            "value": float(value),
        }
        for i, value in enumerate(values)
    ]


def codes(flags):
    return [flag["code"] for flag in flags]


class TestExtractSeries:
    def test_sorts_by_time_then_event_id(self):
        events = [
            oee_event(70, ts(10), event_id="B"),
            oee_event(80, ts(0), event_id="A"),
            oee_event(75, ts(10), event_id="A"),
        ]
        series = extract_series(events, "oee_pct")
        assert [p["event_id"] for p in series] == ["A", "A", "B"]
        assert [p["value"] for p in series] == [80.0, 75.0, 70.0]

    def test_skips_missing_or_invalid_values(self):
        events = [
            oee_event(None, payload={}),
            oee_event(None, payload={"oee_pct": "n/a"}),
            oee_event(None, payload={"oee_pct": True}),
            oee_event(None, payload={"oee_pct": float("nan")}),
            oee_event("82.5", event_id="OK"),
        ]
        series = extract_series(events, "oee_pct")
        assert [p["event_id"] for p in series] == ["OK"]
        assert series[0]["value"] == 82.5

    def test_scope_precedence_and_resource(self):
        series = extract_series([oee_event(80)], "oee_pct")
        assert series[0]["scope_type"] == "RESOURCE"
        assert series[0]["scope_id"] == "LINE-1"
        assert series[0]["resource_id"] == "LINE-1"

    def test_string_timestamps_are_parsed_for_ordering(self):
        events = [
            {**oee_event(1), "occurred_at": "2026-12-17T07:00:00Z", "event_id": "LATE"},
            {**oee_event(2), "occurred_at": "2026-12-17T06:00:00+00:00", "event_id": "EARLY"},
        ]
        series = extract_series(events, "oee_pct")
        assert [p["event_id"] for p in series] == ["EARLY", "LATE"]

    def test_only_reads_requested_metric(self):
        events = [oee_event(80, payload={"availability": 0.9})]
        assert extract_series(events, "oee_pct") == []


class TestControlLimits:
    def test_needs_two_points(self):
        assert control_limits([]) is None
        assert control_limits([10]) is None

    def test_known_sample(self):
        limits = control_limits([2, 4, 4, 4, 5, 5, 7, 9])
        # mean = 5, sum of squared deviations = 32, sample variance = 32/7
        assert limits["n"] == 8
        assert limits["mean"] == pytest.approx(5.0)
        assert limits["sigma"] == pytest.approx((32 / 7) ** 0.5)
        assert limits["ucl"] == pytest.approx(5 + 3 * (32 / 7) ** 0.5)
        assert limits["lcl"] == pytest.approx(5 - 3 * (32 / 7) ** 0.5)

    def test_constant_series_has_zero_sigma(self):
        limits = control_limits([10, 10, 10])
        assert limits["sigma"] == 0.0
        assert limits["ucl"] == 10.0
        assert limits["lcl"] == 10.0

    def test_custom_k(self):
        limits = control_limits([2, 4, 4, 4, 5, 5, 7, 9], k=2.0)
        assert limits["k"] == 2.0
        assert limits["ucl"] == pytest.approx(5 + 2 * (32 / 7) ** 0.5)

    def test_ignores_non_numeric(self):
        limits = control_limits([10, None, "bad", 20])
        assert limits["n"] == 2
        assert limits["mean"] == pytest.approx(15.0)


class TestRollingStats:
    def test_window_grows_then_slides(self):
        stats = rolling_stats([1, 2, 3, 4], 3)
        assert [s["n"] for s in stats] == [1, 2, 3, 3]
        assert stats[0]["mean"] == 1.0
        assert stats[0]["variance"] is None
        assert stats[1]["mean"] == pytest.approx(1.5)
        assert stats[2]["mean"] == pytest.approx(2.0)
        assert stats[3]["mean"] == pytest.approx(3.0)
        assert stats[3]["variance"] == pytest.approx(1.0)

    def test_invalid_window_raises(self):
        with pytest.raises(ValueError):
            rolling_stats([1, 2], 0)


class TestCheckSeries:
    def test_clean_series_has_no_flags(self):
        assert check_series(points([70, 75, 72, 74, 73]), metric="oee_pct",
                            spec_limits=(50, 100)) == []

    def test_threshold_breach_low_and_high(self):
        flags = check_series(points([60, 85, 105]), metric="oee_pct",
                             spec_limits=(65, 100), run_length=None, trend_length=None)
        assert codes(flags) == [SPC_THRESHOLD_BREACH, SPC_THRESHOLD_BREACH]
        assert [f["event_id"] for f in flags] == ["P0", "P2"]
        assert "below lower spec limit" in flags[0]["message"]
        assert "above upper spec limit" in flags[1]["message"]

    def test_partial_spec_limits(self):
        high_only = check_series(points([60, 105]), metric="oee_pct",
                                 spec_limits=(None, 100), run_length=None, trend_length=None)
        assert codes(high_only) == [SPC_THRESHOLD_BREACH]
        low_only = check_series(points([60, 80]), metric="oee_pct",
                                spec_limits=(65, None), run_length=None, trend_length=None)
        assert codes(low_only) == [SPC_THRESHOLD_BREACH]

    def test_invalid_spec_limits_raise(self):
        with pytest.raises(ValueError):
            check_series(points([80]), metric="oee_pct", spec_limits=(100, 50))

    def test_above_control_limit(self):
        series = points([10, 10, 10, 10, 10, 10, 30])
        flags = check_series(series, metric="oee_pct", k=2.0,
                             run_length=None, trend_length=None)
        assert codes(flags) == [SPC_CONTROL_LIMIT_HIGH]
        assert flags[0]["event_id"] == "P6"

    def test_below_control_limit(self):
        series = points([10, 10, 10, 10, 10, 10, -10])
        flags = check_series(series, metric="oee_pct", k=2.0,
                             run_length=None, trend_length=None)
        assert codes(flags) == [SPC_CONTROL_LIMIT_LOW]
        assert flags[0]["event_id"] == "P6"

    def test_two_of_three_high(self):
        flags = check_series(points([0] * 9 + [10, 10]), metric="oee_pct",
                             run_length=None, trend_length=None)
        zone_flags = [f for f in flags if f["code"] == SPC_TWO_OF_THREE_HIGH]
        assert [f["event_id"] for f in zone_flags] == ["P10"]
        assert "2 of 3" in zone_flags[0]["message"]

    def test_two_of_three_low(self):
        flags = check_series(points([0] * 9 + [-10, -10]), metric="oee_pct",
                             run_length=None, trend_length=None)
        zone_flags = [f for f in flags if f["code"] == SPC_TWO_OF_THREE_LOW]
        assert [f["event_id"] for f in zone_flags] == ["P10"]

    def test_four_of_five_high(self):
        flags = check_series(points([0] * 5 + [10] * 4), metric="oee_pct",
                             run_length=None, trend_length=None)
        zone_flags = [f for f in flags if f["code"] == SPC_FOUR_OF_FIVE_HIGH]
        assert [f["event_id"] for f in zone_flags] == ["P8"]
        assert "4 of 5" in zone_flags[0]["message"]

    def test_four_of_five_low(self):
        flags = check_series(points([0] * 5 + [-10] * 4), metric="oee_pct",
                             run_length=None, trend_length=None)
        zone_flags = [f for f in flags if f["code"] == SPC_FOUR_OF_FIVE_LOW]
        assert [f["event_id"] for f in zone_flags] == ["P8"]

    def test_zone_rules_do_not_combine_opposite_sides(self):
        two_of_three = check_series(points([0] * 9 + [10, -10]), metric="oee_pct",
                                    run_length=None, trend_length=None)
        four_of_five = check_series(
            points([0] * 8 + [10, -10, 10, -10, 0]),
            metric="oee_pct",
            run_length=None,
            trend_length=None,
        )
        zone_codes = {
            SPC_TWO_OF_THREE_HIGH, SPC_TWO_OF_THREE_LOW,
            SPC_FOUR_OF_FIVE_HIGH, SPC_FOUR_OF_FIVE_LOW,
        }
        assert not any(flag["code"] in zone_codes for flag in two_of_three)
        assert not any(flag["code"] in zone_codes for flag in four_of_five)

    def test_zone_rules_need_at_least_two_points(self):
        flags = check_series(points([100]), metric="oee_pct")
        assert flags == []

    def test_new_rules_are_listed_in_flag_codes(self):
        assert {
            SPC_TWO_OF_THREE_HIGH, SPC_TWO_OF_THREE_LOW,
            SPC_FOUR_OF_FIVE_HIGH, SPC_FOUR_OF_FIVE_LOW,
        } <= set(SPC_FLAG_CODES)

    def test_rolling_baseline_uses_prior_points_only(self):
        series = points([10] * 10 + [100])
        flags = check_series(series, metric="oee_pct", k=2.0, baseline_window=10,
                             min_baseline=5, run_length=None, trend_length=None)
        assert codes(flags) == [SPC_CONTROL_LIMIT_HIGH]
        assert flags[0]["event_id"] == "P10"

    def test_rolling_baseline_waits_for_min_baseline(self):
        series = points([10] * 4 + [100])
        flags = check_series(series, metric="oee_pct", k=2.0, baseline_window=10,
                             min_baseline=5, run_length=None, trend_length=None)
        assert flags == []

    def test_run_above_mean(self):
        series = points([0] + [1] * 8)
        flags = check_series(series, metric="oee_pct", k=100.0,
                             run_length=8, trend_length=None)
        assert codes(flags) == [SPC_RUN_ABOVE_MEAN]
        assert flags[0]["event_id"] == "P8"

    def test_run_below_mean(self):
        series = points([2] + [1] * 8)
        flags = check_series(series, metric="oee_pct", k=100.0,
                             run_length=8, trend_length=None)
        assert codes(flags) == [SPC_RUN_BELOW_MEAN]

    def test_trend_up(self):
        flags = check_series(points([1, 2, 3, 4, 5, 6]), metric="oee_pct",
                             trend_length=6, run_length=None)
        assert codes(flags) == [SPC_TREND_UP]
        assert flags[0]["event_id"] == "P5"

    def test_trend_down(self):
        flags = check_series(points([6, 5, 4, 3, 2, 1]), metric="oee_pct",
                             trend_length=6, run_length=None)
        assert codes(flags) == [SPC_TREND_DOWN]

    def test_trend_ignores_flat_steps(self):
        flags = check_series(points([1, 2, 2, 3, 4, 5, 6]), metric="oee_pct",
                             trend_length=6, run_length=None)
        assert flags == []

    def test_invalid_rule_parameters_raise(self):
        p = points([1, 2])
        with pytest.raises(ValueError):
            check_series(p, metric="m", baseline_window=1)
        with pytest.raises(ValueError):
            check_series(p, metric="m", run_length=1)
        with pytest.raises(ValueError):
            check_series(p, metric="m", trend_length=1)


class TestSpcFlags:
    def test_extracts_events_and_orders_deterministically(self):
        events = [
            oee_event(101, ts(30), event_id="EV-B"),
            oee_event(-1, ts(0), event_id="EV-A"),
        ]
        flags = spc_flags(events, metric="oee_pct", spec_limits=(0, 100),
                          run_length=None, trend_length=None)
        assert [f["event_id"] for f in flags] == ["EV-A", "EV-B"]
        assert set(flags[0]) == {
            "code", "severity", "event_id", "scope_type", "scope_id", "message",
        }
        assert all(f["severity"] == "WARNING" for f in flags)

    def test_metric_with_no_observations_is_empty(self):
        events = [oee_event(80, payload={"availability": 0.9})]
        assert spc_flags(events, metric="oee_pct") == []
