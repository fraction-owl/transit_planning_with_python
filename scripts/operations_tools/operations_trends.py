"""Review monthly reliability across the system, routes and overlapping service groups.

Inputs
------
One fresh otp_runtime.py export with --monthly-reports and the default measures
and levels. Optionally supply the tides_qaqc.py output directory for the same
period and routes, plus notes keyed by TIDES stop_id.

Outputs
-------
monthly.csv and a chart per scope show observed OTP, paired scheduled and actual
trip runtimes, samples and coverage. flags.csv selects months for review.
timepoints.csv, timepoint_coverage.csv and segments.csv provide evidence for review.

Typical usage
-------------
Run from the planning runner or use --input-dir reports --output-dir review
--group "Rt-66=101,102" --group "Circulator=102,103".
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
INPUT_DIR = Path(r"Path\To\OTP_Reports")
OUTPUT_DIR = Path(r"Path\To\Monthly_Review")
QA_DIR: Optional[Path] = None
TIMEPOINT_NOTES_PATH: Optional[Path] = None
SERVICE_GROUPS: Sequence[str] = ()  # e.g. ("Rt-66=101,102", "Circulator=102,103")
OTP_TARGET = 85.0
MIN_COVERAGE = 90.0
MIN_VISITS = 20
MIN_RUNTIMES = 5
OTP_DROP_POINTS = 5.0
P85_RISE_PCT = 10.0
CHARTS = True
MONTHLY_FILENAME = "monthly.csv"
FLAGS_FILENAME = "flags.csv"
TIMEPOINTS_FILENAME = "timepoints.csv"
COVERAGE_FILENAME = "timepoint_coverage.csv"
SEGMENTS_FILENAME = "segments.csv"
REQUIRE_RUN_LOG: bool = True
# === END CONFIG ===

KEY = ["route_id", "month"]
COUNTS = ["early", "on_time", "late", "evaluated"]
MINUTES = ["actual_runtime_min", "scheduled_runtime_min"]


# Copied from utils/cli_helpers.py
def notebook_safe_argv(argv: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Return the argv to parse, shielding notebook kernels from stray flags.

    When a script's ``main()`` runs with no explicit ``argv`` inside a
    Jupyter/IPython kernel, ``sys.argv`` holds kernel plumbing (for example
    ``-f /path/kernel.json``) rather than flags meant for the script, and
    strict ``argparse.parse_args`` would reject it and abort.  This helper
    detects the notebook case and substitutes an empty argument list so the
    CONFIGURATION constants stay in charge, while shell runs keep strict
    parsing (a typo in a flag fails loudly instead of being silently ignored).

    Canonical implementation: ``utils/cli_helpers.py``.

    Args:
        argv: Explicit argument list passed to ``main()``, or ``None`` to
            fall back to ``sys.argv``.

    Returns:
        ``list(argv)`` when *argv* was provided; ``[]`` when running inside a
        notebook kernel; otherwise ``None`` so argparse reads ``sys.argv[1:]``.
    """
    if argv is not None:
        return list(argv)
    if "ipykernel" in sys.modules:
        return []
    return None


# Copied from utils/run_log.py
def extract_config_block(source_file: Path) -> str:
    r"""Return the text between the CONFIG markers in *source_file*.

    Reads ``source_file`` as UTF-8 text and slices out the lines strictly
    *between* the first occurrence of ``# === BEGIN CONFIG ===`` and the first
    subsequent occurrence of ``# === END CONFIG ===``.  The marker lines
    themselves are excluded; whitespace and inline comments inside the block
    are preserved verbatim.

    Args:
        source_file: Path to the Python source file to scan (typically
            ``Path(__file__)`` from the calling script).

    Returns:
        The verbatim text of the configuration block, joined with ``\n``.

    Raises:
        ValueError: If either marker is missing or they appear out of order.
        OSError: If ``source_file`` cannot be read.
    """
    _BEGIN = "# === BEGIN CONFIG ==="
    _END = "# === END CONFIG ==="

    lines: list[str] = source_file.read_text(encoding="utf-8").splitlines()

    begin_idx: int | None = None
    end_idx: int | None = None
    for i, line in enumerate(lines):
        stripped: str = line.strip()
        if begin_idx is None and stripped == _BEGIN:
            begin_idx = i
        elif begin_idx is not None and stripped == _END:
            end_idx = i
            break

    if begin_idx is None or end_idx is None:
        raise ValueError(
            f"Config markers not found in '{source_file}'. Expected '{_BEGIN}' and '{_END}'."
        )

    return "\n".join(lines[begin_idx + 1 : end_idx])


def read_report(
    path: Path, numbers: Sequence[str], usecols: Optional[list[str]] = None
) -> pd.DataFrame:
    """Keep IDs as written, including leading zeros and literal NA."""
    data = pd.read_csv(path, dtype=str, keep_default_na=False, usecols=usecols)
    for col in numbers:
        if col not in data:
            raise ValueError(f"{path}: missing {col}. Regenerate reports with --monthly-reports.")
        data[col] = pd.to_numeric(data[col].replace("", np.nan), errors="raise")
    return data


def scheduled_calls(qa: Optional[Path], args: argparse.Namespace) -> pd.DataFrame:
    """Summarize GTFS calls even where no AVL record exists. Keep GTFS stop IDs separate."""
    if qa is None:
        return pd.DataFrame()
    path = qa / "avl_coverage.csv"
    if not path.is_file():
        logging.warning("No avl_coverage.csv. Scheduled timepoint coverage is unavailable.")
        return pd.DataFrame()
    counts = ["expected", "observed", "no_trip_record"]
    keys = [*KEY, "stop_id"]
    parts = []
    with pd.read_csv(path, dtype=str, keep_default_na=False, chunksize=100000) as chunks:
        for chunk in chunks:
            calls = chunk.loc[chunk.level == "route_timepoint"].copy()
            calls["month"] = calls.service_date.str[:7]
            calls[counts] = calls[counts].apply(pd.to_numeric)
            parts.append(calls.groupby(keys)[counts].sum())
    if not any(len(part) for part in parts):
        logging.warning("QA has no matching route_timepoint rows. Check the GTFS timepoint field.")
        return pd.DataFrame()
    data = pd.concat(parts).groupby(level=keys).sum().reset_index()
    data["coverage_pct"] = 100 * data.observed / data.expected.where(data.expected > 0)
    data["low_coverage"] = data.coverage_pct.lt(args.min_coverage) & (
        data.observed.eq(0) | data.expected.ge(args.min_visits)
    )
    data["routes_low_coverage"] = data.low_coverage.groupby([data.stop_id, data.month]).transform(
        "sum"
    )
    return data


def read_stops(source: Path) -> pd.DataFrame:
    """Read the pooled stop rows, without duplicating the departure-level breakdown."""
    path = source / "otp/monthly/otp_monthly_direction_stop.csv"
    if not path.exists():
        logging.warning("No monthly stop detail. Enable the route_stop level and supply stop_id.")
        return pd.DataFrame()
    return read_report(path, ["candidates", "evaluated", "extreme_deviations", "otp_pct"])


def route_months(
    source: Path, qa: Optional[Path], stops: pd.DataFrame, calls: pd.DataFrame
) -> pd.DataFrame:
    """Join one row per route-month, retaining listed trips without scored visits."""
    folder = source / "otp/monthly"
    visits = read_report(folder / "otp_monthly_processed.csv", COUNTS)
    coverage = read_report(
        folder / "otp_coverage_monthly.csv", ["trips_listed", "trips_scored", "evaluated_visits"]
    )
    if visits.empty:
        visits["route_id"] = ""
    data = coverage.loc[coverage.level == "route"].merge(
        visits.loc[visits.level == "route", KEY + COUNTS], on=KEY, how="outer", validate="1:1"
    )
    data[COUNTS] = data[COUNTS].fillna(0)
    if (
        not data.evaluated.eq(data.evaluated_visits).all()
        or not (data.early + data.on_time + data.late == data.evaluated).all()
    ):
        raise ValueError(
            "Route counts disagree. Use one fresh monthly export with the route level."
        )
    data = data[KEY + COUNTS + ["trips_listed", "trips_scored"]]
    if not stops.empty:
        grouped = stops.groupby(KEY)[["candidates", "evaluated"]].sum()
        data = data.join(grouped, on=KEY, rsuffix="_detail")
        if not data.evaluated.eq(data.pop("evaluated_detail").fillna(0)).all():
            raise ValueError("Scored visits disagree with monthly stop detail.")
    if qa is not None:
        schedule = read_report(qa / "route_month.csv", ["scheduled", "recorded"])
        schedule = schedule.loc[schedule.scheduled > 0, KEY + ["scheduled", "recorded"]]
        data = data.merge(schedule, on=KEY, how="outer", validate="1:1")
        if not calls.empty:
            totals = calls.groupby(KEY)[["expected", "observed"]].sum()
            data = data.join(totals, on=KEY)
    else:
        logging.warning("No QA folder supplied. GTFS schedule coverage is unavailable.")
    if data.empty:
        raise ValueError("No route months. Verify the route level and service dates.")
    numeric = data.columns.difference(KEY)
    data[numeric] = data[numeric].fillna(0).astype("int64")
    return data.sort_values(KEY)


def runtime_rows(source: Path) -> pd.DataFrame:
    """Preserve one event per dated trip, separating measured from retained observations."""
    folder = source / "trip_runtime"
    frames = []
    for suffix in ("observations", "outliers"):
        path = folder / f"trip_runtime_{suffix}.csv"
        if path.exists():
            rows = read_report(
                path, MINUTES, ["service_date", "trip_id_performed", "route_id", *MINUTES]
            )
            frames.append(rows.assign(trimmed=suffix == "outliers"))
    if not frames:
        logging.warning("No whole-trip observations. Check endpoint coverage in the OTP log.")
        return pd.DataFrame(columns=[*KEY, *MINUTES, "trimmed"])
    data = pd.concat(frames, ignore_index=True)
    if data[MINUTES].isna().any().any() or data[MINUTES].lt(0).any().any():
        raise ValueError("Check trip runtime pairs. Use the default --require-complete-trips.")
    if data.duplicated(["service_date", "trip_id_performed"]).any():
        raise ValueError("Duplicate dated trips in runtime tables. Check the input run.")
    data["month"] = data.service_date.str[:7]
    return data


def runtime_stats(data: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """Compare the scheduled median to actual times on the same retained trips."""
    grouped = data.groupby(keys)
    stats = grouped.agg(
        runtime_n=("actual_runtime_min", "count"),
        scheduled_median_min=("scheduled_runtime_min", "median"),
        actual_median_min=("actual_runtime_min", "median"),
    )
    stats["actual_p85_min"] = grouped["actual_runtime_min"].quantile(0.85)
    return stats.reset_index()


def pool(months: pd.DataFrame, trips: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """Pool counts and individual runtime samples before computing shares and percentiles."""
    data = months.groupby(keys, as_index=False).sum(numeric_only=True)
    if not trips.empty:
        stats = runtime_stats(trips.loc[~trips.trimmed], keys)
        measured = trips.groupby(keys).size().rename("runtime_measured")
        data = data.merge(stats, on=keys, how="left").join(measured, on=keys)
    else:
        for col in (
            "runtime_n",
            "runtime_measured",
            "scheduled_median_min",
            "actual_median_min",
            "actual_p85_min",
        ):
            data[col] = np.nan
    for col in ["runtime_n", "runtime_measured", *COUNTS, "trips_scored", "trips_listed"]:
        data[col] = data[col].fillna(0).astype(int)
    data["otp_pct"] = 100 * data.on_time / data.evaluated.where(data.evaluated > 0)
    listed = data.trips_listed.where(data.trips_listed > 0)
    data["otp_trip_pct"] = 100 * data.trips_scored / listed
    data["runtime_trip_pct"] = 100 * data.runtime_measured / listed
    for pct, numerator, denominator in (
        ("schedule_pct", "recorded", "scheduled"),
        ("visit_pct", "evaluated", "candidates"),
        ("call_pct", "observed", "expected"),
    ):
        data[pct] = np.nan
        if denominator in data:
            data[pct] = 100 * data[numerator] / data[denominator].where(data[denominator] > 0)
    return data


def monthly_summary(
    months: pd.DataFrame, trips: pd.DataFrame, groups: dict[str, set[str]]
) -> pd.DataFrame:
    """Build system and route totals independently of any overlapping groups."""
    system = pool(months, trips, ["month"]).assign(level="system", name="System")
    routes = pool(months, trips, KEY).rename(columns={"route_id": "name"}).assign(level="route")
    tables = [system, routes]
    for name, members in groups.items():
        subset = months.loc[months.route_id.isin(members)]
        missing = members - set(subset.route_id)
        if missing:
            logging.warning("No monthly rows for %s in %s.", sorted(missing), name)
        if not subset.empty:
            grouped = pool(subset, trips.loc[trips.route_id.isin(members)], ["month"])
            tables.append(grouped.assign(level="group", name=name))
    combined = pd.concat(tables, ignore_index=True)
    lead = ["level", "name", "month"]
    return combined[lead + [c for c in combined if c not in lead]]


def flag_months(data: pd.DataFrame, args: argparse.Namespace) -> pd.DataFrame:
    """Screen coverage first. Trend tests require adjacent, adequately sampled months."""
    out = data.sort_values(["level", "name", "month"]).copy()
    scheduled_gap = out.schedule_pct.lt(args.min_coverage)
    otp_gap = out.otp_trip_pct.lt(args.min_coverage)
    runtime_gap = out.runtime_trip_pct.lt(args.min_coverage)
    visit_gap = out.visit_pct.lt(args.min_coverage)
    call_gap = out.call_pct.lt(args.min_coverage)
    otp_ok = ~scheduled_gap & ~otp_gap & ~visit_gap & ~call_gap & out.evaluated.ge(args.min_visits)
    runtime_ok = ~scheduled_gap & ~runtime_gap & out.runtime_n.ge(args.min_runtimes)
    prev = out.groupby(["level", "name"])[["month", "otp_pct", "actual_p85_min"]].shift()
    consecutive = pd.to_datetime(out.month + "-01") - pd.offsets.MonthBegin() == pd.to_datetime(
        prev.month + "-01"
    )
    out["otp_change_pp"] = (out.otp_pct - prev.otp_pct).where(consecutive)
    prior = prev.actual_p85_min.where(prev.actual_p85_min > 0)
    out["p85_change_pct"] = (100 * (out.actual_p85_min - prior) / prior).where(consecutive)
    checks = {
        "NO_ELIGIBLE_TRIPS": out.trips_listed.eq(0),
        "LOW_VISIT_COVERAGE": visit_gap,
        "LOW_CALL_COVERAGE": call_gap,
        "LOW_SCHEDULE_COVERAGE": scheduled_gap,
        "LOW_OTP_COVERAGE": otp_gap,
        "LOW_RUNTIME_COVERAGE": runtime_gap,
        "SMALL_OTP_SAMPLE": out.evaluated.lt(args.min_visits) & out.trips_listed.gt(0),
        "SMALL_RUNTIME_SAMPLE": out.runtime_n.lt(args.min_runtimes) & out.trips_listed.gt(0),
        "BELOW_TARGET": otp_ok & out.otp_pct.lt(args.otp_target),
        "OTP_DROP": otp_ok & otp_ok.shift(fill_value=False) & out.otp_change_pp.le(-args.otp_drop),
        "P85_RISE": runtime_ok
        & runtime_ok.shift(fill_value=False)
        & out.p85_change_pct.ge(args.p85_rise),
    }
    out["flags"] = ""
    for flag, mask in checks.items():
        out.loc[mask, "flags"] += flag + " "
    out["flags"] = out["flags"].str.strip()
    return out


def timepoint_review(
    source: Path,
    data: pd.DataFrame,
    routes: set[str],
    notes: dict[str, str],
    args: argparse.Namespace,
) -> pd.DataFrame:
    """Include history for flagged routes and locations, retaining every flagged stop's peers."""
    if data.empty:
        return data
    data = data.copy()
    flags = source / "otp/otp_stop_flags.csv"
    reasons = {}
    if flags.exists():
        reasons = read_report(flags, []).set_index("stop_id")["flag_reason"].to_dict()
    data["cross_route_flag"] = data.stop_id.map(reasons).fillna("")
    data["agency_note"] = data.stop_id.map(notes).fillna("")
    data["low_coverage"] = data.evaluated.eq(0) | (
        data.candidates.ge(args.min_visits)
        & (100 * data.evaluated < args.min_coverage * data.candidates)
    )
    data["routes_low_coverage"] = (
        data.route_id.where(data.low_coverage)
        .groupby([data.stop_id, data.month])
        .transform("nunique")
    )
    data["extreme_routes"] = (
        data.route_id.where(data.extreme_deviations.gt(0))
        .groupby([data.stop_id, data.month])
        .transform("nunique")
    )
    data["review_stop"] = (
        (data.cross_route_flag.ne("") | data.low_coverage | data.extreme_routes.gt(0))
        .groupby(data.stop_id)
        .transform("any")
    )
    for stop in sorted(notes.keys() - set(data.stop_id)):
        logging.warning("No TIDES timepoint rows for annotated stop %s.", stop)
    keep = data.review_stop | data.route_id.isin(routes) | data.agency_note.ne("")
    return data.loc[keep].sort_values(["stop_id", "route_id", "direction_id", "month"])


def segment_review(source: Path, routes: set[str]) -> pd.DataFrame:
    """Pool individual traversals for flagged routes only, before day-type expansion."""
    path = source / "segment_runtime/segment_runtime_observations.csv"
    if not routes:
        return pd.DataFrame()
    if not path.exists():
        logging.warning("No segment observations for review. Check timepoints and measures.")
        return pd.DataFrame()
    keys = ["route_id", "direction_id", "seq", "from_stop_id", "to_stop_id"]
    rows = pd.read_csv(
        path,
        dtype=str,
        keep_default_na=False,
        usecols=lambda c: c in [*keys, "service_date", *MINUTES],
        chunksize=100000,
    )
    with rows:
        data = pd.concat([part.loc[part.route_id.isin(routes)] for part in rows], ignore_index=True)
    if data.empty:
        return data
    if "direction_id" not in data:
        data["direction_id"] = ""
    data["month"] = data.service_date.str[:7]
    for col in [*MINUTES, "seq"]:
        data[col] = pd.to_numeric(data[col], errors="coerce")
    data["missing"] = data[MINUTES].isna().any(axis=1)
    data["negative"] = data[MINUTES].lt(0).any(axis=1)
    keys.append("month")
    counts = data.groupby(keys, as_index=False).agg(
        traversals=("seq", "size"),
        missing_times=("missing", "sum"),
        negative_times=("negative", "sum"),
    )
    valid = data.loc[~data.missing & ~data.negative]
    output = counts.merge(runtime_stats(valid, keys), how="left", on=keys)
    output["runtime_n"] = output.runtime_n.fillna(0).astype(int)
    return output


def draw_history(table: pd.DataFrame, title: str, path: Path, args: argparse.Namespace) -> None:
    """Draw aligned calendar months with gaps and a separate view of the denominators."""
    months = pd.period_range(table.month.min(), table.month.max(), freq="M").astype(str)
    rows = table.set_index("month").reindex(months)
    x = np.arange(len(rows))
    fig, axes = plt.subplots(3, 1, figsize=(10, 8), sharex=True)
    try:
        fig.subplots_adjust(left=0.09, right=0.96, top=0.835, bottom=0.13, hspace=0.6)
        fig.text(0.09, 0.94, title, fontsize=18, weight="bold", color="#153450")
        subtitle = "All included service days"
        if not rows.schedule_pct.notna().any():
            subtitle += "   /   GTFS trip coverage unavailable"
        caution = rows["flags"].str.contains("LOW_|SMALL_|NO_", na=False)
        if caution.any():
            subtitle += "   /   Shading marks low coverage or small samples"
            for index in x[caution]:
                for axis in axes:
                    axis.axvspan(index - 0.48, index + 0.48, color="#FFF3DE", zorder=-2)
        fig.text(0.09, 0.902, subtitle, color="#546476", fontsize=10)
        blue, teal, orange = "#155B9A", "#097E75", "#BA5417"

        def series(ax: plt.Axes, column: str, label: str, color: str, marker: str) -> None:
            if rows[column].notna().any():
                # Larger markers behind smaller ones keep coincident coverage values visible.
                size = {"schedule_pct": 9, "call_pct": 7, "otp_trip_pct": 7, "runtime_trip_pct": 4}
                ax.plot(
                    x,
                    rows[column],
                    color=color,
                    marker=marker,
                    label=label,
                    linewidth=2,
                    markersize=size.get(column, 5),
                )

        otp, runtime, coverage = axes
        series(otp, "otp_pct", "On time", blue, "o")
        otp.axhline(
            args.otp_target, color=orange, linestyle="--", label=f"Target {args.otp_target:g}%"
        )
        series(runtime, "actual_p85_min", "Actual P85", orange, "^")
        series(runtime, "actual_median_min", "Actual median", blue, "o")
        series(runtime, "scheduled_median_min", "Scheduled median", teal, "s")
        series(coverage, "schedule_pct", "GTFS trips recorded", "#52546E", "D")
        series(coverage, "call_pct", "GTFS calls seen", "#833F88", "^")
        series(coverage, "otp_trip_pct", "Trips scored", blue, "o")
        series(coverage, "runtime_trip_pct", "Trips timed", teal, "s")
        coverage.axhline(
            args.min_coverage, color=orange, linestyle="--", label=f"Review <{args.min_coverage:g}%"
        )
        for axis, col, label in (
            (otp, "otp_pct", "No scored visits"),
            (runtime, "actual_p85_min", "No retained runtimes"),
        ):
            if rows[col].isna().all():
                axis.text(0.5, 0.5, label, ha="center", color="#546476", transform=axis.transAxes)
        for axis, label in zip(
            axes, ["On-time performance (%)", "Whole-trip runtime (min)", "Coverage (%)"]
        ):
            axis.set_title(
                label, loc="left", fontweight="bold", fontsize=11, color="#153450", pad=12
            )
            axis.spines[:].set_visible(False)
            axis.grid(axis="y", color="#DFE6EB")
            axis.set_axisbelow(True)
            axis.tick_params(length=0, labelcolor="#526576", labelsize=9, pad=6)
            if not axis.get_legend_handles_labels()[0]:
                axis.set_yticks([])
                continue
            axis.legend(
                loc="lower right",
                bbox_to_anchor=(1, 1.02),
                ncol=5,
                frameon=False,
                fontsize=8,
                columnspacing=1.15,
            )
        for axis in (otp, coverage):
            axis.set_ylim(-5, 105)
        runtime.set_ylim(bottom=0)
        coverage.set_xlim(-0.5, len(rows) - 0.5)
        step = max(1, (len(rows) + 11) // 12)
        coverage.set_xticks(x[::step], months[::step], rotation=30, ha="right")
        fig.text(
            0.09,
            0.022,
            f"See {MONTHLY_FILENAME} for samples and {FLAGS_FILENAME} for months to investigate.",
            fontsize=9,
            color="#526576",
        )
        fig.savefig(path, dpi=150)
    finally:
        plt.close(fig)


def parse_groups(specs: Sequence[str]) -> dict[str, set[str]]:
    """Read named, overlapping sets of exact route IDs."""
    groups: dict[str, set[str]] = {}
    for spec in specs:
        name, _, values = spec.partition("=")
        name = name.strip()
        members = {item.strip() for item in values.split(",")}
        if not name or name in groups or "" in members:
            raise ValueError(f"Check --group {spec!r}. Use one Name=route,route per group.")
        groups[name] = members
    return groups


def stop_notes(path: Optional[Path]) -> dict[str, str]:
    """Keep notes keyed to TIDES IDs as text, without guessing location or cause."""
    result: dict[str, str] = {}
    if path is not None:
        for i, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            stop, _, note = line.partition("=")
            stop = stop.strip()
            if not stop or not note.strip() or stop in result:
                raise ValueError(f"{path} line {i}: use one unique stop_id = note per line.")
            result[stop] = note.strip()
    return result


def run(args: argparse.Namespace) -> None:
    """Write one review from a single run, using the same service months and route filters."""
    source, out = args.input_dir, args.output_dir
    if out.exists() and any(p.name != "console.log" for p in out.iterdir()):
        raise ValueError(f"Choose a fresh review output folder to avoid mixing runs: {out}")
    groups = parse_groups(args.group)
    notes = stop_notes(args.timepoint_notes)
    calls = scheduled_calls(args.qa_dir, args)
    stop_rows = read_stops(source)
    months = route_months(source, args.qa_dir, stop_rows, calls)
    trips = runtime_rows(source)
    if (
        not trips.empty
        and not pd.MultiIndex.from_frame(trips[KEY])
        .isin(pd.MultiIndex.from_frame(months[KEY]))
        .all()
    ):
        raise ValueError("Unmatched runtime route or month. Use a single fresh OTP export.")
    data = flag_months(monthly_summary(months, trips, groups), args)
    flagged = data.loc[data["flags"].ne("")]
    investigate = flagged.loc[flagged["flags"].str.contains("BELOW_TARGET|OTP_DROP|P85_RISE")]
    routes = set(investigate.loc[investigate.level == "route", "name"])
    for name in investigate.loc[investigate.level == "group", "name"]:
        routes.update(groups[name])
    stops = timepoint_review(source, stop_rows, routes, notes, args)
    if not calls.empty:
        flagged_stops = calls.groupby("stop_id").low_coverage.transform("any")
        calls = calls.loc[flagged_stops | calls.route_id.isin(routes)].sort_values(
            ["stop_id", "route_id", "month"]
        )
    segments = segment_review(source, routes)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(__file__).resolve()
    log = (
        f"Run: {datetime.now().astimezone().isoformat()}\nSource: {src}\nOptions: {vars(args)}\n"
        f"# === BEGIN CONFIG ===\n{extract_config_block(src)}\n# === END CONFIG ===\n"
    )

    def record(path: Path) -> None:
        try:
            path.with_name(path.stem + "_runlog.txt").write_text(log, encoding="utf-8")
        except OSError:
            if REQUIRE_RUN_LOG:
                raise
            logging.warning("Could not write settings beside %s", path)

    for filename, table in (
        (MONTHLY_FILENAME, data),
        (FLAGS_FILENAME, flagged),
        (TIMEPOINTS_FILENAME, stops),
        (COVERAGE_FILENAME, calls),
        (SEGMENTS_FILENAME, segments),
    ):
        if filename in {MONTHLY_FILENAME, FLAGS_FILENAME} or not table.empty:
            path = out / filename
            table.round(3).to_csv(path, index=False)
            record(path)
    if args.charts:
        folder = out / "charts"
        folder.mkdir()
        for i, ((level, name), table) in enumerate(data.groupby(["level", "name"]), 1):
            title = f"{str(level).title()}  /  {name}" if level != "system" else "System"
            token = re.sub(r"[^a-zA-Z0-9_-]", "_", str(name))[:80]
            path = folder / f"{level}_{i:04d}_{token}.png"
            draw_history(table, title, path, args)
            record(path)
    logging.info(
        "Completed %d monthly results, %d for review, in %s.", len(data), len(flagged), out
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Expose report inputs and review thresholds."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--input-dir", type=Path, default=INPUT_DIR, help="Fresh OTP report root.")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR, help="Empty review folder.")
    parser.add_argument(
        "--qa-dir", type=Path, default=QA_DIR, help="Matching tides_qaqc.py report folder."
    )
    parser.add_argument(
        "--timepoint-notes", type=Path, default=TIMEPOINT_NOTES_PATH, help="TIDES stop notes."
    )
    parser.add_argument("--group", action="append", help="Name=route_id,route_id (repeatable).")
    parser.add_argument(
        "--otp-target", type=float, default=OTP_TARGET, help="OTP target in percent."
    )
    parser.add_argument(
        "--min-coverage", type=float, default=MIN_COVERAGE, help="Coverage floor in percent."
    )
    parser.add_argument(
        "--min-visits", type=int, default=MIN_VISITS, help="Minimum evaluations for OTP."
    )
    parser.add_argument(
        "--min-runtimes", type=int, default=MIN_RUNTIMES, help="Minimum timed samples."
    )
    parser.add_argument(
        "--otp-drop", type=float, default=OTP_DROP_POINTS, help="Drop in percentage points."
    )
    parser.add_argument(
        "--p85-rise", type=float, default=P85_RISE_PCT, help="P85 growth in percent."
    )
    parser.add_argument(
        "--charts", action=argparse.BooleanOptionalAction, default=CHARTS, help="Draw charts."
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Check thresholds and paths before producing the monthly review."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    args.group = args.group or SERVICE_GROUPS
    if not args.input_dir.is_dir() or args.output_dir == Path(r"Path\To\Monthly_Review"):
        logging.error("Set --input-dir to your OTP run and --output-dir to a new review folder.")
        return 2
    if not (
        0 < args.otp_target <= 100
        and 0 < args.min_coverage <= 100
        and 0 < args.otp_drop <= 100
        and 0 < args.p85_rise < float("inf")
        and min(args.min_runtimes, args.min_visits) > 0
    ):
        logging.error("Check positive sample limits, trend thresholds and percentages.")
        return 2
    try:
        run(args)
    except (OSError, ValueError, KeyError) as exc:
        logging.error("Check monthly reports and settings. %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
