"""Compute route-level running-time features from TIDES, windowed for ridership modeling.

This is the *modeling-feature* counterpart to the trip running-time tables of
``otp_runtime.py``. Where that script diagnoses individual scheduled
trips (per-trip stats, variation flags, day-of-week anomalies), this one rolls
observed running time up to one value per route so it can be joined to other
route-level tables.

It runs in two stages, mirroring the OTP pipeline (``otp_runtime.py`` ->
``otp_by_route.py``) but packaged in a single file with its own all-days panel
(the exporter's route x month running times are split by day type):

    derive -> panel        Observed trip running times (last served arrival minus
                           first served departure) are derived from a TIDES
                           ``stop_visits`` table, joined to ``route_id`` from
                           ``trips_performed``, optionally outlier-trimmed per
                           trip, and aggregated to a ``route_id`` x ``month``
                           panel (mean / median / std / observation count).
    panel  -> rollup       The panel is reduced to one row per route over a
                           configurable trailing window (e.g. last 12, 24, or
                           36 months -- 1, 2, or 3 years) using one of two
                           aggregations:
                             * naive       - pool every observation in the window
                                             (months weighted by how much data
                                             they carry).
                             * normalized  - average the monthly means (each
                                             month weighted equally, so a single
                                             heavy month cannot dominate).

The route x month panel is itself a deliverable: it feeds the future
"monthly change in runtime" model, while the rollup feeds the main route-level
ridership model.

Inputs:
    - A TIDES ``stop_visits`` CSV or Parquet (stop-level actual arrival/departure events).
    - A TIDES ``trips_performed`` CSV or Parquet (trip-level attributes incl. ``route_id``).
    - Either may be a folder, such as one of monthly files. Files whose names contain the
      table name are combined. Conflicting records for a trip or stop sequence stop the run.

Outputs:
    - ``route_runtime_monthly.csv`` - the route x month panel.
    - ``route_runtime_by_route.csv`` - the windowed route-level rollup.
    - A run-log sidecar capturing the verbatim CONFIGURATION block.

Typical usage:
    Update the CONFIGURATION paths (or pass the matching CLI flags) and run from
    a shell, ArcGIS Pro's Python window, or a Jupyter notebook.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

STOP_VISITS_PATH: str = r"Path\To\Your\stop_visits.csv"
TRIPS_PERFORMED_PATH: str = r"Path\To\Your\trips_performed.csv"
OUTPUT_DIR: str = r"Path\To\Your\Output_Folder"

# Outlier trimming: drop the shortest and longest TRIM_FRAC of runtimes per
# scheduled trip before aggregating. 0.01 = 1%, 0.05 = 5%. Set 0 to disable.
TRIM_FRAC: float = 0.01
# Require actual trip bounds and scheduled terminal matches for whole-trip runtimes.
REQUIRE_COMPLETE_TRIPS: bool = True

# Trailing window length, in months, used to build the route-level rollup. The
# most recent WINDOW_MONTHS months present (up to END_MONTH, if set) are pooled.
# Any positive integer works; common cadences are 12, 24, or 36 (1, 2, or 3
# years). Set 0 to use every month available (no windowing).
WINDOW_MONTHS: int = 12

# Rollup aggregation across the window:
#   True  -> normalized: average the monthly means, so each month is weighted
#            equally regardless of how many trips it observed.
#   False -> naive: pool every observation in the window (a month with more
#            observed trips contributes proportionally more).
NORMALIZE_BY_MONTH: bool = True

# Right edge of the trailing window, as "YYYY-MM". Leave "" to anchor the window
# at the latest month present in the data. Months after END_MONTH are ignored.
END_MONTH: str = ""

# Drop (route, month) cells with fewer than this many observed trips before the
# rollup, so a month with a single stray trip cannot skew a route's average.
# Set 0 to keep every month.
MIN_OBS_PER_MONTH: int = 1

# Optional route filters (matched against route_id as a string). Empty = all.
ROUTES_TO_INCLUDE: Sequence[str] = ()
ROUTES_TO_EXCLUDE: Sequence[str] = ()

LOG_LEVEL: int = logging.INFO

# Output filenames.
PANEL_FILENAME: str = "route_runtime_monthly.csv"
ROLLUP_FILENAME: str = "route_runtime_by_route.csv"

# When True, a failed run-log write aborts the script so an output is never left
# without a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===


# =============================================================================
# DATA STRUCTURES
# =============================================================================


@dataclass(frozen=True)
class Config:
    """Runtime configuration for a route-runtime rollup run."""

    stop_visits_path: Path
    trips_performed_path: Path
    output_dir: Path
    trim_frac: float = TRIM_FRAC
    window_months: int = WINDOW_MONTHS
    normalize_by_month: bool = NORMALIZE_BY_MONTH
    end_month: str = END_MONTH
    min_obs_per_month: int = MIN_OBS_PER_MONTH
    routes_to_include: Sequence[str] = ()
    routes_to_exclude: Sequence[str] = ()
    require_complete_trips: bool = REQUIRE_COMPLETE_TRIPS


# =============================================================================
# LOADING & RUNTIME DERIVATION
#   (mechanics mirror otp_runtime.py; kept self-contained on purpose)
# =============================================================================

# TIDES identifies a performed trip by (service_date, trip_id_performed): the same
# trip_id_performed may recur on other dates, so grouping and the join use both.
TRIP_KEY: List[str] = ["service_date", "trip_id_performed"]


def _parse_datetimes(values: pd.Series) -> pd.Series:
    """Allow each export to use its own date and timestamp formats on pandas 1 and 2."""
    fmt = "mixed" if int(pd.__version__.split(".", 1)[0]) >= 2 else None
    return pd.to_datetime(values, format=fmt, errors="coerce")


def _parse_service_date(df: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of *df* with ``service_date`` parsed, so both tables key alike."""
    return df.assign(service_date=_parse_datetimes(df["service_date"]).dt.normalize())


def _parquet_frame(
    path: Path, keep_text: bool = False, columns: list[str] | None = None
) -> pd.DataFrame:
    """Read one flat TIDES file directly, preserving the CSV loader's null rules."""
    try:
        from importlib import import_module

        import numpy as np

        pa = import_module("pyarrow")
        pq = import_module("pyarrow.parquet")
    except (ImportError, OSError) as exc:
        raise ValueError(
            f"Reading {path.name} requires PyArrow in this Python environment."
        ) from exc
    try:
        with path.open("rb") as source:
            reader = pq.ParquetFile(source)
            names = reader.schema_arrow.names
            if not all(names) or len(names) != len(set(names)):
                raise ValueError("Blank or duplicate column names")
            if columns == []:
                return pd.DataFrame(columns=names)
            selected = None if columns is None else [c for c in columns if c in names]
            table = reader.read(columns=selected)
            # Convert typed native exports before pandas can round nullable integer IDs.
            if any(field.type != pa.string() for field in table.schema):
                table = table.cast(pa.schema([(c, pa.string()) for c in table.column_names]))
            frame = table.to_pandas(ignore_metadata=True, strings_to_categorical=True)
        # Match the installed CSV parser, including differences across pandas releases.
        from pandas._libs.parsers import STR_NA_VALUES  # ty: ignore[import-not-found]

        missing = {""} if keep_text else STR_NA_VALUES
        # Normalize distinct labels once. A code of -1 selects the final null entry.
        result = {}
        for name in frame.columns:
            column = frame[name]
            if not isinstance(column.dtype, pd.CategoricalDtype):
                result[name] = column.mask(column.isin(missing) | column.isna(), np.nan)
                continue
            labels = column.cat.categories
            lookup = np.empty(len(labels) + 1, dtype=object)
            lookup[:-1] = labels.to_numpy()
            lookup[:-1][labels.isin(missing)] = np.nan
            lookup[-1] = np.nan
            result[name] = lookup[column.cat.codes.to_numpy()]
        return pd.DataFrame(result, copy=False)
    except Exception as exc:
        raise ValueError(f"Could not read Parquet table {path}: {exc}") from exc


def _table_files(path: Path, table: str) -> List[Path]:
    """Return *path*, or the files in that folder whose names contain *table*."""
    if not path.is_dir():
        return [path]
    files = sorted(
        p
        for p in path.iterdir()
        if p.is_file()
        and table in p.name.casefold()
        and p.suffix.casefold() in {".csv", ".parquet"}
    )
    if not files:
        raise ValueError(f"No {table} CSV or Parquet file in {path}.")
    if len({p.suffix.casefold() for p in files}) > 1:
        raise ValueError(f"Both CSV and Parquet match {table} in {path}. Keep one format.")
    return files


def _read_table(path: Path, table: str, required: List[str], optional: List[str]) -> pd.DataFrame:
    """Validate each input and reject conflicting versions of a trip or stop visit."""
    files = _table_files(path, table)
    columns = required + optional
    visits = table == "stop_visits"
    keys = TRIP_KEY + ["trip_stop_sequence"] if visits else TRIP_KEY
    frames: List[pd.DataFrame] = []
    seen: set[pd.Timestamp] = set()
    shared: set[pd.Timestamp] = set()
    for file in files:
        if file.suffix.casefold() == ".parquet":
            frame = _parquet_frame(file, columns=columns)
        else:
            frame = pd.read_csv(file, dtype=str, usecols=lambda c: c in columns)
        missing = [c for c in required if c not in frame.columns]
        if missing:
            raise ValueError(f"{file} is missing required columns: {', '.join(missing)}")
        frame = _parse_service_date(frame)
        if visits:
            for col in ("actual_arrival_time", "actual_departure_time"):
                frame[col] = _parse_datetimes(frame[col])
            frame["trip_stop_sequence"] = pd.to_numeric(
                frame["trip_stop_sequence"], errors="coerce"
            )
        frames.append(frame)
        days = set(frame["service_date"].dropna().drop_duplicates())
        shared.update(seen & days)
        seen.update(days)
    combined = frames[0] if len(frames) == 1 else pd.concat(frames, ignore_index=True, sort=False)
    rows = len(combined)
    if combined.duplicated(keys).any():
        combined = combined.drop_duplicates(ignore_index=True)
        # Otherwise the first departure and last arrival could come from different trips.
        conflicts = combined.duplicated(keys)
        if conflicts.any():
            example = combined.loc[conflicts, keys].iloc[0]
            detail = ", ".join(f"{key}={example[key]}" for key in keys)
            raise ValueError(
                f"Conflicting {table} records in {path} for {detail}. "
                "Keep only one version of each record."
            )
    if shared:
        logging.warning(
            "%d service date(s) appear in more than one %s file. Dropped %d repeated row(s).",
            len(shared),
            table,
            rows - len(combined),
        )
    if len(files) > 1:
        logging.info("Combined %d %s files: %d rows.", len(files), table, len(combined))
    return combined


def load_stop_visits(path: Path, *, require_complete_trips: bool = False) -> pd.DataFrame:
    """Read stop visits, adding schedule fields for optional endpoint checks."""
    schedule = (
        ["schedule_arrival_time", "schedule_departure_time"] if require_complete_trips else []
    )
    return _read_table(
        path,
        "stop_visits",
        TRIP_KEY + ["trip_stop_sequence", "actual_arrival_time", "actual_departure_time"],
        ["schedule_relationship", *schedule],
    )


def load_trips_performed(path: Path, *, require_complete_trips: bool = False) -> pd.DataFrame:
    """Read trip attributes, requiring actual bounds only for the endpoint check."""
    bounds = (
        ["schedule_trip_start", "schedule_trip_end", "actual_trip_start", "actual_trip_end"]
        if require_complete_trips
        else []
    )
    return _read_table(
        path,
        "trips_performed",
        TRIP_KEY + ["route_id", *bounds],
        [
            "direction_id",
            "trip_id_scheduled",
            *([] if require_complete_trips else ["schedule_trip_start"]),
            "schedule_relationship",
            "trip_type",
        ],
    )


def compute_trip_runtimes(
    stop_visits: pd.DataFrame, *, verify_against: Optional[pd.DataFrame] = None
) -> pd.DataFrame:
    """Derive observed running time for each performed trip.

    Reports verify the scheduled endpoints and use the departure at the
    origin and arrival at the destination. Without a verification table the
    legacy calculation uses the first and last available events on served
    stops. A trip is grouped by ``TRIP_KEY``, so the same
    ``trip_id_performed`` on two dates yields two runtimes.

    A trip is omitted (and counted in a warning) unless its arrival endpoint is
    a later stop than its departure endpoint and arrives after that departure:
    a single observed stop would otherwise read as a zero (or, with dwell,
    negative) runtime.

    Args:
        stop_visits: Output of :func:`load_stop_visits`.
        verify_against: Optional trips_performed table. When given, require
            valid actual trip times and matching scheduled endpoints.

    Returns:
        DataFrame with one row per performed trip (``TRIP_KEY``) and columns
        ``service_date``, ``trip_id_performed``, ``start_time``, and
        ``actual_runtime_min``.
    """
    if verify_against is not None:
        return _verified_trip_runtimes(stop_visits, verify_against)
    work = stop_visits
    if "schedule_relationship" in work.columns:
        work = work.loc[work["schedule_relationship"].fillna("Scheduled") != "Skipped"]
    work = work.dropna(subset=["actual_arrival_time", "actual_departure_time"], how="all")
    work = work.sort_values([*TRIP_KEY, "trip_stop_sequence"])

    rows: List[Dict[str, object]] = []
    n_unusable = 0
    for (service_date, trip_id), g in work.groupby(TRIP_KEY, sort=False):
        dep_pos = np.flatnonzero(g["actual_departure_time"].notna().to_numpy())
        arr_pos = np.flatnonzero(g["actual_arrival_time"].notna().to_numpy())
        if not len(dep_pos) or not len(arr_pos) or arr_pos[-1] <= dep_pos[0]:
            n_unusable += 1
            continue
        start = g["actual_departure_time"].iloc[dep_pos[0]]
        end = g["actual_arrival_time"].iloc[arr_pos[-1]]
        if end <= start:
            n_unusable += 1
            continue
        rows.append(
            {
                "trip_id_performed": trip_id,
                "service_date": service_date,
                "start_time": start,
                "actual_runtime_min": (end - start).total_seconds() / 60.0,
            }
        )

    if n_unusable:
        logging.warning(
            "%d performed trip(s) lack a departure followed by a later stop's arrival "
            "(e.g. only one observed stop); no runtime is recorded for them.",
            n_unusable,
        )
    return pd.DataFrame(
        rows, columns=["trip_id_performed", "service_date", "start_time", "actual_runtime_min"]
    )


def _verified_trip_runtimes(visits: pd.DataFrame, trips: pd.DataFrame) -> pd.DataFrame:
    """Select the scheduled terminal rows first, including skipped and untimed visits."""
    if not {"schedule_departure_time", "schedule_arrival_time"}.intersection(visits.columns):
        raise ValueError("--require-complete-trips needs scheduled times in stop_visits.")
    work = _parse_service_date(visits).sort_values([*TRIP_KEY, "trip_stop_sequence"])
    if "schedule_relationship" in work:
        rel = work.schedule_relationship.fillna("").str.strip().str.casefold()
        work = work.loc[rel.isin(["", "scheduled", "skipped"])].copy()
        work.loc[rel.eq("skipped"), ["actual_departure_time", "actual_arrival_time"]] = pd.NaT
    missing = pd.Series(pd.NaT, index=work.index)
    dep = _parse_datetimes(work.get("schedule_departure_time", missing))
    arr = _parse_datetimes(work.get("schedule_arrival_time", missing))
    work = work.assign(_sched_start=dep.fillna(arr), _sched_end=arr.fillna(dep))
    first = work.drop_duplicates(TRIP_KEY)[
        [*TRIP_KEY, "trip_stop_sequence", "_sched_start", "actual_departure_time"]
    ]
    last = work.drop_duplicates(TRIP_KEY, keep="last")[
        [*TRIP_KEY, "trip_stop_sequence", "_sched_end", "actual_arrival_time"]
    ]
    bounds = first.merge(last, on=TRIP_KEY, suffixes=("_first", "_last"), validate="1:1")
    fields = ["schedule_trip_start", "schedule_trip_end", "actual_trip_start", "actual_trip_end"]
    rows = bounds.merge(
        _parse_service_date(trips[[*TRIP_KEY, *fields]]), how="left", on=TRIP_KEY, validate="1:1"
    )
    valid = (
        rows.trip_stop_sequence_last.gt(rows.trip_stop_sequence_first)
        & rows._sched_start.eq(_parse_datetimes(rows.schedule_trip_start))
        & rows._sched_end.eq(_parse_datetimes(rows.schedule_trip_end))
        & rows._sched_end.gt(rows._sched_start)
        & _parse_datetimes(rows.actual_trip_end).gt(_parse_datetimes(rows.actual_trip_start))
        & rows.actual_arrival_time.gt(rows.actual_departure_time)
    )
    logging.info("Excluded %d trips with missing or mismatched endpoints.", (~valid).sum())
    if len(valid) and not valid.any():
        logging.warning(
            "No runtimes passed the endpoint check. Review the feed's timing definitions."
        )
    out = rows.loc[valid, ["trip_id_performed", "service_date", "actual_departure_time"]].rename(
        columns={"actual_departure_time": "start_time"}
    )
    out["actual_runtime_min"] = (
        rows.loc[valid, "actual_arrival_time"] - out.start_time
    ).dt.total_seconds() / 60
    return out.reset_index(drop=True)


def join_route_attributes(
    trip_runtimes: pd.DataFrame, trips_performed: pd.DataFrame
) -> pd.DataFrame:
    """Attach ``route_id`` / ``direction_id`` and a stable trip key.

    Canceled / non-in-service trips are dropped via the inner join, which is
    keyed on ``TRIP_KEY`` (``service_date`` + ``trip_id_performed``). A
    ``trip_key`` is added for per-trip outlier trimming: the scheduled trip id
    when present, else (per row, including rows whose id is blank) a
    route/direction/start-label fallback so the same recurring trip is trimmed
    as one group.

    Args:
        trip_runtimes: Output of :func:`compute_trip_runtimes`.
        trips_performed: Output of :func:`load_trips_performed`.

    Returns:
        Per-trip-per-date runtimes with route context and ``trip_key``.
    """
    trips = _parse_service_date(trips_performed)
    if "schedule_relationship" in trips.columns:
        trips = trips.loc[trips["schedule_relationship"].fillna("Scheduled") != "Canceled"]
    if "trip_type" in trips.columns:
        trips = trips.loc[trips["trip_type"].fillna("In service") == "In service"]

    attr_cols = [
        c
        for c in ("route_id", "direction_id", "trip_id_scheduled", "schedule_trip_start")
        if c in trips.columns
    ]
    trips_small = trips[[*TRIP_KEY, *attr_cols]].drop_duplicates(TRIP_KEY)

    merged = _parse_service_date(trip_runtimes).merge(trips_small, on=TRIP_KEY, how="inner")

    start_label = _parse_datetimes(merged["start_time"]).dt.strftime("%H:%M")
    direction = merged["direction_id"].astype(str) if "direction_id" in merged.columns else ""
    fallback = merged["route_id"].astype(str) + "_" + direction + "_" + start_label
    if "trip_id_scheduled" in merged.columns:
        # Rows with a missing or blank scheduled id fall back one by one, so
        # unrelated trips never share a "nan" or "" key and get trimmed together.
        scheduled = merged["trip_id_scheduled"]
        blank = scheduled.isna() | (scheduled.astype(str).str.strip() == "")
        merged["trip_key"] = scheduled.astype(str).where(~blank, fallback)
    else:
        merged["trip_key"] = fallback
    return merged


def trim_outliers(
    df: pd.DataFrame,
    frac: float = TRIM_FRAC,
    group_col: str = "trip_key",
    value_col: str = "actual_runtime_min",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split observations into retained and trimmed-outlier frames per trip.

    Within each ``group_col`` group, observations below the ``frac`` quantile or
    above the ``1 - frac`` quantile of ``value_col`` are treated as outliers.

    Args:
        df: Per-trip-per-date observations.
        frac: Tail fraction to trim from each end (0 disables trimming).
        group_col: Column identifying each recurring trip.
        value_col: Numeric column to trim on.

    Returns:
        ``(retained, outliers)`` DataFrames. ``outliers`` is empty when
        ``frac <= 0`` or no rows fall in the tails.
    """
    if frac <= 0 or df.empty:
        return df.copy(), df.iloc[0:0].copy()

    keep_mask = pd.Series(True, index=df.index)
    for _, sub in df.groupby(group_col, sort=False):
        vals = sub[value_col]
        if vals.notna().sum() < 2:
            continue
        lo = vals.quantile(frac)
        hi = vals.quantile(1 - frac)
        out = (vals < lo) | (vals > hi)
        keep_mask.loc[sub.index[out.to_numpy()]] = False

    return df.loc[keep_mask].copy(), df.loc[~keep_mask].copy()


# =============================================================================
# AGGREGATION: PANEL + WINDOWED ROLLUP
# =============================================================================


def add_month(df: pd.DataFrame) -> pd.DataFrame:
    """Add a ``month`` column in ``YYYY-MM`` form derived from ``service_date``."""
    df = df.copy()
    df["month"] = df["service_date"].dt.strftime("%Y-%m")
    return df


def aggregate_route_month(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate observed runtimes to one row per ``(route_id, month)``.

    Args:
        df: Retained per-trip-per-date observations with ``route_id``, ``month``,
            and ``actual_runtime_min`` columns.

    Returns:
        Panel with columns ``route_id``, ``month``, ``n_obs``,
        ``runtime_mean_min``, ``runtime_median_min``, ``runtime_std_min``.
    """
    cols = [
        "route_id",
        "month",
        "n_obs",
        "runtime_mean_min",
        "runtime_median_min",
        "runtime_std_min",
    ]
    if df.empty:
        return pd.DataFrame(columns=cols)

    panel = (
        df.groupby(["route_id", "month"], dropna=False)
        .agg(
            n_obs=("actual_runtime_min", "count"),
            runtime_mean_min=("actual_runtime_min", "mean"),
            runtime_median_min=("actual_runtime_min", "median"),
            runtime_std_min=("actual_runtime_min", "std"),
        )
        .reset_index()
        .sort_values(["route_id", "month"], ignore_index=True)
    )
    return panel.round({"runtime_mean_min": 2, "runtime_median_min": 2, "runtime_std_min": 2})


def select_window(months: Sequence[str], end_month: str, window_months: int) -> List[str]:
    """Return the trailing window of ``YYYY-MM`` months to include in the rollup.

    Args:
        months: All month labels present in the panel (any order, may repeat).
        end_month: Right edge as ``YYYY-MM``; ``""`` anchors at the latest month.
        window_months: Number of most-recent months to keep; ``0`` keeps all.

    Returns:
        The selected month labels, chronologically. ``YYYY-MM`` sorts correctly
        as plain strings, so no date parsing is needed.
    """
    uniq = sorted({m for m in months if isinstance(m, str) and m})
    if end_month:
        uniq = [m for m in uniq if m <= end_month]
    if window_months and window_months > 0:
        uniq = uniq[-window_months:]
    return uniq


def reduce_to_route(
    panel: pd.DataFrame,
    window: Sequence[str],
    *,
    normalize_by_month: bool,
    min_obs_per_month: int = 0,
) -> pd.DataFrame:
    """Reduce the route x month panel to one windowed row per route.

    Args:
        panel: Output of :func:`aggregate_route_month`.
        window: Month labels to include (from :func:`select_window`).
        normalize_by_month: When True, average the monthly means (equal weight
            per month); when False, pool observations (weight by ``n_obs``).
        min_obs_per_month: Drop (route, month) cells with fewer observations than
            this before reducing.

    Returns:
        Rollup with columns ``route_id``, ``runtime_mean_min``, ``n_obs``,
        ``n_months``, ``window_start``, ``window_end``, ``normalized``.
    """
    cols = [
        "route_id",
        "runtime_mean_min",
        "n_obs",
        "n_months",
        "window_start",
        "window_end",
        "normalized",
    ]
    win = sorted(set(window))
    sub = panel.loc[panel["month"].isin(win)].copy()
    if min_obs_per_month > 0:
        sub = sub.loc[sub["n_obs"] >= min_obs_per_month]
    if sub.empty:
        return pd.DataFrame(columns=cols)

    sub["_wsum"] = sub["runtime_mean_min"] * sub["n_obs"]
    grouped = sub.groupby("route_id", dropna=False).agg(
        _wsum=("_wsum", "sum"),
        n_obs=("n_obs", "sum"),
        n_months=("month", "nunique"),
        _simple=("runtime_mean_min", "mean"),
    )
    if normalize_by_month:
        grouped["runtime_mean_min"] = grouped["_simple"]
    else:
        grouped["runtime_mean_min"] = grouped["_wsum"] / grouped["n_obs"]

    out = grouped.reset_index()
    out["window_start"] = win[0] if win else ""
    out["window_end"] = win[-1] if win else ""
    out["normalized"] = bool(normalize_by_month)
    out["n_obs"] = out["n_obs"].astype(int)
    out["n_months"] = out["n_months"].astype(int)
    out["runtime_mean_min"] = out["runtime_mean_min"].round(2)
    return out[cols].sort_values("route_id", ignore_index=True)


# =============================================================================
# OUTPUT
# =============================================================================


def ensure_dir(path: Path) -> None:
    """Create ``path`` (and parents) if needed."""
    path.mkdir(parents=True, exist_ok=True)


def export_outputs(panel: pd.DataFrame, rollup: pd.DataFrame, out_dir: Path) -> List[Path]:
    """Write the route x month panel and the windowed route rollup CSVs."""
    ensure_dir(out_dir)
    written: List[Path] = []

    panel_path = out_dir / PANEL_FILENAME
    panel.to_csv(panel_path, index=False)
    written.append(panel_path)

    rollup_path = out_dir / ROLLUP_FILENAME
    rollup.to_csv(rollup_path, index=False)
    written.append(rollup_path)

    return written


# =============================================================================
# RUN LOG
# =============================================================================


def resolve_source_file() -> Path | None:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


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


def write_run_log(output_dir: Path, summary_lines: List[str]) -> bool:
    """Write the verbatim config block plus a build summary into *output_dir*.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = output_dir / "runtime_by_route_runlog.txt"

    source_file = resolve_source_file()
    if source_file is None:
        config_text = "(config block unavailable: interactive session, no __file__ on disk)"
        source_display = "<interactive>"
    else:
        try:
            config_text = extract_config_block(source_file)
        except (OSError, ValueError) as exc:
            logging.error("Could not extract config block for run log: %s", exc)
            return False
        source_display = str(source_file)

    lines: List[str] = [
        "=" * 72,
        "ROUTE RUNTIME ROLLUP RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {output_dir}",
        f"Source script:    {source_display}",
        "",
        "-" * 72,
        "BUILD SUMMARY",
        "-" * 72,
        *summary_lines,
        "",
        "-" * 72,
        "CONFIGURATION (verbatim from source)",
        "-" * 72,
        config_text,
        "=" * 72,
    ]

    try:
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logging.info("Run log saved to '%s'.", log_path)
        return True
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False


# =============================================================================
# PIPELINE
# =============================================================================


def run(cfg: Config) -> Dict[str, pd.DataFrame]:
    """Execute the full route-runtime pipeline and write all artifacts.

    Args:
        cfg: Resolved configuration.

    Returns:
        Mapping with keys ``panel`` (route x month) and ``rollup`` (route level).
    """
    if not cfg.require_complete_trips:
        logging.warning("Endpoint checks disabled. Trip runtimes may include partial trips.")
    stop_visits = load_stop_visits(
        cfg.stop_visits_path, require_complete_trips=cfg.require_complete_trips
    )
    trips = load_trips_performed(
        cfg.trips_performed_path, require_complete_trips=cfg.require_complete_trips
    )
    runtimes = compute_trip_runtimes(
        stop_visits, verify_against=trips if cfg.require_complete_trips else None
    )
    joined = join_route_attributes(runtimes, trips)

    if cfg.routes_to_include:
        keep = {str(r) for r in cfg.routes_to_include}
        joined = joined.loc[joined["route_id"].astype(str).isin(keep)]
    if cfg.routes_to_exclude:
        drop = {str(r) for r in cfg.routes_to_exclude}
        joined = joined.loc[~joined["route_id"].astype(str).isin(drop)]

    retained, _outliers = trim_outliers(joined, cfg.trim_frac)
    retained = add_month(retained)
    panel = aggregate_route_month(retained)

    window = select_window(panel["month"].tolist(), cfg.end_month, cfg.window_months)
    rollup = reduce_to_route(
        panel,
        window,
        normalize_by_month=cfg.normalize_by_month,
        min_obs_per_month=cfg.min_obs_per_month,
    )

    paths = export_outputs(panel, rollup, cfg.output_dir)
    for p in paths:
        logging.info("Wrote: %s", p)

    agg_label = (
        "normalized (equal month weight)"
        if cfg.normalize_by_month
        else "naive (pooled observations)"
    )
    summary_lines = [
        f"Routes in rollup:   {len(rollup)}",
        f"Months in panel:    {panel['month'].nunique() if not panel.empty else 0}",
        f"Window applied:     {window[0] if window else 'none'}.."
        f"{window[-1] if window else 'none'} ({len(window)} month(s))",
        f"Aggregation:        {agg_label}",
        f"Panel rows:         {len(panel)}",
        f"Require matching trip endpoints: {cfg.require_complete_trips}",
    ]
    if not write_run_log(cfg.output_dir, summary_lines) and REQUIRE_RUN_LOG:
        raise RuntimeError(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to suppress this "
            "error when a sidecar file is genuinely impossible."
        )

    return {"panel": panel, "rollup": rollup}


# =============================================================================
# CLI / MAIN
# =============================================================================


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


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the command-line argument parser."""
    p = argparse.ArgumentParser(
        description="Route-level windowed running-time features from TIDES stop_visits.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--stop-visits",
        default=STOP_VISITS_PATH,
        help="Path to stop_visits CSV or Parquet, or a folder.",
    )
    p.add_argument(
        "--trips-performed",
        default=TRIPS_PERFORMED_PATH,
        help="Path to trips_performed CSV or Parquet, or a folder.",
    )
    p.add_argument("--output-dir", default=OUTPUT_DIR, help="Directory for outputs.")
    p.add_argument(
        "--require-complete-trips",
        action=argparse.BooleanOptionalAction,
        default=REQUIRE_COMPLETE_TRIPS,
        help="Verify trip endpoints. --no-require-complete-trips allows partial runtimes.",
    )
    p.add_argument(
        "--trim-frac",
        type=float,
        default=TRIM_FRAC,
        help="Tail fraction trimmed per trip (e.g. 0.01 for 1%%). 0 disables.",
    )
    p.add_argument(
        "--window-months",
        type=int,
        default=WINDOW_MONTHS,
        help="Trailing window length in months, e.g. 12, 24, 36 (0 = all months).",
    )
    p.add_argument(
        "--normalize",
        action=argparse.BooleanOptionalAction,
        default=NORMALIZE_BY_MONTH,
        help="Average monthly means (--normalize) vs pool observations (--no-normalize).",
    )
    p.add_argument(
        "--end-month",
        default=END_MONTH,
        help="Right edge of the window as YYYY-MM (empty = latest month present).",
    )
    p.add_argument(
        "--min-obs-per-month",
        type=int,
        default=MIN_OBS_PER_MONTH,
        help="Drop (route, month) cells with fewer observed trips than this.",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Validates placeholder paths before doing any work.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = build_arg_parser()
    args = parser.parse_args(notebook_safe_argv(argv))

    if (
        args.stop_visits == r"Path\To\Your\stop_visits.csv"
        or args.trips_performed == r"Path\To\Your\trips_performed.csv"
    ):
        logging.warning(
            "STOP_VISITS_PATH/TRIPS_PERFORMED_PATH are still placeholders. Update the "
            "CONFIGURATION section or pass --stop-visits/--trips-performed before running."
        )
        return 2

    cfg = Config(
        stop_visits_path=Path(args.stop_visits).expanduser(),
        trips_performed_path=Path(args.trips_performed).expanduser(),
        output_dir=Path(args.output_dir).expanduser(),
        trim_frac=args.trim_frac,
        require_complete_trips=args.require_complete_trips,
        window_months=args.window_months,
        normalize_by_month=args.normalize,
        end_month=args.end_month,
        min_obs_per_month=args.min_obs_per_month,
        routes_to_include=ROUTES_TO_INCLUDE,
        routes_to_exclude=ROUTES_TO_EXCLUDE,
    )

    if not cfg.stop_visits_path.exists():
        logging.warning("stop_visits not found: %s", cfg.stop_visits_path)
        return 1
    if not cfg.trips_performed_path.exists():
        logging.warning("trips_performed not found: %s", cfg.trips_performed_path)
        return 1

    try:
        run(cfg)
    except (ValueError, OSError, KeyError) as exc:
        logging.error("Check the TIDES inputs. %s", exc)
        return 1
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
