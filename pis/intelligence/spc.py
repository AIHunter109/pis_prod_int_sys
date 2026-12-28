"""Pure statistical process control (SPC) rules for PIS event series.

No database, no frappe — plain dicts in, plain dicts out, so the maths is
unit-testable and deterministic. Advisory only, like
:mod:`intelligence.consistency`: SPC flags never reject ingestion, never
rewrite data, and never recompute MES OEE (they only monitor the values
MES/APS already reported).

A *point* is one numeric observation extracted from an event payload for a
metric (e.g. ``oee_pct``, ``availability``, ``good_qty``)::

    {"event_id", "scope_type", "scope_id", "resource_id", "occurred_at", "value"}

Rules (flags use the same 6-key shape as consistency flags):

- ``SPC_THRESHOLD_BREACH``        value outside caller-provided spec limits.
- ``SPC_CONTROL_LIMIT_HIGH/LOW``  value beyond center ± k·sigma (3-sigma by
  default, sample std ddof=1). With ``baseline_window`` the limits come from
  the previous ``baseline_window`` points only, so a point cannot mask itself.
- ``SPC_RUN_ABOVE_MEAN`` / ``SPC_RUN_BELOW_MEAN``  ``run_length`` consecutive
  points strictly on one side of the center line.
- ``SPC_TREND_UP`` / ``SPC_TREND_DOWN``  ``trend_length`` consecutive strictly
  monotonic points.
- ``SPC_TWO_OF_THREE_HIGH/LOW``  at least 2 of the trailing 3 points beyond
  ±2 sigma on the same side of the center line.
- ``SPC_FOUR_OF_FIVE_HIGH/LOW``  at least 4 of the trailing 5 points beyond
  ±1 sigma on the same side of the center line.

Run/trend and zone rules emit at the point that completes the matching
pattern. The center line for run and zone rules is the overall series mean;
control limits are overall by default, or trailing-prior-window when
``baseline_window`` is set.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from intelligence.consistency import SEVERITY_WARNING

SPC_THRESHOLD_BREACH = "SPC_THRESHOLD_BREACH"
SPC_CONTROL_LIMIT_HIGH = "SPC_CONTROL_LIMIT_HIGH"
SPC_CONTROL_LIMIT_LOW = "SPC_CONTROL_LIMIT_LOW"
SPC_RUN_ABOVE_MEAN = "SPC_RUN_ABOVE_MEAN"
SPC_RUN_BELOW_MEAN = "SPC_RUN_BELOW_MEAN"
SPC_TREND_UP = "SPC_TREND_UP"
SPC_TREND_DOWN = "SPC_TREND_DOWN"
SPC_TWO_OF_THREE_HIGH = "SPC_TWO_OF_THREE_HIGH"
SPC_TWO_OF_THREE_LOW = "SPC_TWO_OF_THREE_LOW"
SPC_FOUR_OF_FIVE_HIGH = "SPC_FOUR_OF_FIVE_HIGH"
SPC_FOUR_OF_FIVE_LOW = "SPC_FOUR_OF_FIVE_LOW"

SPC_FLAG_CODES = (
    SPC_THRESHOLD_BREACH,
    SPC_CONTROL_LIMIT_HIGH,
    SPC_CONTROL_LIMIT_LOW,
    SPC_RUN_ABOVE_MEAN,
    SPC_RUN_BELOW_MEAN,
    SPC_TREND_UP,
    SPC_TREND_DOWN,
    SPC_TWO_OF_THREE_HIGH,
    SPC_TWO_OF_THREE_LOW,
    SPC_FOUR_OF_FIVE_HIGH,
    SPC_FOUR_OF_FIVE_LOW,
)

DEFAULT_K = 3.0
DEFAULT_RUN_LENGTH = 8
DEFAULT_TREND_LENGTH = 6

_SCOPE_KEYS = (
    ("OPERATION", "operation_id"),
    ("WORK_ORDER", "work_order_id"),
    ("RESOURCE", "resource_id"),
    ("SHIFT", "shift_id"),
)

DEFAULT_METRICS = ("oee_pct", "availability", "performance", "quality")


def _scope(event: dict) -> tuple[str | None, str | None]:
    for scope_type, key in _SCOPE_KEYS:
        value = event.get(key)
        if value:
            return scope_type, value
    return None, None


def _as_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_datetime(value: Any) -> datetime | None:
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


def _fmt(value: float) -> str:
    return f"{value:.6g}"


def _flag(code: str, message: str, point: dict) -> dict:
    return {
        "code": code,
        "severity": SEVERITY_WARNING,
        "event_id": point.get("event_id"),
        "scope_type": point.get("scope_type"),
        "scope_id": point.get("scope_id"),
        "message": message,
    }


def _zone_rule_matches(
    values: Sequence[float],
    *,
    center: float,
    sigma: float,
    window_size: int,
    required: int,
    sigma_threshold: float,
) -> list[tuple[int, str]]:
    """Return trailing-window endpoints matching a same-side zone rule."""
    matches: list[tuple[int, str]] = []
    high_limit = center + sigma_threshold * sigma
    low_limit = center - sigma_threshold * sigma
    for end in range(window_size - 1, len(values)):
        window = values[end - window_size + 1:end + 1]
        high_count = sum(value > high_limit for value in window)
        low_count = sum(value < low_limit for value in window)
        if high_count >= required:
            matches.append((end, "high"))
        if low_count >= required:
            matches.append((end, "low"))
    return matches


def extract_series(events: Iterable[dict], metric: str) -> list[dict]:
    """Extract finite numeric ``metric`` observations, ordered in time.

    Events without the metric, or with a non-numeric/non-finite value, are
    skipped. Ordering is ``(occurred_at, event_id)`` so identical timestamps
    still resolve deterministically.
    """
    points: list[dict] = []
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, dict) or metric not in payload:
            continue
        value = _as_number(payload.get(metric))
        if value is None:
            continue
        scope_type, scope_id = _scope(event)
        points.append({
            "event_id": event.get("event_id"),
            "scope_type": scope_type,
            "scope_id": scope_id,
            "resource_id": event.get("resource_id"),
            "occurred_at": _as_datetime(event.get("occurred_at")),
            "value": value,
        })
    points.sort(key=lambda p: (
        p.get("occurred_at") or datetime.min.replace(tzinfo=timezone.utc),
        str(p.get("event_id") or ""),
    ))
    return points


def control_limits(values: Sequence[float], *, k: float = DEFAULT_K) -> dict | None:
    """Center line + k-sigma limits from a sample (ddof=1). ``None`` if n < 2."""
    clean = [float(v) for v in values if _as_number(v) is not None]
    n = len(clean)
    if n < 2:
        return None
    mean = sum(clean) / n
    variance = sum((v - mean) ** 2 for v in clean) / (n - 1)
    sigma = math.sqrt(variance)
    return {
        "n": n,
        "mean": mean,
        "sigma": sigma,
        "k": k,
        "ucl": mean + k * sigma,
        "lcl": mean - k * sigma,
    }


def rolling_stats(values: Sequence[float], window: int) -> list[dict]:
    """Trailing-window n / mean / sample variance / std for each observation.

    ``variance`` and ``std`` are ``None`` until the window holds 2 points.
    """
    if window < 1:
        raise ValueError("window must be >= 1")
    stats: list[dict] = []
    for index in range(len(values)):
        chunk = [float(v) for v in values[max(0, index - window + 1): index + 1]]
        n = len(chunk)
        mean = sum(chunk) / n
        variance = (
            sum((v - mean) ** 2 for v in chunk) / (n - 1) if n >= 2 else None
        )
        stats.append({
            "n": n,
            "mean": mean,
            "variance": variance,
            "std": math.sqrt(variance) if variance is not None else None,
        })
    return stats


def check_series(
    points: Sequence[dict],
    *,
    metric: str,
    spec_limits: tuple[float | None, float | None] | None = None,
    k: float = DEFAULT_K,
    baseline_window: int | None = None,
    min_baseline: int = 5,
    run_length: int | None = DEFAULT_RUN_LENGTH,
    trend_length: int | None = DEFAULT_TREND_LENGTH,
) -> list[dict]:
    """Run SPC rules over an ordered point series and return advisory flags.

    ``spec_limits`` is ``(low, high)`` with either side optionally ``None``.
    ``baseline_window`` switches control limits to trailing prior points
    (requiring at least ``min_baseline`` prior points); by default limits are
    computed over the whole series. Pass ``None`` for ``run_length`` /
    ``trend_length`` to disable that rule.
    """
    if spec_limits is not None:
        if len(spec_limits) != 2:
            raise ValueError("spec_limits must be a (low, high) pair")
        low, high = spec_limits
        if low is not None and high is not None and low > high:
            raise ValueError("spec_limits low must not exceed high")
    else:
        low = high = None

    if baseline_window is not None:
        if baseline_window < 2:
            raise ValueError("baseline_window must be >= 2")
        if min_baseline < 2:
            raise ValueError("min_baseline must be >= 2")
    if run_length is not None and run_length < 2:
        raise ValueError("run_length must be >= 2")
    if trend_length is not None and trend_length < 2:
        raise ValueError("trend_length must be >= 2")

    values = [float(point["value"]) for point in points]
    series_limits = control_limits(values, k=k)
    center = series_limits["mean"] if series_limits else None

    keyed: list[tuple[int, dict]] = []

    def add(index: int, code: str, message: str) -> None:
        keyed.append((index, _flag(code, message, points[index])))

    for index, value in enumerate(values):
        if low is not None and value < low:
            add(index, SPC_THRESHOLD_BREACH,
                f"{metric}={_fmt(value)} below lower spec limit {_fmt(low)}")
        elif high is not None and value > high:
            add(index, SPC_THRESHOLD_BREACH,
                f"{metric}={_fmt(value)} above upper spec limit {_fmt(high)}")

        limits = series_limits
        if baseline_window is not None:
            prior = values[max(0, index - baseline_window): index]
            limits = (
                control_limits(prior, k=k)
                if len(prior) >= min_baseline
                else None
            )
        if limits is not None:
            if value > limits["ucl"]:
                add(index, SPC_CONTROL_LIMIT_HIGH,
                    f"{metric}={_fmt(value)} above upper control limit "
                    f"{_fmt(limits['ucl'])} (center {_fmt(limits['mean'])}, k={_fmt(k)})")
            elif value < limits["lcl"]:
                add(index, SPC_CONTROL_LIMIT_LOW,
                    f"{metric}={_fmt(value)} below lower control limit "
                    f"{_fmt(limits['lcl'])} (center {_fmt(limits['mean'])}, k={_fmt(k)})")

    if series_limits is not None:
        zone_rules = (
            (3, 2, 2.0, SPC_TWO_OF_THREE_HIGH, SPC_TWO_OF_THREE_LOW),
            (5, 4, 1.0, SPC_FOUR_OF_FIVE_HIGH, SPC_FOUR_OF_FIVE_LOW),
        )
        for window_size, required, sigma_threshold, high_code, low_code in zone_rules:
            for index, side in _zone_rule_matches(
                values,
                center=series_limits["mean"],
                sigma=series_limits["sigma"],
                window_size=window_size,
                required=required,
                sigma_threshold=sigma_threshold,
            ):
                code = high_code if side == "high" else low_code
                sign = "+" if side == "high" else "-"
                add(index, code,
                    f"{metric}: {required} of {window_size} trailing points beyond "
                    f"{sign}{_fmt(sigma_threshold)} sigma from center line "
                    f"{_fmt(series_limits['mean'])}")

    if run_length is not None and center is not None:
        above = below = 0
        for index, value in enumerate(values):
            if value > center:
                above += 1
                below = 0
            elif value < center:
                below += 1
                above = 0
            else:
                above = below = 0
            if above == run_length:
                add(index, SPC_RUN_ABOVE_MEAN,
                    f"{metric}: {run_length} consecutive points above center line {_fmt(center)}")
            elif below == run_length:
                add(index, SPC_RUN_BELOW_MEAN,
                    f"{metric}: {run_length} consecutive points below center line {_fmt(center)}")

    if trend_length is not None and len(values) >= trend_length:
        up = down = 1
        for index in range(1, len(values)):
            if values[index] > values[index - 1]:
                up += 1
                down = 1
            elif values[index] < values[index - 1]:
                down += 1
                up = 1
            else:
                up = down = 1
            if up == trend_length:
                add(index, SPC_TREND_UP,
                    f"{metric}: {trend_length} consecutive increasing points")
            elif down == trend_length:
                add(index, SPC_TREND_DOWN,
                    f"{metric}: {trend_length} consecutive decreasing points")

    keyed.sort(key=lambda item: (item[0], item[1]["code"], item[1]["message"]))
    return [flag for _, flag in keyed]


def spc_flags(events: Iterable[dict], *, metric: str, **kwargs) -> list[dict]:
    """Convenience: extract ``metric`` from events, then run :func:`check_series`."""
    return check_series(extract_series(events, metric), metric=metric, **kwargs)


def evaluate_events(
    events: Iterable[dict],
    *,
    metrics: Sequence[str] = DEFAULT_METRICS,
    spec_limits: dict[str, tuple[float | None, float | None]] | None = None,
    k: float = DEFAULT_K,
    baseline_window: int | None = None,
    min_baseline: int = 5,
    run_length: int | None = DEFAULT_RUN_LENGTH,
    trend_length: int | None = DEFAULT_TREND_LENGTH,
) -> dict:
    """Group events by resource and run :func:`check_series` for each metric.

    Returns ``{"flags": [...], "series": [...]}`` where each series entry
    carries the sample size, center line and k-sigma limits used — enough for
    a Flow tool to explain a flag without re-deriving the maths.

    Grouping key is ``resource_id`` (falling back to ``scope_id`` then
    ``"UNRESOLVED"``) so a multi-resource window is never treated as a single
    series. Groups with no observations for a metric are omitted; a group with
    one observation appears with ``center``/limits ``None``.

    ``spec_limits`` maps metric -> ``(low, high)`` and is optional: plausibility
    bounds on OEE are consistency rules, not SPC, so no metric sets spec limits
    by default.
    """
    events = list(events)
    limits_by_metric = spec_limits or {}
    flags: list[dict] = []
    series: list[dict] = []

    for metric in metrics:
        grouped: dict[str, list[dict]] = {}
        for point in extract_series(events, metric):
            key = point.get("resource_id") or point.get("scope_id") or "UNRESOLVED"
            grouped.setdefault(key, []).append(point)

        for key in sorted(grouped):
            points = grouped[key]
            metric_flags = check_series(
                points,
                metric=metric,
                spec_limits=limits_by_metric.get(metric),
                k=k,
                baseline_window=baseline_window,
                min_baseline=min_baseline,
                run_length=run_length,
                trend_length=trend_length,
            )
            flags.extend(metric_flags)
            limits = control_limits([p["value"] for p in points], k=k)
            series.append({
                "resource_id": key,
                "metric": metric,
                "n": len(points),
                "center": limits["mean"] if limits else None,
                "sigma": limits["sigma"] if limits else None,
                "ucl": limits["ucl"] if limits else None,
                "lcl": limits["lcl"] if limits else None,
                "k": k,
                "flag_count": len(metric_flags),
            })

    return {"flags": flags, "series": series}
