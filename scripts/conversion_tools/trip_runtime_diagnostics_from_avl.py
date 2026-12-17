"""Produce trip-level runtime diagnostics and a schedule performance review.

This module analyzes observed bus trips to evaluate how actual runtime and timing
deviations compare to scheduled values. It generates both row-level flags and
summary statistics, emphasizing on-time performance (OTP) and 85th-percentile runtime.

Designed to support schedule tuning, the script suggests time-of-day bands using
Fisher–Jenks segmentation and provides visual diagnostics for start time, runtime,
and deviation patterns.

Accepts TIDES trips_performed Parquet or CSVs of trip observations with key timestamp columns.

Outputs
-------
Written per route (and per direction when ``SPLIT_BY_DIRECTION`` is True) under
``OUTPUT_ROOT_DIR/<route>/[<direction>/]``, where ``<day>`` is the service-day
tag (e.g. ``WEEKDAY``):

- ``events_retained_<day>.csv`` - trips kept for analysis (minus trimmed
  outliers when ``TRIM_OUTLIERS`` is True), with deviations and OTP compliance
  flags.
- ``events_excluded_<day>.csv`` - outlier trips trimmed from the analysis
  (only when ``WRITE_EXCLUSIONS`` is True).
- ``trip_summary_<day>.xlsx`` - summarized runtime and OTP statistics per trip.
- ``time_bands_<day>.xlsx`` - suggested time-of-day bands for runtime
  adjustment.
- ``low_sample_start_times_<day>.csv`` - start times with unusually low sample
  counts, for data-quality review.
- ``plots/*.png`` - diagnostic plots (start/finish/runtime deviation boxplots
  and a scheduled vs. 85th-percentile runtime bar chart).

Typical usage
-------------
Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
Pro's Python window, or a Jupyter notebook.
"""

from __future__ import annotations

import difflib
import logging
import re
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Callable, Final, Iterable, List, Sequence

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

INPUT_ROOT_DIR: Final[Path] = Path(r"Path\To\Your\Data_Folder_with_observed_trips")
OUTPUT_ROOT_DIR: Final[Path] = Path(r"Path\To\Your\Output_Folder")

ROUTES_TO_INCLUDE: Final[list[str]] = []  # optional whitelist, e.g. ["101", "202"]; empty → all

DATE_START: Final[pd.Timestamp] = pd.Timestamp("2024-06-30")
DATE_END: Final[pd.Timestamp] = pd.Timestamp("2025-07-24")

LOW_SAMPLE_FRAC: Final[float] = 0.20  # 20 % of the median n_events

MAX_TIME_BANDS: Final[int | None] = 6  # None ⇒ no hard cap
ENFORCE_MIN_BAND_SIZE: Final[bool] = True  # toggle merging on/off
MIN_BAND_SIZE: Final[int] = 2  # ignored when above is False

WRITE_EXCLUSIONS: Final[bool] = True  # write events_excluded_*.csv
SPLIT_BY_DIRECTION: Final[bool] = True  # keep current folder depth; False → flat

# Paired stems so all writers reference one source of truth
_RETAINED_STEM: Final[str] = "events_retained"
_EXCLUDED_STEM: Final[str] = "events_excluded"

EXCLUDE_DATES: Final[list[str]] = [
    "2025-01-01",
    "2025-01-20",
    "2025-02-17",
    "2025-05-26",
    "2025-06-19",
    "2025-07-04",
    "2025-09-01",
    "2025-10-13",
    "2025-11-11",
    "2025-11-27",
    "2025-11-28",
    "2025-12-25",
]

SERVICE_DAY_FILTER: Final[str | None] = "WEEKDAY"  # "SATURDAY" | "SUNDAY" | None

OTP_EARLY_MIN: Final[int] = -1
OTP_LATE_MIN: Final[int] = 6
OTP_TARGET_PCT: Final[float] = 85.0

TIME_COL_NAME: Final[str] = "trip_start_time"
_DOW_CHOICES: Final[set[str | None]] = {None, "", "WEEKDAY", "SATURDAY", "SUNDAY"}

# Outlier‑trimming settings (per‑trip)
TRIM_OUTLIERS: Final[bool] = True
TRIM_FRAC: Final[float] = 0.01  # drop shortest & longest 1 %

# ─── derived paths (initial stubs – reassigned per route in main()) ─── #
OUTPUT_DIR: Path = OUTPUT_ROOT_DIR
PLOTS_DIR: Path = OUTPUT_DIR / "plots"

# Valid directions to enforce and normalize to (keep UPPERCASE strings)
ALLOWED_DIRECTIONS: List[str] = [
    "NORTHBOUND",
    "SOUTHBOUND",
    "EASTBOUND",
    "WESTBOUND",
    "LOOP",
]

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

# ---------------------------------------------------------------------
# TYPE ALIASES
# ---------------------------------------------------------------------

# Plain assignment rather than a ``TypeAlias`` annotation: ``typing.TypeAlias``
# needs Python 3.10, and this script must import on ArcGIS Pro's Python 3.9.
PlotFunc = Callable[[pd.DataFrame], None]

# =============================================================================
# FUNCTIONS
# =============================================================================


def _detect_sep(path: Path) -> str:
    """Return delimiter based on extension (csv → comma, others → tab)."""
    return "," if path.suffix.lower() == ".csv" else "\t"


def _ensure_plot_dirs() -> None:
    PLOTS_DIR.mkdir(parents=True, exist_ok=True)


def _trim_pct(series: pd.Series, frac: float = TRIM_FRAC) -> pd.Series:
    """Trim the lowest and highest *frac* proportion of values."""
    if series.empty or frac <= 0:
        return series
    lo = series.quantile(frac)
    hi = series.quantile(1 - frac)
    return series[(series >= lo) & (series <= hi)]


def _safe_plot(plot_func: PlotFunc, df: pd.DataFrame) -> None:
    """Safely call a plotting function if the DataFrame is not empty.

    Args:
        plot_func: A function that takes a DataFrame and produces a plot.
        df: Data to plot. If empty, the plot function is not called.
    """
    if not df.empty:
        plot_func(df)
    else:
        logging.warning("   ⚠  No rows after filters; skipping plots.")


def normalize_direction_value(value: str, allowed: List[str]) -> str:
    """Coerce a free-text direction to one of the allowed values.

    Uses difflib to guess the closest allowed label. Always returns one of
    ``allowed``. Emits a warning if the original does not exactly match.

    Examples:
        "NOTHTBOUND" -> "NORTHBOUND"
        "west bound" -> "WESTBOUND"
    """
    val = (value or "").strip().upper()
    if val in allowed:
        return val
    guess = difflib.get_close_matches(val, allowed, n=1, cutoff=0.6)
    if guess:
        fixed = guess[0]
        warnings.warn(f"Direction normalized: {value!r} → {fixed!r}", RuntimeWarning, stacklevel=2)
        return fixed
    warnings.warn(
        f"Unrecognized direction {value!r}; defaulting to 'LOOP'", RuntimeWarning, stacklevel=2
    )
    return "LOOP"


def normalize_directions_column(df: pd.DataFrame, allowed: List[str]) -> pd.DataFrame:
    """Normalize the 'Direction' column in place to the allowed list."""
    df = df.copy()
    df["Direction"] = (
        df["Direction"].astype(str).map(lambda s: normalize_direction_value(s, allowed))
    )
    return df


def normalize_legacy_directions(df: pd.DataFrame, allowed: List[str]) -> pd.DataFrame:
    """Normalize 'Direction' on legacy rows only; TIDES rows keep their 0/1 IDs.

    Rows are told apart by the ``_is_tides`` flag that :func:`load_trip_files`
    sets per file, so a mixed CLEVER/TIDES batch normalizes just its CLEVER rows.
    A frame without the flag is treated as all legacy.
    """
    if "_is_tides" in df.columns:
        legacy = ~df["_is_tides"].astype(bool)
    else:
        legacy = pd.Series(True, index=df.index)
    if not legacy.any():
        return df
    df = df.copy()
    df.loc[legacy, "Direction"] = normalize_directions_column(df.loc[legacy], allowed)["Direction"]
    return df


# -----------------------------------------------------------------------------
# ROUTE DISCOVERY HELPERS
# -----------------------------------------------------------------------------

_route_token_re = re.compile(r"([0-9]{1,4})")

# A TIDES trips_performed file is recognised by this column; route discovery
# and the loader share the test so they never disagree about a file's schema.
_TIDES_MARKER_COL: Final[str] = "schedule_trip_start"

# Internal column holding each trip's operating date (normalized datetime).
# TIDES rows take it from ``service_date``; legacy rows from the scheduled
# start's clock date. Dropped before any output is written.
_SERVICE_DATE_COL: Final[str] = "_service_date"


def _is_tides_columns(columns: Iterable[str]) -> bool:
    """Return True when *columns* belong to a TIDES trips_performed file."""
    return _TIDES_MARKER_COL in set(columns)


def _clean_route_id(raw: str | float | int) -> str:
    """Canonical 1‑to‑4 digit route ID from a Route cell."""
    txt = str(raw)
    m = _route_token_re.search(txt)
    if not m:
        raise ValueError(f"Cannot parse route from value {txt!r}")
    return m.group(1).lstrip("0") or "0"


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


def _discover_route_csvs(
    root: Path,
    wanted: set[str] | None = None,
) -> dict[str, list[Path]]:
    """Crawl *root* recursively and build {route → [files]}.

    A file is linked to **every** route ID that appears in its chosen route column
    (prefers a human-readable ``Route`` column over ID-like columns such as
    ``RouteID``). Mixed files get processed by each relevant route run.

    The selected route column may be “Route”, “routeName”, “Route_ID”, etc.
    TIDES trips_performed files always use ``route_id``: their other route-like
    columns (``route_type``, ``route_type_agency``) describe the mode, and
    ``convert_to_tides_trips_performed.py`` leaves them blank.
    Honors *wanted* whitelist (1-to-4 digit IDs with leading zeros stripped).
    """
    buckets: dict[str, list[Path]] = defaultdict(list)
    route_hdr_re = re.compile(r"\s*route\w*\s*", flags=re.I)

    files = sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".csv", ".parquet"}
    )
    parquet_stems = {p.stem.casefold() for p in files if p.suffix.lower() == ".parquet"}
    if any(p.suffix.lower() == ".csv" and p.stem.casefold() in parquet_stems for p in files):
        raise ValueError("CSV and Parquet copies share a name. Select one export tree.")
    for p in files:
        try:
            # Read just the header to find a Route-like column.
            if p.suffix.lower() == ".parquet":
                header = _parquet_frame(p, columns=[]).columns.tolist()
                if not _is_tides_columns(header):
                    continue
            else:
                header = pd.read_csv(p, sep=_detect_sep(p), nrows=0).columns.tolist()
            route_like = [c for c in header if route_hdr_re.fullmatch(c)]

            if _is_tides_columns(header):
                if "route_id" not in header:
                    raise KeyError("TIDES file has no route_id column")
                route_col = "route_id"
            elif not route_like:
                raise KeyError("no route-like column")
            # Prefer the human-readable 'Route' column when present.
            elif "Route" in route_like:
                route_col = "Route"
            else:
                # Otherwise prefer a non-ID route-like column (e.g., routeName) over RouteID.
                non_id = [c for c in route_like if not re.search(r"id\s*$", c, flags=re.I)]
                route_col = non_id[0] if non_id else route_like[0]

        except (OSError, ValueError, KeyError, UnicodeDecodeError) as e:
            if p.suffix.lower() == ".parquet":
                raise ValueError(f"Check {p}: {e}") from e
            logging.warning("!! %s: %s; skipped", p.name, e)
            continue

        try:
            if p.suffix.lower() == ".parquet":
                routes = _parquet_frame(p, columns=[route_col])[route_col].dropna().unique()
            else:
                routes = (
                    pd.read_csv(
                        p, sep=_detect_sep(p), usecols=[route_col], dtype=str, low_memory=False
                    )[route_col]
                    .dropna()
                    .unique()
                )
            ids = {_clean_route_id(r) for r in routes}
        except (OSError, ValueError, KeyError, UnicodeDecodeError) as e:
            if p.suffix.lower() == ".parquet":
                raise ValueError(f"Check {p}: {e}") from e
            logging.warning("!! %s: %s; skipped", p.name, e)
            continue

        if wanted:
            ids &= wanted
        if not ids:
            continue  # file has no wanted routes

        for rid in ids:
            buckets[rid].append(p)

    return buckets


def load_trip_files(files: Iterable[Path]) -> pd.DataFrame:
    """Load and concatenate observed trip CSV files.

    Each file is mapped onto the internal schema before concatenation, so a
    batch may mix legacy CLEVER exports and TIDES trips_performed files.

    Args:
        files: List of file paths to read.

    Returns:
        Combined DataFrame with parsed time columns and unified schema.
    """
    frames = [
        _normalize_trip_frame(
            _parquet_frame(p)
            if p.suffix.lower() == ".parquet"
            else pd.read_csv(p, sep=_detect_sep(p), dtype=str, low_memory=False)
        )
        for p in files
    ]
    return pd.concat(frames, ignore_index=True)


def _normalize_trip_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Map one file's rows onto the internal (legacy CLEVER) schema.

    Adds ``_is_tides`` (which rows skip legacy direction normalization) and
    ``_SERVICE_DATE_COL`` (each trip's operating date, used by the date-range,
    holiday, and day-type filters).
    """
    # Detect TIDES format
    if _is_tides_columns(df.columns):
        # Filter for 'In service' and remove 'Canceled'
        if "trip_type" in df.columns:
            # Normalize to lower/title case if needed, but assuming standard TIDES casing
            # TIDES typically uses "In service", "Deadhead", etc.
            df = df.loc[df["trip_type"].fillna("In service") == "In service"].copy()
        if "schedule_relationship" in df.columns:
            df = df.loc[df["schedule_relationship"].fillna("Scheduled") != "Canceled"].copy()

        # Rename columns to legacy internal names
        rename_map = {
            "route_id": "Route",
            "direction_id": "Direction",
            "trip_id_performed": "TripID",
            "schedule_trip_start": "Scheduled Start Time",
            "schedule_trip_end": "Scheduled Finish Time",
            "actual_trip_start": "Actual Start Time",
            "actual_trip_end": "Actual Finish Time",
        }
        df = df.rename(columns=rename_map)

        # Convert timestamps
        for col in (
            "Scheduled Start Time",
            "Scheduled Finish Time",
            "Actual Start Time",
            "Actual Finish Time",
        ):
            df[col] = pd.to_datetime(df[col], errors="coerce")

        # Derive trip_start_time (HH:MM) from the full timestamp
        # Format as HH:MM
        df[TIME_COL_NAME] = df["Scheduled Start Time"].dt.strftime("%H:%M")

        # Ensure Direction is string for consistent handling
        if "Direction" in df.columns:
            df["Direction"] = df["Direction"].astype(str)

        # TIDES service_date is the operating day: a Friday owl trip that
        # starts at 00:30 Saturday still has Friday's service_date.
        sched_date = df["Scheduled Start Time"].dt.normalize()
        if "service_date" in df.columns:
            supplied = pd.to_datetime(df["service_date"], errors="coerce").dt.normalize()
            df[_SERVICE_DATE_COL] = supplied.fillna(sched_date)
        else:
            df[_SERVICE_DATE_COL] = sched_date

        # Flag as TIDES so we can skip legacy normalization steps
        df["_is_tides"] = True

    else:
        # Legacy Logic
        for col in (
            "Scheduled Start Time",
            "Scheduled Finish Time",
            "Actual Start Time",
            "Actual Finish Time",
        ):
            df[col] = pd.to_datetime(df[col], errors="coerce")
        df[_SERVICE_DATE_COL] = df["Scheduled Start Time"].dt.normalize()
        df["_is_tides"] = False

    return df


def _service_dates(df: pd.DataFrame) -> pd.Series:
    """Return each trip's operating date as a normalized datetime Series.

    Uses ``_SERVICE_DATE_COL`` when :func:`load_trip_files` added it, otherwise
    the scheduled start's clock date.
    """
    if _SERVICE_DATE_COL in df.columns:
        return df[_SERVICE_DATE_COL]
    return df["Scheduled Start Time"].dt.normalize()


def extract_trip_start_time(df: pd.DataFrame, trip_col: str = "Trip") -> pd.DataFrame:
    """Extract trip start time (HH:MM) from a Trip column.

    Rows that already have a start time (e.g. TIDES rows, which derive it from
    the scheduled start) keep it; only missing values are extracted, so legacy
    rows in a mixed CLEVER/TIDES batch still get one.

    Args:
        df: Trip data with a string-based Trip column.
        trip_col: Name of the Trip column to extract time from.

    Returns:
        Copy of input DataFrame with a populated 'trip_start_time' column.
    """
    pattern = r"^\s*([0-2]?\d:[0-5]\d)"
    if TIME_COL_NAME in df.columns:
        missing = df[TIME_COL_NAME].isna()
        if not missing.any() or trip_col not in df.columns:
            return df
        df = df.copy()
        df.loc[missing, TIME_COL_NAME] = df.loc[missing, trip_col].str.extract(pattern)[0]
        return df

    df = df.copy()
    df[TIME_COL_NAME] = df[trip_col].str.extract(pattern)[0]
    return df


def filter_date_range(df: pd.DataFrame) -> pd.DataFrame:
    """Filter trips to only those within the configured date range.

    Args:
        df: Trip records with 'Scheduled Start Time' as datetime (and, from
            :func:`load_trip_files`, each trip's service date).

    Returns:
        Filtered DataFrame with rows whose service date falls from DATE_START
        through DATE_END, inclusive (all of DATE_END's trips are kept, not just
        those at midnight).
    """
    start_date = _service_dates(df)
    return df.loc[start_date.between(DATE_START.normalize(), DATE_END.normalize())].copy()


def filter_routes(df: pd.DataFrame, wanted: set[str]) -> pd.DataFrame:
    """Filter trips to only those matching desired route IDs.

    Args:
        df: Trip data with a 'Route' column.
        wanted: Canonical route IDs (1–4 digits, leading zeros removed).

    Returns:
        Subset of DataFrame containing only wanted route IDs.
    """
    wanted_canon = {str(x).lstrip("0") for x in wanted}
    route_num = df["Route"].astype(str).str.extract(r"^\s*([0-9]{1,4})")[0].str.lstrip("0")
    return df.loc[route_num.isin(wanted_canon)].copy()


def filter_holidays(df: pd.DataFrame, dates: Iterable[str]) -> pd.DataFrame:
    """Remove trips that occur on excluded holiday dates.

    Args:
        df: Trip data with 'Scheduled Start Time' as datetime (and, from
            :func:`load_trip_files`, each trip's service date).
        dates: Iterable of holiday service dates as YYYY-MM-DD strings.

    Returns:
        DataFrame excluding rows on the given dates.
    """
    bad = {pd.to_datetime(d).date() for d in dates}
    return df.loc[~_service_dates(df).dt.date.isin(bad)].copy()


def filter_service_day(df: pd.DataFrame, which: str | None) -> pd.DataFrame:
    """Filter trips by service day: WEEKDAY, SATURDAY, or SUNDAY.

    Args:
        df: Trip data with 'Scheduled Start Time' as datetime (and, from
            :func:`load_trip_files`, each trip's service date, whose weekday
            is used).
        which: Day type to keep. Must be 'WEEKDAY', 'SATURDAY', 'SUNDAY', or None.

    Returns:
        DataFrame filtered to the selected day type.
    """
    if which not in _DOW_CHOICES:
        raise ValueError("SERVICE_DAY_FILTER must be WEEKDAY, SATURDAY, SUNDAY or None")
    if not which:
        return df
    dow = _service_dates(df).dt.dayofweek
    keep = (dow <= 4) if which == "WEEKDAY" else (dow == 5 if which == "SATURDAY" else dow == 6)
    return df.loc[keep].copy()


def add_deviation_cols(df: pd.DataFrame) -> pd.DataFrame:
    """Add schedule vs. actual time deviation columns to the DataFrame.

    Args:
        df: Trip data with scheduled and actual time columns.

    Returns:
        DataFrame with new columns for start/finish/runtime deviations.
    """
    df = df.copy()
    df["start_dev_min"] = (
        df["Actual Start Time"] - df["Scheduled Start Time"]
    ).dt.total_seconds() / 60
    df["finish_dev_min"] = (
        df["Actual Finish Time"] - df["Scheduled Finish Time"]
    ).dt.total_seconds() / 60
    df["scheduled_runtime_min"] = (
        df["Scheduled Finish Time"] - df["Scheduled Start Time"]
    ).dt.total_seconds() / 60
    df["actual_runtime_min"] = (
        df["Actual Finish Time"] - df["Actual Start Time"]
    ).dt.total_seconds() / 60
    df["runtime_dev_min"] = df["actual_runtime_min"] - df["scheduled_runtime_min"]
    return df


def add_otp_flag(df: pd.DataFrame) -> pd.DataFrame:
    """Add both legacy *on_time* and new *within_window* boolean columns.

    The columns are identical for one release cycle so downstream code
    can migrate from *on_time* to *within_window* at leisure.

    A trip whose start deviation is unknown (no actual or scheduled start)
    gets ``<NA>`` rather than ``False``, so it never counts against OTP.
    """
    dev = df["start_dev_min"]
    flag = (
        dev.between(OTP_EARLY_MIN, OTP_LATE_MIN, inclusive="both")
        .astype("boolean")
        .mask(dev.isna())
    )
    return df.assign(on_time=flag, within_window=flag)


def _box_by_trip(
    df: pd.DataFrame,
    col: str,
    title: str,
    file_name: str,
    shade_range: tuple[float, float] | None = None,
) -> None:
    data = df[[TIME_COL_NAME, col]].dropna()
    plt.figure(figsize=(12, 5))
    sns.boxplot(data=data, x=TIME_COL_NAME, y=col, whis=(0, 100), showfliers=False)
    if shade_range:
        plt.axhspan(*shade_range, color="g", alpha=0.15)
    plt.axhline(0, color="black", linewidth=0.8)
    plt.title(title)
    plt.ylabel("Minutes")
    plt.xlabel("Scheduled trip start")
    plt.xticks(rotation=90)
    plt.tight_layout()
    _ensure_plot_dirs()
    plt.savefig(PLOTS_DIR / file_name, dpi=150)
    plt.close()


def plot_start_dev_shaded(df: pd.DataFrame) -> None:
    """Create a boxplot of start-time deviations with OTP shading.

    Args:
        df: Trip data with 'start_dev_min' and 'trip_start_time' columns.
    """
    _box_by_trip(
        df,
        "start_dev_min",
        "Start‑time deviation – shaded OTP window",
        "box_start_dev_shaded.png",
        shade_range=(OTP_EARLY_MIN, OTP_LATE_MIN),
    )


def plot_start_dev_plain(df: pd.DataFrame) -> None:
    """Box‑plot start‑time deviation without OTP shading.

    Args:
        df: Fully filtered trip‑level data containing
            ``'start_dev_min'`` and ``'trip_start_time'`` columns.
    """
    _box_by_trip(
        df,
        "start_dev_min",
        "Start‑time deviation",
        "box_start_dev.png",
    )


def plot_finish_dev_shaded(df: pd.DataFrame) -> None:
    """Box‑plot finish‑time deviation with the OTP window shaded.

    Args:
        df: Trip‑level DataFrame with ``'finish_dev_min'`` present.
    """
    _box_by_trip(
        df,
        "finish_dev_min",
        "Finish‑time deviation – shaded OTP window",
        "box_finish_dev_shaded.png",
        shade_range=(OTP_EARLY_MIN, OTP_LATE_MIN),  # same thresholds for illustration
    )


def plot_finish_dev_plain(df: pd.DataFrame) -> None:
    """Box‑plot finish‑time deviation without shading.

    Args:
        df: Trip‑level DataFrame with ``'finish_dev_min'`` present.
    """
    _box_by_trip(
        df,
        "finish_dev_min",
        "Finish‑time deviation",
        "box_finish_dev.png",
    )


def plot_runtime_dev(df: pd.DataFrame) -> None:
    """Box‑plot runtime deviation (actual – scheduled) by trip.

    Args:
        df: Trip‑level DataFrame with ``'runtime_dev_min'`` present.
    """
    _box_by_trip(
        df,
        "runtime_dev_min",
        "Runtime deviation by trip",
        "box_runtime_dev.png",
    )


def _day_tag() -> str:
    return (SERVICE_DAY_FILTER or "ALL").upper()


def write_row_level(df: pd.DataFrame) -> None:
    """CSV of events retained for analysis (after all filters and outlier trimming).

    Rows trimmed as outliers go to ``events_excluded_*.csv`` (see
    :func:`export_trimmed_outliers`) instead, so the two files never overlap.
    """
    if TRIM_OUTLIERS:
        df = df.loc[~flag_trimmed_outliers(df)]
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    lead = ["Route", "Direction", "TripID", TIME_COL_NAME]
    ordered = df[lead + [c for c in df.columns if c not in lead]].sort_values(
        by=["Route", "Direction", TIME_COL_NAME, "TripID"],
        ignore_index=True,
    )
    ordered.to_csv(
        OUTPUT_DIR / f"{_RETAINED_STEM}_{_day_tag()}.csv",
        index=False,
    )


def _sched_mode_with_warning(s: pd.Series, trip_id: str | int) -> float:
    """Return the (possibly multi‑modal) mode of *s*, warning if ambiguous."""
    modes = s.mode(dropna=True)
    if modes.empty:
        return float("nan")
    if len(modes) > 1:
        warnings.warn(
            f"TripID {trip_id} has multiple scheduled runtimes "
            f"{modes.tolist()}; using their median.",
            RuntimeWarning,
            stacklevel=2,
        )
    return modes.median() if len(modes) > 1 else modes.iloc[0]


def write_summary_table(df: pd.DataFrame) -> pd.DataFrame:
    """Summarise each start-time token and save an XLSX sheet.

    ``n_events`` and ``otp_pct`` both count only trips whose start deviation
    is known (non-null ``on_time``); a start time with none has blank OTP and
    a blank ``under_target``.
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    trip_grp = df.groupby(TIME_COL_NAME, sort=False)
    summary = trip_grp.agg(
        n_events=("on_time", "count"),
        otp_pct=("on_time", lambda s: s.dropna().astype(float).mean() * 100.0),
    )

    summary["scheduled_runtime_mode"] = trip_grp["scheduled_runtime_min"].apply(
        lambda s: _sched_mode_with_warning(s, trip_id=s.name)
    )

    def _runtime_stats(series: pd.Series) -> pd.Series:
        data = _trim_pct(series) if TRIM_OUTLIERS else series
        return pd.Series(
            {
                "runtime_mean_min": data.mean(),
                "runtime_median_min": data.median(),
                "runtime_p85_min": data.quantile(0.85),
            }
        )

    # SeriesGroupBy.apply stacks each group's stats into a (start time, stat)
    # MultiIndex Series; unstack turns the stat level back into columns.
    _runtime_df = trip_grp["actual_runtime_min"].apply(_runtime_stats)
    if isinstance(_runtime_df.index, pd.MultiIndex):
        _runtime_df = _runtime_df.unstack()  # noqa: PD010 - pivot_table fails on a Series
    summary = summary.join(_runtime_df)

    # New, clearer columns kept in parallel for one cycle
    summary["pct_within_window"] = summary["otp_pct"]
    summary["under_target"] = (
        (summary["otp_pct"] < OTP_TARGET_PCT).astype("boolean").mask(summary["otp_pct"].isna())
    )
    summary["below_target_pct"] = summary["under_target"]

    # Chronological order improves readability
    summary = summary.reset_index(drop=False)
    summary = summary.sort_values(by=TIME_COL_NAME, ignore_index=True)

    summary.to_excel(
        OUTPUT_DIR / f"trip_summary_{_day_tag()}.xlsx",
        index=False,
        engine="openpyxl",
    )
    return summary


def plot_runtime_p85_vs_sched(df: pd.DataFrame) -> None:
    """Bar‐plot scheduled vs. 85th‑percentile runtime for each start time.

    The function computes, for every distinct ``trip_start_time`` token:

    * **Scheduled runtime** – the modal (most common) scheduled runtime
      across trips starting at that time (with ambiguity warnings via
      ``_sched_mode_with_warning``).

    * **85th‑percentile actual runtime** – calculated on actual runtimes
      after optional outlier trimming (controlled by ``TRIM_OUTLIERS`` and
      ``TRIM_FRAC``).

    A grouped bar chart is saved to
    ``PLOTS_DIR / "bar_runtime_p85_vs_sched.png"``.  It visually highlights
    start‑times where the observed P85 runtime exceeds the scheduled value.

    Parameters
    ----------
    df : pandas.DataFrame
        Fully filtered trip‑level data for a single route.

    Notes:
    -----
    * Relies on the global constants ``TIME_COL_NAME``, ``TRIM_OUTLIERS``,
      and ``TRIM_FRAC`` defined earlier in the module.
    * Uses the helper ``_sched_mode_with_warning`` for scheduled runtimes
      and ``_trim_pct`` for optional outlier removal.
    """
    if df.empty:
        logging.warning("   ⚠  No rows after filters; skipping plots.")
        return

    # ── 1.  Aggregate per start‑time token ────────────────────────────
    grp = df.groupby(TIME_COL_NAME, sort=False)

    sched_runtime = grp["scheduled_runtime_min"].apply(
        lambda s: _sched_mode_with_warning(s, trip_id=s.name)
    )

    def _p85(series: pd.Series) -> float:
        data = _trim_pct(series, TRIM_FRAC) if TRIM_OUTLIERS else series
        return data.quantile(0.85)

    p85_runtime = grp["actual_runtime_min"].apply(_p85)

    summary = pd.DataFrame(
        {
            "trip_start_time": sched_runtime.index,
            "scheduled_min": sched_runtime.to_numpy(),
            "p85_min": p85_runtime.to_numpy(),
        }
    ).dropna(subset=["scheduled_min", "p85_min"])

    if summary.empty:
        logging.warning("   ⚠  No valid data for runtime P85 vs. scheduled plot.")
        return

    # ── 2.  Reshape to long format for seaborn ────────────────────────
    tidy = summary.melt(
        id_vars="trip_start_time",
        value_vars=["scheduled_min", "p85_min"],
        var_name="type",
        value_name="runtime_min",
    )

    # ── 3.  Plot ──────────────────────────────────────────────────────
    n_tokens = summary.shape[0]
    fig_w = max(12, n_tokens * 0.45)  # widen for many start‑times
    plt.figure(figsize=(fig_w, 6))
    sns.barplot(
        data=tidy,
        x="trip_start_time",
        y="runtime_min",
        hue="type",
        dodge=True,
    )

    plt.title("Scheduled vs. 85th‑percentile runtime by trip start time")
    plt.xlabel("Scheduled trip start (HH:MM)")
    plt.ylabel("Runtime (minutes)")
    plt.xticks(rotation=90)
    plt.legend(title="", labels=["Scheduled", "85th‑percentile"], loc="upper right")
    plt.tight_layout()

    _ensure_plot_dirs()
    plt.savefig(PLOTS_DIR / "bar_runtime_p85_vs_sched.png", dpi=150)
    plt.close()


# -----------------------------------------------------------------------------
# DIRECTION HELPER
# -----------------------------------------------------------------------------

_DIR_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9]+", flags=re.I)


def _dir_slug(value: str | int | float | None) -> str:
    """Return a filesystem‑safe slug for *value* (e.g., `0_Westbound`)."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return "unknown"

    txt = str(value).strip()
    # Common English labels → deterministic slugs so that 0/1 and text agree
    canonical = {
        "0": "0_Westbound",
        "1": "1_Eastbound",
        "2": "2_Northbound",
        "3": "3_Southbound",
        "WESTBOUND": "0_Westbound",
        "EASTBOUND": "1_Eastbound",
        "NORTHBOUND": "2_Northbound",
        "SOUTHBOUND": "3_Southbound",
    }.get(txt.upper())

    if canonical:
        return canonical

    # Fallback – strip junk and collapse whitespace to “safe” slug
    clean = _DIR_SLUG_RE.sub("_", txt).strip("_")
    return clean or "unknown"


def flag_trimmed_outliers(
    df: pd.DataFrame,
    *,
    group_key: str = TIME_COL_NAME,
    runtime_col: str = "actual_runtime_min",
    frac: float = TRIM_FRAC,
) -> pd.Series:
    """Flag rows outside the ±*frac* runtime quantiles of their start time.

    Returns:
        Boolean Series aligned with *df*; ``True`` marks a trimmed outlier.
    """
    mask = pd.Series(False, index=df.index)
    if df.empty or frac <= 0:
        return mask

    for _, sub in df.groupby(group_key, sort=False):
        runtimes = sub[runtime_col]
        lo, hi = runtimes.quantile([frac, 1 - frac])
        mask.loc[sub.index] = (runtimes < lo) | (runtimes > hi)
    return mask


def export_trimmed_outliers(
    df: pd.DataFrame,
    *,
    group_key: str = TIME_COL_NAME,
    runtime_col: str = "actual_runtime_min",
    frac: float = TRIM_FRAC,
) -> None:
    """Write a CSV of rows dropped by the ±*frac* quantile filter."""
    if df.empty or frac <= 0 or not WRITE_EXCLUSIONS:
        return

    mask = flag_trimmed_outliers(df, group_key=group_key, runtime_col=runtime_col, frac=frac)
    if not mask.any():
        return

    outliers = df.loc[mask].reset_index(drop=True)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fname = OUTPUT_DIR / f"{_EXCLUDED_STEM}_{_day_tag()}.csv"
    outliers.to_csv(fname, index=False)
    logging.info("   ⤷ %d excluded rows ➜ %s", len(outliers), fname.name)


def log_low_sample_start_times(
    df: pd.DataFrame,
    thresh_frac: float = LOW_SAMPLE_FRAC,
    *,
    exclude_dates: Iterable[str] | None = None,
) -> None:
    """Save a CSV listing start‑times that have *unusually few* observations.

    A start‑time (e.g. “06:15”) is flagged when its row count is **below
    thresh_frac × median(row counts)** across all start‑times in *df*.

    The CSV (one per route) lives alongside the other artefacts and
    contains:

    * `trip_start_time – HH:MM string extracted earlier
    * `n_obs            – observations for that token after filtering
    * `dates_run        – comma‑separated YYYY‑MM‑DD service dates (the
      dates ``EXCLUDE_DATES`` is compared against)

    Parameters
    ----------
    df : pandas.DataFrame
        The fully filtered route‑level dataframe.
    thresh_frac : float, default `LOW_SAMPLE_FRAC
        Fraction of the median observation count below which a
        start‑time is considered under‑sampled.
    exclude_dates : Iterable[str] | None, optional
        Your current `EXCLUDE_DATES list (YYYY‑MM‑DD strings).
        Supplying it lets the function tell you which flagged dates are
        *not yet* excluded.
    """
    # ------------------------------------------------------------------ #
    # 1.  Observation counts per start‑time and threshold calculation.   #
    # ------------------------------------------------------------------ #
    counts = df.groupby(TIME_COL_NAME)["Actual Start Time"].count()
    if counts.empty:
        return  # no rows after earlier filters

    cutoff = float(counts.median()) * thresh_frac
    sparse_tokens = counts[counts.lt(cutoff)]
    if sparse_tokens.empty:
        return  # nothing to flag

    # ------------------------------------------------------------------ #
    # 2.  Assemble diagnostic rows, including the dates run.             #
    # ------------------------------------------------------------------ #
    sparse = df[TIME_COL_NAME].isin(sparse_tokens.index)
    warned_df = pd.DataFrame(
        {
            TIME_COL_NAME: df.loc[sparse, TIME_COL_NAME],
            "_run_date": _service_dates(df).loc[sparse],
        }
    ).assign(n_obs=lambda x: x.groupby(TIME_COL_NAME)["_run_date"].transform("size"))

    out = (
        warned_df.groupby(TIME_COL_NAME, sort=False)
        .agg(
            n_obs=("n_obs", "first"),
            dates_run=(
                "_run_date",
                lambda s: ", ".join(sorted({d.strftime("%Y-%m-%d") for d in s.dt.date})),
            ),
        )
        .reset_index()
    )

    # ------------------------------------------------------------------ #
    # 3.  Write the CSV and emit an actionable console message.          #
    # ------------------------------------------------------------------ #
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fname = OUTPUT_DIR / f"low_sample_start_times_{_day_tag()}.csv"
    out.to_csv(fname, index=False)

    logging.warning(
        "   ⚠  %d low‑sample start‑times logged (<%.0f%% of median obs) ➜ %s",
        len(out),
        thresh_frac * 100,
        fname.name,
    )

    # If an EXCLUDE_DATES list is provided, point out any new dates.
    if exclude_dates is not None:
        flagged_dates: set[str] = {
            d for dates_str in out["dates_run"] for d in dates_str.split(", ")
        }
        missing = flagged_dates - {str(d) for d in exclude_dates}
        if missing:
            logging.warning("      ↪ Consider adding these to EXCLUDE_DATES: %s", sorted(missing))


def _cum_sums(arr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    csum = np.insert(np.cumsum(arr), 0, 0.0)
    csum_sq = np.insert(np.cumsum(arr**2), 0, 0.0)
    return csum, csum_sq


def _ssq(csum: np.ndarray, csum_sq: np.ndarray, i: int, j: int) -> float:
    n = j - i
    if n == 0:
        return 0.0
    s, s2 = csum[j] - csum[i], csum_sq[j] - csum_sq[i]
    return s2 - (s * s) / n


def _fisher_jenks(values: Sequence[float], k: int) -> List[int]:
    arr = np.asarray(values, dtype=float)
    n = arr.size
    if not 2 <= k <= n:
        raise ValueError("k must be in 2‥n")

    csum, csum_sq = _cum_sums(arr)
    dp = np.full((k, n + 1), np.inf)
    idx = np.zeros((k, n + 1), dtype=int)

    dp[0, 1:] = [_ssq(csum, csum_sq, 0, m) for m in range(1, n + 1)]

    for g in range(1, k):
        for m in range(g + 1, n + 1):
            best, best_s = np.inf, g
            for s in range(g, m):
                cost = dp[g - 1, s] + _ssq(csum, csum_sq, s, m)
                if cost < best:
                    best, best_s = cost, s
            dp[g, m], idx[g, m] = best, best_s

    bkpts, m = [], n
    for g in range(k - 1, 0, -1):
        s = idx[g, m]
        bkpts.append(s)
        m = s
    return sorted(bkpts)  # len == k‑1


def _hhmm_series_to_minutes(s: pd.Series) -> pd.Series:
    """Convert an `HH:MM string to minutes after midnight.

    Accepts hours `00 through 29 so that after‑midnight tokens
    such as `"24:05" parse without error.  Any value that cannot be
    interpreted returns `NaN (float) so it can be removed later with
    `dropna().

    Parameters
    ----------
    s : pandas.Series
        Series of strings in *HH:MM* format.

    Returns:
    -------
    pandas.Series
        Numeric minutes after midnight (float); invalid inputs → NaN.
    """
    parts = s.str.split(":", n=1, expand=True)
    h = pd.to_numeric(parts[0], errors="coerce")
    m = pd.to_numeric(parts[1], errors="coerce")
    return h * 60 + m


# -----------------------------------------------------------------------------
#  PUBLIC API
# -----------------------------------------------------------------------------
def suggest_time_bands(
    summary: pd.DataFrame,
    *,
    max_bands: int | None = MAX_TIME_BANDS,
    enforce_min_size: bool = ENFORCE_MIN_BAND_SIZE,
    min_band_size: int = MIN_BAND_SIZE,
) -> pd.DataFrame:
    """Create Fisher–Jenks time‑of‑day bands from the 85th‑percentile runtime.

    Handles start‑time tokens up to 29:59 and works with older pandas
    versions that lack `reset_index(names=...).
    """
    need = {"trip_start_time", "runtime_p85_min"}
    miss = need - set(summary.columns)
    if miss:
        raise KeyError(f"summary missing columns {miss}")

    band_cols = ["band_id", "start_time", "end_time", "n_tokens", "p85_mean_min"]
    if summary.empty:
        return pd.DataFrame(columns=band_cols)

    # ── 1. prepare ordered DF with numeric surrogate _t ──────────────
    df = (
        summary[["trip_start_time", "runtime_p85_min"]]
        .assign(_t=_hhmm_series_to_minutes(summary["trip_start_time"]))
        .dropna(subset=["_t", "runtime_p85_min"])
        .sort_values("_t", kind="mergesort")
        .reset_index(drop=True)
    )

    # ── 2. Fisher–Jenks segmentation ─────────────────────────────────
    n = len(df)
    if n == 0:
        return pd.DataFrame(columns=band_cols)
    k0 = max(int(np.ceil(np.sqrt(n))), 2)
    k = k0 if max_bands is None or max_bands <= 0 else min(k0, max_bands)
    k = min(k, n)  # cannot form more bands than start times

    labels = np.zeros(n, dtype=int)
    if k >= 2:
        breaks = _fisher_jenks(df["runtime_p85_min"].to_numpy(), k=k)
        for _i, b in enumerate(breaks, start=1):
            labels[b:] += 1
    df["_band"] = labels

    # ── 3. optional merge of undersized bands ─────────────────────────
    if enforce_min_size and min_band_size > 1:
        changed = True
        while changed:
            sizes = df["_band"].value_counts().sort_index()
            small = sizes[sizes < min_band_size].index
            if small.empty or len(sizes) < 2:  # a lone band has no neighbour to join
                changed = False
                continue
            for bid in small:
                idx = int(sizes.index.get_loc(bid))
                opts = []
                if idx > 0:
                    left = sizes.index[idx - 1]
                    diff = abs(
                        df.loc[df["_band"] == bid, "runtime_p85_min"].mean()
                        - df.loc[df["_band"] == left, "runtime_p85_min"].mean()
                    )
                    opts.append((left, diff))
                if idx < len(sizes) - 1:
                    right = sizes.index[idx + 1]
                    diff = abs(
                        df.loc[df["_band"] == bid, "runtime_p85_min"].mean()
                        - df.loc[df["_band"] == right, "runtime_p85_min"].mean()
                    )
                    opts.append((right, diff))
                merge_into = min(opts, key=lambda t: t[1])[0]
                df.loc[df["_band"] == bid, "_band"] = merge_into

            # re‑number after merges
            remap = {old: new for new, old in enumerate(sorted(df["_band"].unique()))}
            df["_band"] = df["_band"].map(remap)

    # ── 4. assemble output table (pandas ≤1.5 compatible) ─────────────
    bands = (
        df.groupby("_band", sort=True, observed=True)
        .agg(
            start_time=("trip_start_time", "first"),
            end_time=("trip_start_time", "last"),
            n_tokens=("trip_start_time", "size"),
            p85_mean_min=("runtime_p85_min", "mean"),
        )
        .reset_index()  # '_band' -> column
        .rename(columns={"_band": "band_id"})
        .assign(band_id=lambda x: x["band_id"] + 1)
    )

    return bands


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:  # pragma: no cover
    """Run the end-to-end analysis for every route.

    * If ``SPLIT_BY_DIRECTION`` is **True** (default), rows are subdivided
      by the ``Direction`` column and written to
      ``<OUTPUT_ROOT>/<route>/<direction-slug>/``.
    * If **False**, all rows for the route are written directly to
      ``<OUTPUT_ROOT>/<route>/``.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # ------------------------------------------------------------------ #
    # 0.  Locate all CSVs and assign them to routes                      #
    # ------------------------------------------------------------------ #
    whitelist = {r.lstrip("0") for r in ROUTES_TO_INCLUDE} if ROUTES_TO_INCLUDE else None

    if INPUT_ROOT_DIR == Path(
        r"Path\To\Your\Data_Folder_with_observed_trips"
    ) or OUTPUT_ROOT_DIR == Path(r"Path\To\Your\Output_Folder"):
        logging.warning(
            "INPUT_ROOT_DIR and/or OUTPUT_ROOT_DIR are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2

    if not INPUT_ROOT_DIR.exists():
        logging.warning(
            "INPUT_ROOT_DIR does not exist: %s — update INPUT_ROOT_DIR in the CONFIGURATION "
            "section to your actual folder of observed trip CSV files before running.",
            INPUT_ROOT_DIR,
        )
        logging.info("Completed (no data processed — update INPUT_ROOT_DIR to proceed).")
        return 1

    logging.info("→ Crawling %s for CSV and Parquet …", INPUT_ROOT_DIR)
    try:
        route_files = _discover_route_csvs(INPUT_ROOT_DIR, whitelist)
    except ValueError as exc:
        logging.error("%s", exc)
        return 1

    if not route_files:
        logging.warning(
            "No input tables found under %s — ensure the folder contains CLEVER or TIDES "
            "trip exports and that INPUT_ROOT_DIR points to the correct location.",
            INPUT_ROOT_DIR,
        )
        logging.info("Completed (no data processed — no CSV files found).")
        return 1

    # ------------------------------------------------------------------ #
    # 1.  Process each route                                             #
    # ------------------------------------------------------------------ #
    for route, paths in sorted(route_files.items(), key=lambda t: int(t[0])):
        logging.info("— Processing route %s (%d files) …", route, len(paths))

        # ── 1 a.  Load + global filters (shared before direction split) ──
        base_df = (
            load_trip_files(paths)
            .pipe(extract_trip_start_time)
            .pipe(filter_date_range)
            .pipe(filter_routes, {route})
            .pipe(filter_holidays, EXCLUDE_DATES)
            .pipe(filter_service_day, SERVICE_DAY_FILTER)
            .pipe(add_deviation_cols)
            .pipe(add_otp_flag)  # adds both on_time & within_window
        )

        # Normalize directions on legacy rows only.
        # For TIDES, we preserve the 0/1 IDs as-is.
        base_df = normalize_legacy_directions(base_df, ALLOWED_DIRECTIONS)

        if base_df.empty:
            logging.warning("   ⚠  No rows left after filtering; skipping route.")
            continue

        # ── 1 b.  Quick sanity printout — median obs per start-time ──────
        logging.info(
            "   observation median: %s",
            base_df.groupby(TIME_COL_NAME)["Actual Start Time"].count().median(),
        )
        log_low_sample_start_times(
            base_df,
            thresh_frac=LOW_SAMPLE_FRAC,
            exclude_dates=EXCLUDE_DATES,
        )

        # Drop helper columns before any per-direction export
        base_df = base_df.drop(
            columns=[c for c in ("_is_tides", _SERVICE_DATE_COL) if c in base_df.columns]
        )

        # ------------------------------------------------------------------
        # 2.  Split by Direction (optional)                                #
        # ------------------------------------------------------------------
        if SPLIT_BY_DIRECTION:
            if "Direction" not in base_df.columns:
                logging.warning(
                    "   ⚠  'Direction' column missing; treating all rows as one direction."
                )
                base_df["Direction"] = "unknown"
            dir_groups = base_df.groupby("Direction", sort=False)
        else:
            # Flatten: treat everything as a single pseudo-direction “all”
            dir_groups = [("all", base_df)]

        for dir_val, dir_df in dir_groups:
            if dir_df.empty:
                continue

            # ---- 2 a.  Sanitise direction for folder names ---------------
            dir_slug = re.sub(r"[^0-9A-Za-z_-]+", "_", str(dir_val)).strip("_") or "all"

            # ---- 2 b.  Point writers/plotters at the correct folder ------
            global OUTPUT_DIR, PLOTS_DIR
            OUTPUT_DIR = (
                OUTPUT_ROOT_DIR / route / dir_slug
                if SPLIT_BY_DIRECTION
                else OUTPUT_ROOT_DIR / route
            )
            PLOTS_DIR = OUTPUT_DIR / "plots"

            logging.info(
                "   ↳ Direction '%s': %d rows ➜ %s",
                dir_val,
                len(dir_df),
                OUTPUT_DIR.relative_to(OUTPUT_ROOT_DIR),
            )

            # ---- 2 c.  Persist outliers (optional) -----------------------
            if TRIM_OUTLIERS:
                export_trimmed_outliers(dir_df)

            # ---- 2 d.  Core exports --------------------------------------
            write_row_level(dir_df)
            summary = write_summary_table(dir_df)
            bands = suggest_time_bands(summary)
            bands.to_excel(
                OUTPUT_DIR / f"time_bands_{_day_tag()}.xlsx",
                index=False,
                engine="openpyxl",
            )
            logging.info("      → Suggested %d time bands saved.", len(bands))

            # ---- 2 e.  Plots ---------------------------------------------
            plot_funcs = [
                plot_start_dev_shaded,
                plot_start_dev_plain,
                plot_finish_dev_shaded,
                plot_finish_dev_plain,
                plot_runtime_dev,
                plot_runtime_p85_vs_sched,
            ]
            for func in plot_funcs:
                _safe_plot(func, dir_df)

            logging.info("      ✓ Direction '%s' done.", dir_val)

        logging.info("✓ Finished route %s", route)

    logging.info("✓✓ All routes processed.")
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
