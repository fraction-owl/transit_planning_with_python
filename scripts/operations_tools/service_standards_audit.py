#!/usr/bin/env python3
"""Route-level service standards / performance audit.

This is an ORCHESTRATOR. It does not recalculate OTP, ridership, headways,
service span, loads, or stop spacing. Instead, it reads outputs produced by
those specialist scripts, aggregates them to route level as configured, applies
agency-defined standards, and writes a transparent scorecard.

Design principles
-----------------
* Standards are configuration-driven; example thresholds are not universal.
* Missing data => NOT_EVALUATED, never an automatic failure.
* Route classes may use different thresholds.
* Every result preserves its source, aggregation, filters, threshold, and margin.
* No opaque overall A/B/C/F grade is created.

Python: 3.9+
pandas: 1.x compatible
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================

OUTPUT_DIR = Path("service_standards_audit_output")


@dataclass(frozen=True)
class SourceSpec:
    """An input CSV and the columns that may hold its route identifier."""

    path: Path
    required: bool = False
    route_column_candidates: Tuple[str, ...] = (
        "route_short_name",
        "ROUTE_NUMBER",
        "route",
        "route_id",
    )


INPUT_SOURCES: Dict[str, SourceSpec] = {
    "headway_span": SourceSpec(Path("headway_span.csv")),
    "ridership_productivity": SourceSpec(Path("route_productivity.csv")),
    "otp": SourceSpec(Path("otp_route_summary.csv")),
    "load": SourceSpec(Path("route_load_summary.csv")),
    "stop_spacing": SourceSpec(Path("stop_spacing_summary.csv")),
}


# Optional explicit route universe. If omitted, the union of routes in readable
# source files is used.
ROUTE_UNIVERSE_FILE: Optional[Path] = None
ROUTE_UNIVERSE_COLUMN_CANDIDATES: Tuple[str, ...] = (
    "route_short_name",
    "ROUTE_NUMBER",
    "route",
    "route_id",
)


DEFAULT_ROUTE_CLASS = "default"

ROUTE_CLASS_OVERRIDES: Dict[str, str] = {
    # "798": "express",
    # "RIBS4": "circulator",
}

ROUTES_NOT_EVALUATED: Dict[str, str] = {
    # "9999A": "Non-revenue route",
}


@dataclass(frozen=True)
class FilterSpec:
    """A row filter: keep rows whose column value is in ``allowed_values``."""

    column_candidates: Tuple[str, ...]
    allowed_values: Tuple[str, ...]
    case_sensitive: bool = False


@dataclass(frozen=True)
class MetricSpec:
    """One service standard: source, value column, aggregation, and threshold."""

    metric_id: str
    label: str
    source_key: str
    value_column_candidates: Tuple[str, ...]
    comparator: str  # "min", "max", or "between"
    threshold: float
    aggregation: str  # mean/median/min/max/sum/weighted_mean

    threshold_high: Optional[float] = None
    threshold_by_class: Mapping[str, float] = field(default_factory=dict)
    threshold_high_by_class: Mapping[str, float] = field(default_factory=dict)

    filters: Tuple[FilterSpec, ...] = ()
    weight_column_candidates: Tuple[str, ...] = ()
    value_scale: float = 1.0

    route_include: Tuple[str, ...] = ()
    route_exclude: Tuple[str, ...] = ()
    route_classes_include: Tuple[str, ...] = ()
    route_classes_exclude: Tuple[str, ...] = ()

    units: str = ""
    notes: str = ""


# EXAMPLE STANDARDS ONLY.
# Replace these with the agency's adopted standards.
METRICS: Tuple[MetricSpec, ...] = (
    MetricSpec(
        metric_id="weekday_peak_headway",
        label="Weekday peak scheduled headway",
        source_key="headway_span",
        value_column_candidates=(
            "avg_headway_min",
            "average_headway_min",
            "headway_min",
            "headway_minutes",
        ),
        comparator="max",
        threshold=30.0,
        aggregation="max",
        filters=(
            FilterSpec(
                ("day_type", "service_day", "day"),
                ("weekday",),
            ),
            FilterSpec(
                ("time_period", "period"),
                ("AM Peak", "PM Peak", "Peak"),
            ),
        ),
        units="minutes",
        notes="Example threshold only.",
    ),
    MetricSpec(
        metric_id="weekday_span",
        label="Weekday service span",
        source_key="headway_span",
        value_column_candidates=(
            "span_hours",
            "service_span_hours",
            "span_hr",
        ),
        comparator="min",
        threshold=14.0,
        aggregation="min",
        filters=(
            FilterSpec(
                ("day_type", "service_day", "day"),
                ("weekday",),
            ),
        ),
        units="hours",
        notes="Example threshold only.",
    ),
    MetricSpec(
        metric_id="boardings_per_revenue_hour",
        label="Boardings per revenue hour",
        source_key="ridership_productivity",
        value_column_candidates=(
            "boardings_per_revenue_hour",
            "passengers_per_revenue_hour",
            "riders_per_revenue_hour",
        ),
        comparator="min",
        threshold=10.0,
        aggregation="mean",
        units="boardings/revenue hour",
        notes="Example threshold only.",
    ),
    MetricSpec(
        metric_id="otp",
        label="On-time performance",
        source_key="otp",
        value_column_candidates=(
            "otp",
            "otp_rate",
            "on_time_pct",
            "on_time_rate",
        ),
        comparator="min",
        threshold=0.85,
        aggregation="weighted_mean",
        weight_column_candidates=(
            "observations",
            "n_observations",
            "total_observations",
            "sample_size",
        ),
        units="proportion",
        notes=(
            "Example 85% threshold. If the source uses 0-100 percentages, set value_scale=0.01."
        ),
    ),
    MetricSpec(
        metric_id="max_load_factor",
        label="Maximum load factor",
        source_key="load",
        value_column_candidates=(
            "max_load_factor",
            "load_factor",
            "peak_load_factor",
        ),
        comparator="max",
        threshold=1.00,
        aggregation="max",
        units="ratio",
        notes="Example threshold only.",
    ),
    MetricSpec(
        metric_id="stop_spacing_compliance",
        label="Stops meeting spacing standard",
        source_key="stop_spacing",
        value_column_candidates=(
            "pct_meeting_standard",
            "share_meeting_standard",
            "spacing_compliance_rate",
        ),
        comparator="min",
        threshold=0.90,
        aggregation="mean",
        units="proportion",
        notes="Example threshold only.",
    ),
)


PASS = "PASS"
FAIL = "FAIL"
NOT_EVALUATED = "NOT_EVALUATED"

LOGGER = logging.getLogger("service_standards_audit")


# =============================================================================
# HELPERS
# =============================================================================


def configure_logging() -> None:
    """Configure console logging."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )


def first_existing_column(
    columns: Iterable[str],
    candidates: Sequence[str],
) -> Optional[str]:
    """Return the first candidate present in ``columns``, matched case-insensitively."""
    lookup = {str(col).casefold(): str(col) for col in columns}
    for candidate in candidates:
        match = lookup.get(candidate.casefold())
        if match is not None:
            return match
    return None


def normalize_route(value: object) -> str:
    """Return a route identifier as a stripped string, dropping a trailing ``.0``."""
    if pd.isna(value):
        return ""
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def numeric_series(series: pd.Series) -> pd.Series:
    """Coerce a series to numbers after removing commas and percent signs."""
    text = (
        series.astype(str)
        .str.strip()
        .str.replace(",", "", regex=False)
        .str.replace("%", "", regex=False)
    )
    return pd.to_numeric(text, errors="coerce")


def route_class(route: str) -> str:
    """Return the configured route class for ``route``."""
    return ROUTE_CLASS_OVERRIDES.get(route, DEFAULT_ROUTE_CLASS)


@dataclass
class LoadedSource:
    """A source file after loading, with its route column and load status."""

    key: str
    spec: SourceSpec
    frame: Optional[pd.DataFrame]
    route_column: Optional[str]
    status: str
    message: str = ""


def load_source(key: str, spec: SourceSpec) -> LoadedSource:
    """Load one source CSV and tag each row with its normalized route."""
    path = Path(spec.path)

    if not path.exists():
        message = f"Source file does not exist: {path}"
        if spec.required:
            raise FileNotFoundError(message)
        LOGGER.warning("%s", message)
        return LoadedSource(key, spec, None, None, "missing", message)

    try:
        frame = pd.read_csv(path)
    except Exception as exc:
        if spec.required:
            raise
        message = f"Could not read {path}: {exc}"
        LOGGER.warning("%s", message)
        return LoadedSource(key, spec, None, None, "read_error", message)

    route_col = first_existing_column(
        frame.columns,
        spec.route_column_candidates,
    )
    if route_col is None:
        message = f"No route column found in {path}. Tried: " + ", ".join(
            spec.route_column_candidates
        )
        if spec.required:
            raise ValueError(message)
        LOGGER.warning("%s", message)
        return LoadedSource(key, spec, None, None, "no_route_column", message)

    frame = frame.copy()
    frame["_audit_route"] = frame[route_col].map(normalize_route)
    frame = frame.loc[frame["_audit_route"] != ""].copy()

    return LoadedSource(key, spec, frame, route_col, "ok")


def load_sources() -> Dict[str, LoadedSource]:
    """Load every source in ``INPUT_SOURCES``."""
    return {key: load_source(key, spec) for key, spec in INPUT_SOURCES.items()}


def build_route_universe(
    sources: Mapping[str, LoadedSource],
) -> List[str]:
    """Return the sorted list of routes to audit."""
    if ROUTE_UNIVERSE_FILE is not None:
        frame = pd.read_csv(ROUTE_UNIVERSE_FILE)
        route_col = first_existing_column(
            frame.columns,
            ROUTE_UNIVERSE_COLUMN_CANDIDATES,
        )
        if route_col is None:
            raise ValueError("No route column found in ROUTE_UNIVERSE_FILE.")
        return sorted(
            {normalize_route(value) for value in frame[route_col] if normalize_route(value)}
        )

    routes = set()
    for source in sources.values():
        if source.frame is not None:
            routes.update(source.frame["_audit_route"].tolist())

    if not routes:
        raise ValueError(
            "No routes found. Provide at least one readable source or ROUTE_UNIVERSE_FILE."
        )

    return sorted(routes)


def apply_filters(
    frame: pd.DataFrame,
    filters: Sequence[FilterSpec],
) -> Tuple[pd.DataFrame, str, List[str]]:
    """Keep rows that pass every filter; return them, a description, and warnings."""
    working = frame.copy()
    descriptions: List[str] = []
    warnings: List[str] = []

    for spec in filters:
        column = first_existing_column(
            working.columns,
            spec.column_candidates,
        )
        if column is None:
            warnings.append("Missing filter column; tried: " + ", ".join(spec.column_candidates))
            return working.iloc[0:0].copy(), "; ".join(descriptions), warnings

        if spec.case_sensitive:
            allowed = {str(v).strip() for v in spec.allowed_values}
            values = working[column].astype(str).str.strip()
        else:
            allowed = {str(v).strip().casefold() for v in spec.allowed_values}
            values = working[column].astype(str).str.strip().str.casefold()

        working = working.loc[values.isin(allowed)].copy()
        descriptions.append(f"{column} in [{', '.join(spec.allowed_values)}]")

    return working, "; ".join(descriptions), warnings


def aggregate_values(
    values: pd.Series,
    aggregation: str,
    weights: Optional[pd.Series] = None,
) -> Optional[float]:
    """Aggregate one route's values with the configured aggregation."""
    values = pd.to_numeric(values, errors="coerce")

    if aggregation == "weighted_mean":
        if weights is None:
            return None

        weights = pd.to_numeric(weights, errors="coerce")
        mask = values.notna() & weights.notna() & (weights > 0)

        if not mask.any():
            return None

        return float((values.loc[mask] * weights.loc[mask]).sum() / weights.loc[mask].sum())

    values = values.dropna()
    if values.empty:
        return None

    if aggregation == "mean":
        return float(values.mean())
    if aggregation == "median":
        return float(values.median())
    if aggregation == "min":
        return float(values.min())
    if aggregation == "max":
        return float(values.max())
    if aggregation == "sum":
        return float(values.sum())

    raise ValueError(f"Unsupported aggregation: {aggregation}")


def metric_applies(
    metric: MetricSpec,
    route: str,
) -> Tuple[bool, str]:
    """Return whether ``metric`` applies to ``route``, and the reason if not."""
    cls = route_class(route)

    if route in ROUTES_NOT_EVALUATED:
        return False, ROUTES_NOT_EVALUATED[route]

    if metric.route_include and route not in metric.route_include:
        return False, "Route not in route_include"

    if route in metric.route_exclude:
        return False, "Route in route_exclude"

    if metric.route_classes_include and cls not in metric.route_classes_include:
        return False, "Route class not included"

    if cls in metric.route_classes_exclude:
        return False, "Route class excluded"

    return True, ""


def thresholds_for_route(
    metric: MetricSpec,
    route: str,
) -> Tuple[float, Optional[float]]:
    """Return the low and high thresholds for the route's class."""
    cls = route_class(route)

    low = float(metric.threshold_by_class.get(cls, metric.threshold))

    high = metric.threshold_high
    if cls in metric.threshold_high_by_class:
        high = float(metric.threshold_high_by_class[cls])

    return low, high


def compare(
    value: Optional[float],
    comparator: str,
    threshold: float,
    threshold_high: Optional[float],
) -> Tuple[str, Optional[float], Optional[float]]:
    """Return the result, the margin, and the margin as a share of the threshold."""
    if value is None or not math.isfinite(value):
        return NOT_EVALUATED, None, None

    if comparator == "min":
        margin = value - threshold
        pct = margin / abs(threshold) if threshold else None
        return (
            PASS if value >= threshold else FAIL,
            margin,
            pct,
        )

    if comparator == "max":
        margin = threshold - value
        pct = margin / abs(threshold) if threshold else None
        return (
            PASS if value <= threshold else FAIL,
            margin,
            pct,
        )

    if comparator == "between":
        if threshold_high is None:
            raise ValueError("between comparator requires threshold_high")

        if value < threshold:
            margin = value - threshold
            pct = margin / abs(threshold) if threshold else None
            return FAIL, margin, pct

        if value > threshold_high:
            margin = threshold_high - value
            pct = margin / abs(threshold_high) if threshold_high else None
            return FAIL, margin, pct

        margin = min(
            value - threshold,
            threshold_high - value,
        )
        return PASS, margin, None

    raise ValueError(f"Unsupported comparator: {comparator}")


def evaluate_metric(
    metric: MetricSpec,
    routes: Sequence[str],
    source: LoadedSource,
) -> Tuple[pd.DataFrame, List[Dict[str, str]]]:
    """Evaluate one metric for every route; return detail rows and warnings."""
    rows: List[Dict[str, object]] = []
    warnings: List[Dict[str, str]] = []

    frame = source.frame
    value_col = None
    weight_col = None
    filter_text = ""

    if frame is not None:
        value_col = first_existing_column(
            frame.columns,
            metric.value_column_candidates,
        )

        if value_col is None:
            warnings.append(
                {
                    "metric_id": metric.metric_id,
                    "warning_type": "missing_value_column",
                    "message": ("Tried: " + ", ".join(metric.value_column_candidates)),
                }
            )
            frame = None
        else:
            frame, filter_text, filter_warnings = apply_filters(
                frame,
                metric.filters,
            )
            for warning in filter_warnings:
                warnings.append(
                    {
                        "metric_id": metric.metric_id,
                        "warning_type": "filter_problem",
                        "message": warning,
                    }
                )

            if metric.aggregation == "weighted_mean":
                weight_col = first_existing_column(
                    frame.columns,
                    metric.weight_column_candidates,
                )
                if weight_col is None:
                    warnings.append(
                        {
                            "metric_id": metric.metric_id,
                            "warning_type": "missing_weight_column",
                            "message": ("Tried: " + ", ".join(metric.weight_column_candidates)),
                        }
                    )

    for route in routes:
        threshold, threshold_high = thresholds_for_route(
            metric,
            route,
        )

        applies, reason = metric_applies(metric, route)

        value = None
        result = NOT_EVALUATED
        margin = None
        margin_pct = None
        qualifying_rows = 0
        usable_rows = 0

        if not applies:
            pass
        elif frame is None or value_col is None:
            reason = "Source or metric column unavailable"
        elif metric.aggregation == "weighted_mean" and weight_col is None:
            reason = "Weight column unavailable"
        else:
            route_rows = frame.loc[frame["_audit_route"] == route].copy()

            qualifying_rows = len(route_rows)

            if route_rows.empty:
                reason = "No qualifying source rows"
            else:
                route_rows["_audit_value"] = numeric_series(route_rows[value_col]) * float(
                    metric.value_scale
                )
                usable_rows = int(route_rows["_audit_value"].notna().sum())

                weights = numeric_series(route_rows[weight_col]) if weight_col is not None else None

                value = aggregate_values(
                    route_rows["_audit_value"],
                    metric.aggregation,
                    weights,
                )

                if value is None:
                    reason = "No usable numeric values"
                else:
                    result, margin, margin_pct = compare(
                        value,
                        metric.comparator,
                        threshold,
                        threshold_high,
                    )
                    reason = ""

        rows.append(
            {
                "route": route,
                "route_class": route_class(route),
                "metric_id": metric.metric_id,
                "metric_label": metric.label,
                "value": value,
                "units": metric.units,
                "comparator": metric.comparator,
                "threshold": threshold,
                "threshold_high": threshold_high,
                "result": result,
                "margin_to_standard": margin,
                "margin_pct_of_standard": margin_pct,
                "aggregation": metric.aggregation,
                "qualifying_source_rows": qualifying_rows,
                "usable_numeric_rows": usable_rows,
                "source_key": metric.source_key,
                "source_file": str(source.spec.path),
                "source_status": source.status,
                "source_value_column": value_col or "",
                "source_weight_column": weight_col or "",
                "filters_applied": filter_text,
                "not_evaluated_reason": reason,
                "notes": metric.notes,
            }
        )

    return pd.DataFrame(rows), warnings


def build_route_scorecard(detail: pd.DataFrame) -> pd.DataFrame:
    """Return one row per route with pass/fail counts, values, and results."""
    counts = (
        detail.groupby(["route", "route_class"])["result"]  # noqa: PD010
        .value_counts()
        .unstack(fill_value=0)
        .reset_index()
    )

    for column in (PASS, FAIL, NOT_EVALUATED):
        if column not in counts:
            counts[column] = 0

    counts = counts.rename(
        columns={
            PASS: "standards_passed",
            FAIL: "standards_failed",
            NOT_EVALUATED: "standards_not_evaluated",
        }
    )

    counts["standards_evaluated"] = counts["standards_passed"] + counts["standards_failed"]

    counts["all_evaluated_standards_pass"] = (counts["standards_evaluated"] > 0) & (
        counts["standards_failed"] == 0
    )

    values = detail.pivot(  # noqa: PD010
        index="route",
        columns="metric_id",
        values="value",
    ).add_suffix("__value")

    results = detail.pivot(  # noqa: PD010
        index="route",
        columns="metric_id",
        values="result",
    ).add_suffix("__result")

    scorecard = (
        counts.set_index("route").join(values, how="left").join(results, how="left").reset_index()
    )

    scorecard.columns.name = None
    return scorecard


def build_system_summary(detail: pd.DataFrame) -> pd.DataFrame:
    """Return pass/fail counts per metric across all routes."""
    rows = []

    for metric_id, group in detail.groupby(
        "metric_id",
        sort=False,
    ):
        passed = int((group["result"] == PASS).sum())
        failed = int((group["result"] == FAIL).sum())
        not_evaluated = int((group["result"] == NOT_EVALUATED).sum())
        evaluated = passed + failed

        rows.append(
            {
                "metric_id": metric_id,
                "metric_label": group["metric_label"].iloc[0],
                "routes_total": len(group),
                "routes_evaluated": evaluated,
                "routes_passed": passed,
                "routes_failed": failed,
                "routes_not_evaluated": not_evaluated,
                "pct_evaluated_routes_passing": (passed / evaluated if evaluated else None),
            }
        )

    return pd.DataFrame(rows)


def source_inventory(
    sources: Mapping[str, LoadedSource],
) -> pd.DataFrame:
    """Return each source's path, load status, and row count."""
    return pd.DataFrame(
        [
            {
                "source_key": key,
                "path": str(source.spec.path),
                "required": source.spec.required,
                "status": source.status,
                "route_column": source.route_column or "",
                "rows_loaded": (len(source.frame) if source.frame is not None else 0),
                "message": source.message,
            }
            for key, source in sources.items()
        ]
    )


def metric_configuration_table() -> pd.DataFrame:
    """Return the metric configuration used for this run."""
    rows = []

    for metric in METRICS:
        rows.append(
            {
                "metric_id": metric.metric_id,
                "label": metric.label,
                "source_key": metric.source_key,
                "value_column_candidates": "|".join(metric.value_column_candidates),
                "comparator": metric.comparator,
                "threshold_default": metric.threshold,
                "threshold_high_default": metric.threshold_high,
                "aggregation": metric.aggregation,
                "weight_column_candidates": "|".join(metric.weight_column_candidates),
                "value_scale": metric.value_scale,
                "units": metric.units,
                "filters": json.dumps(
                    [
                        {
                            "column_candidates": list(f.column_candidates),
                            "allowed_values": list(f.allowed_values),
                            "case_sensitive": f.case_sensitive,
                        }
                        for f in metric.filters
                    ],
                    sort_keys=True,
                ),
                "threshold_by_class": json.dumps(
                    dict(metric.threshold_by_class),
                    sort_keys=True,
                ),
                "threshold_high_by_class": json.dumps(
                    dict(metric.threshold_high_by_class),
                    sort_keys=True,
                ),
                "notes": metric.notes,
            }
        )

    return pd.DataFrame(rows)


def validate_config() -> None:
    """Raise ``ValueError`` if the ``METRICS`` configuration is inconsistent."""
    metric_ids = set()

    for metric in METRICS:
        if metric.metric_id in metric_ids:
            raise ValueError(f"Duplicate metric_id: {metric.metric_id}")
        metric_ids.add(metric.metric_id)

        if metric.source_key not in INPUT_SOURCES:
            raise ValueError(f"{metric.metric_id}: unknown source_key {metric.source_key}")

        if metric.comparator not in {
            "min",
            "max",
            "between",
        }:
            raise ValueError(f"{metric.metric_id}: bad comparator")

        if metric.aggregation not in {
            "mean",
            "median",
            "min",
            "max",
            "sum",
            "weighted_mean",
        }:
            raise ValueError(f"{metric.metric_id}: bad aggregation")

        if metric.aggregation == "weighted_mean" and not metric.weight_column_candidates:
            raise ValueError(f"{metric.metric_id}: weighted_mean requires weights")


def main() -> int:
    """Run the audit and write the output tables to ``OUTPUT_DIR``.

    Returns:
        Process exit code: 0 on success, 2 on a configuration error (an
        inconsistent ``METRICS`` entry, an unreadable required source, or no
        routes found in any source).
    """
    configure_logging()
    try:
        validate_config()
    except ValueError as exc:
        LOGGER.error("Configuration error: %s", exc)
        return 2

    LOGGER.info("Loading source outputs.")
    try:
        sources = load_sources()
        routes = build_route_universe(sources)
    except (OSError, ValueError) as exc:
        LOGGER.error("Configuration error: %s", exc)
        return 2
    LOGGER.info("Routes in audit: %s", len(routes))

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    detail_parts = []
    warning_rows = []

    for metric in METRICS:
        LOGGER.info("Evaluating %s", metric.metric_id)

        detail, warnings = evaluate_metric(
            metric,
            routes,
            sources[metric.source_key],
        )

        detail_parts.append(detail)
        warning_rows.extend(warnings)

    detail = pd.concat(
        detail_parts,
        ignore_index=True,
    )

    scorecard = build_route_scorecard(detail)
    system_summary = build_system_summary(detail)

    detail.to_csv(
        OUTPUT_DIR / "service_standards_detail.csv",
        index=False,
    )
    scorecard.to_csv(
        OUTPUT_DIR / "route_scorecard.csv",
        index=False,
    )
    system_summary.to_csv(
        OUTPUT_DIR / "system_summary.csv",
        index=False,
    )
    source_inventory(sources).to_csv(
        OUTPUT_DIR / "source_inventory.csv",
        index=False,
    )
    metric_configuration_table().to_csv(
        OUTPUT_DIR / "metric_configuration.csv",
        index=False,
    )
    pd.DataFrame(
        warning_rows,
        columns=[
            "metric_id",
            "warning_type",
            "message",
        ],
    ).to_csv(
        OUTPUT_DIR / "audit_warnings.csv",
        index=False,
    )

    LOGGER.info(
        "Complete. Output directory: %s",
        OUTPUT_DIR.resolve(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
