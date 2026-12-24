"""Convert AVL runtime exports into TIDES-compliant trips_performed records.

This module reads an AVL "Event Runtime Analysis" CSV or a folder of CSVs and produces a
`trips_performed.csv` file using the TIDES `trips_performed` column layout.
It normalizes common real-world export issues (inconsistent whitespace, AM/PM
timestamps, mixed null tokens) and applies schema-aligned data quality rules so
the output can be ingested by downstream validation and analytics pipelines.

Key behaviors:
- Parses scheduled and actual timestamps robustly (tolerates AM/PM and extra
  whitespace). Missing start/end times are permitted; rows are not dropped solely
  for partial timing data.
- Derives `service_date`, the operating day, from Scheduled Start Time when
  available, otherwise from Actual Start Time. A trip that starts before
  SERVICE_DAY_START_HOUR belongs to the previous date's service day, so
  post-midnight trips keep the operating date. Rows that cannot be dated are
  excluded.
- Retains rows with missing vehicle identifiers, leaving vehicle_id blank and
  reporting counts. Such rows do not satisfy TIDES' required vehicle_id field.
  REQUIRE_VEHICLE_ID=True raises an error instead of silently dropping rows.
  Missing actual times remain blank; scheduled times are never substituted as
  observations, and a missing vehicle does not imply a canceled trip.
- Extracts `route_id` from the human-readable Route field by taking the token to
  the left of "-" and trimming whitespace (e.g., "301 - Telegraph Rd" -> "301").
- Preserves the source TripID as `trip_id_scheduled` when it matches the GTFS
  `trip_id`. `trip_id_performed` follows `TRIP_ID_MODE`, the same rule
  `convert_to_tides_stop_visits.py` applies, so the two outputs join: the TripID
  itself, except that a TripID run by more than one vehicle on a `service_date`
  gets a stable hash of (service_date, TripID, vehicle_id) per vehicle.
- Accepts a folder as INPUT_CSV: matching CSVs are combined before conversion.
  Exact rows repeated across files are dropped by default; repeats within the
  earliest file are retained. Unusable files are skipped with warnings.
- Reads every input column as text, so identifiers keep leading zeros
  (e.g. "00123") and never pick up a float suffix (e.g. "123.0").
- Optionally filters to a single Trip Type (e.g., "Revenue"). When enabled, the
  module logs how many rows were removed by each other trip type.
- Maps source Trip Type values into the schema-constrained TIDES `trip_type`
  enumeration (e.g., "Revenue" -> "In service", "Pull-In" -> "Pullin").

The conversion is designed to be deterministic: given the same input files and
configuration, the output identifiers and records are stable across runs.

Column names are configured via COLUMN_MAP in the CONFIGURATION section.
Defaults are pre-set for CLEVER "Event Runtime Analysis" exports; update
COLUMN_MAP values to adapt to other AVL sources.

Outputs
-------
- `trips_performed.csv` (`OUTPUT_FILENAME`, written to `OUTPUT_DIR`) - one TIDES
  `trips_performed` record per retained AVL trip row, with columns in the
  schema-defined order (`TIDES_COLS`).
- Optional combined input (`COMBINED_INPUT_FILENAME`, folder input only), with
  source_file provenance. Input and retained row counts are logged.

Typical usage
-------------
Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
Pro's Python window, or a Jupyter notebook.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from zipfile import ZipFile

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# A single CSV or a folder of exports. Keep this setting name for compatibility.
INPUT_CSV: Path = Path(r"Path\To\Event Runtime Analysis.csv")
# Folder input only (ignored for a single file).
INPUT_GLOB: str = "*.csv"
INPUT_RECURSIVE: bool = False
# Remove exact rows repeated in a later file; preserve repeats within one file.
DROP_DUPLICATE_ROWS: bool = True
# Optional concatenated source export with a source_file column.
COMBINED_INPUT_FILENAME: str | None = None

# False preserves analytical records even when the vehicle is unknown.
# True rejects the conversion if any retained row lacks vehicle_id; it does
# not discard those rows or perform a complete TIDES schema validation.
REQUIRE_VEHICLE_ID: bool = False

OUTPUT_DIR: Path = Path(r"Path\To\Your\Output_Folder")
OUTPUT_FILENAME: str = "trips_performed.csv"
OUTPUT_CSV: Path = OUTPUT_DIR / OUTPUT_FILENAME

# If set (e.g., "Revenue"), keeps only Trip Type == this value.
# If None/blank, keeps everything and logs nothing about filtering.
KEEP_TRIP_TYPE: str | None = "Revenue"

# Trip ID strategy. Set the same value as TRIP_ID_MODE in
# convert_to_tides_stop_visits.py so the two outputs join:
# - "token": trip_id_performed = TripID, except that a TripID run by more than one
#   vehicle on a service_date gets a stable hash of (service_date, TripID,
#   vehicle_id) for each vehicle (default)
# - "hashed": trip_id_performed = stable hash of (service_date, TripID, vehicle_id)
#   for every trip
TRIP_ID_MODE: str = "token"  # "token" | "hashed"

# Hour (0-23) at which your agency's service day starts. TIDES service_date is
# the operating day, as in GTFS, so a trip that starts before this hour belongs
# to the previous date's service: with 3, an owl trip starting at 00:30 on the
# 16th is dated the 15th. 0 dates every trip by its calendar start date.
SERVICE_DAY_START_HOUR: int = 3

# Map generic field roles to actual column names in your input file.
# Defaults are set for CLEVER "Event Runtime Analysis" exports.
# Change values here to adapt to other AVL sources; do not rename the keys.
COLUMN_MAP: dict[str, str | None] = {
    "vehicle": "Vehicle",
    "route": "Route",
    "direction": "Direction",
    "block": "Block",
    "trip_id": "TripID",
    "trip_type": "Trip Type",
    "sched_start": "Scheduled Start Time",
    "sched_end": "Scheduled Finish Time",
    "actual_start": "Actual Start Time",
    "actual_end": "Actual Finish Time",
    "operator": "Operator",  # set to None if not present
    "trip_start_stop": None,  # e.g. "First Stop"; None = omit
    "trip_end_stop": "Last Stop",  # e.g. "Last Stop";  None = omit
}

# Direction mapping. Must be 0/1 if present; unmapped values -> NA.
DIRECTION_TEXT_TO_ID: dict[str, int] = {
    "NORTHBOUND": 0,
    "WESTBOUND": 0,
    "SOUTHBOUND": 1,
    "EASTBOUND": 1,
}

# Source trip_type values -> TIDES schema trip_type enum
# Allowed enum values include: "In service", "Deadhead", "Pullout", "Pullin", ...
# (see schema for full list)
CLEVER_TO_TIDES_TRIP_TYPE: dict[str, str] = {
    "REVENUE": "In service",
    "DEADHEAD": "Deadhead",
    "LAYOVER": "Layover",
    "PULL-OUT": "Pullout",
    "PULL OUT": "Pullout",
    "PULL OUT ": "Pullout",
    "PULLOUT": "Pullout",
    "PULL-IN": "Pullin",
    "PULL IN": "Pullin",
    "PULLIN": "Pullin",
    # If you have agency-specific labels, map them here.
}

# Output columns per schema (do NOT include "date"—schema does not define it).
TIDES_COLS: list[str] = [
    "service_date",
    "trip_id_performed",
    "vehicle_id",
    "trip_id_scheduled",
    "route_id",
    "route_type",
    "shape_id",
    "pattern_id",
    "direction_id",
    "operator_id",
    "block_id",
    "trip_start_stop_id",
    "trip_end_stop_id",
    "schedule_trip_start",
    "schedule_trip_end",
    "actual_trip_start",
    "actual_trip_end",
    "trip_type",
    "schedule_relationship",
    "ntd_mode",
    "route_type_agency",
]

# Required input columns (vehicle, operator and stop fields may be absent).
REQ_COLS: list[str] = [
    v
    for k in (
        "route",
        "direction",
        "block",
        "trip_id",
        "trip_type",
        "sched_start",
        "sched_end",
        "actual_start",
        "actual_end",
    )
    if (v := COLUMN_MAP[k]) is not None
]

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

# =============================================================================
# HELPERS
# =============================================================================


# Column read_input_folder adds to name the file each row came from.
SOURCE_FILE_COL: str = "source_file"


def read_input_folder(
    folder: Path,
    *,
    pattern: str = "*.csv",
    recursive: bool = False,
    drop_duplicates: bool = True,
    exclude: tuple[Path, ...] = (),
) -> pd.DataFrame:
    """Read every CSV in *folder* matching *pattern* into one DataFrame.

    Files are read as text in sorted path order, so the combined rows come out
    in the same order on every run. A file that cannot be read or lacks any of
    ``REQ_COLS`` is skipped with a warning. A file whose columns differ from
    the first file's is kept with a warning; columns it lacks are blank for its
    rows.

    Args:
        folder: Folder to search.
        pattern: Glob pattern for file names, e.g. ``"*.csv"``.
        recursive: Also search subfolders.
        drop_duplicates: Drop rows that exactly repeat a row from an earlier
            file, keeping the earliest file's copy. Repeats within a single
            file are kept, as they are for single-file input.
        exclude: Paths to leave out even when they match, such as this
            script's own output files.

    Returns:
        The combined rows plus a ``SOURCE_FILE_COL`` column holding each row's
        path relative to *folder*. Empty when no file was usable.
    """
    excluded = {p.resolve() for p in exclude}
    matches = folder.rglob(pattern) if recursive else folder.glob(pattern)
    paths = sorted(p for p in matches if p.is_file() and p.resolve() not in excluded)
    if not paths:
        logging.warning("No files matching %r in %s.", pattern, folder)
        return pd.DataFrame()

    frames: list[pd.DataFrame] = []
    first_cols: set[str] | None = None
    for p in paths:
        name = p.relative_to(folder).as_posix()
        try:
            frame = pd.read_csv(p, dtype=str, low_memory=False).dropna(how="all")
        except (OSError, UnicodeDecodeError, pd.errors.ParserError, pd.errors.EmptyDataError) as e:
            logging.warning("Skipped %s: could not read it (%s).", name, e)
            continue
        missing = [c for c in REQ_COLS if c not in frame.columns]
        if missing:
            logging.warning("Skipped %s: missing required columns %s.", name, missing)
            continue
        cols = set(frame.columns)
        if first_cols is None:
            first_cols = cols
        elif cols != first_cols:
            logging.warning(
                "%s columns differ from the first file's (missing %s, extra %s); "
                "columns a file lacks are blank for its rows.",
                name,
                sorted(first_cols - cols),
                sorted(cols - first_cols),
            )
        logging.info("Read %d rows from %s", len(frame), name)
        frames.append(frame.assign(**{SOURCE_FILE_COL: name}))

    if not frames:
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True)

    if drop_duplicates and len(frames) > 1:
        row_cols = [c for c in combined.columns if c != SOURCE_FILE_COL]
        first_source = combined.groupby(row_cols, dropna=False, sort=False)[
            SOURCE_FILE_COL
        ].transform("first")
        repeat = combined[SOURCE_FILE_COL] != first_source
        if repeat.any():
            logging.warning(
                "Dropped %d rows that repeat a row from an earlier file "
                "(overlapping exports); kept the earliest file's copy.",
                int(repeat.sum()),
            )
            combined = combined.loc[~repeat].reset_index(drop=True)

    logging.info(
        "Combined %d of %d matching files: %d rows.", len(frames), len(paths), len(combined)
    )
    return combined


def normalize_dt_series(series: pd.Series) -> pd.Series:
    """Normalize datetime-like strings prior to pandas parsing."""
    return (
        series.astype("string")
        .str.strip()
        .str.replace(r"\s+", " ", regex=True)
        .replace({"": pd.NA, "nan": pd.NA, "NaN": pd.NA, "N/A": pd.NA})
    )


def parse_route_id_from_route_text(route_series: pd.Series) -> pd.Series:
    """Parse route_id from Route text left of '-' (trimmed).

    # CLEVER default format: "301 - Telegraph Rd" -> "301"
    """
    route_text = route_series.astype("string").fillna("").str.strip()
    left = route_text.str.split(r"\s+[-–—]\s*|[-–—]\s+", n=1, expand=True)[0].str.strip()

    # Prefer a 1–4 digit token when present; otherwise keep the left token.
    digits = left.str.extract(r"^\s*([0-9]{1,4})\s*$")[0]
    return digits.fillna(left).replace({"": pd.NA})


def normalize_vehicle_id(vehicle_series: pd.Series) -> pd.Series:
    """Normalize vehicle_id values (trim whitespace, strip float suffix).

    # CLEVER sometimes exports vehicle IDs as floats (e.g. "7785.0")
    """
    raw = vehicle_series.astype("string").str.strip()
    return (
        raw.str.replace(r"\.0$", "", regex=True)
        .str.replace(r"\s+", " ", regex=True)
        .replace({"": pd.NA, "nan": pd.NA, "NaN": pd.NA, "<NA>": pd.NA})
    )


def stable_id(*parts: str) -> str:
    """Short deterministic ID from multiple fields (sha1 truncated)."""
    raw = "||".join(parts).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def direction_id_from_text(series: pd.Series) -> pd.Series:
    """Map Direction text to direction_id (nullable Int64)."""
    s = series.astype("string").str.strip().str.upper()
    mapped = s.map(DIRECTION_TEXT_TO_ID)
    return mapped.astype("Int64")


def dt_to_iso(series: pd.Series) -> pd.Series:
    """Datetime -> ISO string (YYYY-MM-DDTHH:MM:SS); NaT -> NaN."""
    return series.dt.strftime("%Y-%m-%dT%H:%M:%S")


def service_date_from_start(start_dt: pd.Series, day_start_hour: int) -> pd.Series:
    """Date each trip by the service day it starts in, as ``YYYY-MM-DD`` text.

    A trip that starts before ``day_start_hour`` belongs to the previous
    date's service day, so an owl trip starting after midnight keeps the date
    its service day began.

    Raises:
        ValueError: If ``day_start_hour`` is not a whole hour from 0 to 23.
    """
    if day_start_hour not in range(24):
        raise ValueError(f"SERVICE_DAY_START_HOUR must be 0-23; got {day_start_hour!r}.")
    service_day = (start_dt - pd.Timedelta(hours=day_start_hour)).dt.date
    n_moved = int((service_day != start_dt.dt.date).sum())
    if n_moved:
        logging.info(
            "%d trip(s) start before %02d:00 and are dated to the previous service day.",
            n_moved,
            day_start_hour,
        )
    return service_day.astype("string")


def summarize_trip_type_drops(
    df: pd.DataFrame,
    trip_type_col: str,
    *,
    keep_trip_type: str | None,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Optionally filter to a single trip type and return drop counts by type."""
    if not keep_trip_type:
        return df, {}

    keep_norm = str(keep_trip_type).strip()
    if not keep_norm:
        return df, {}

    s = df[trip_type_col].astype("string").str.strip()
    mask_keep = s.eq(keep_norm)

    dropped = s.loc[~mask_keep].fillna("<NA>")
    dropped_counts = dropped.value_counts(dropna=False).to_dict()
    return df.loc[mask_keep].copy(), {str(k): int(v) for k, v in dropped_counts.items()}


def map_clever_trip_type_to_tides(series: pd.Series) -> pd.Series:
    """Map source Trip Type labels to schema-conformant TIDES trip_type values."""
    s = series.astype("string").str.strip()
    upper = s.str.upper()

    mapped = upper.map(CLEVER_TO_TIDES_TRIP_TYPE)

    # If not mapped:
    # - If original is missing -> NA
    # - Else default to "Other not in service" (schema enum)
    out = mapped.where(mapped.notna(), other="Other not in service")
    out = out.where(s.notna(), other=pd.NA)
    return out


def choose_trip_id_performed(
    service_date: pd.Series,
    trip_id_scheduled: pd.Series,
    vehicle_id: pd.Series,
    *,
    mode: str = "token",
) -> tuple[pd.Series, int]:
    """Assign trip_id_performed using the rule shared with the stop visit converter.

    A (service_date, trip ID) pair run by more than one vehicle is a split or
    doubled trip; each vehicle's instance gets ``perf_`` + a stable hash of
    (service_date, trip ID, vehicle_id). Those three fields exist in both AVL
    exports, so ``convert_to_tides_stop_visits.py`` derives identical IDs. In
    ``"token"`` mode every other trip keeps its trip ID; ``"hashed"`` mode hashes
    every trip.

    Returns:
        (trip_id_performed_series, n_rows_in_multi_vehicle_trips)
    """
    sd = service_date.astype("string")
    tid = trip_id_scheduled.astype("string")
    veh = vehicle_id.astype("string")

    n_vehicles = veh.groupby([sd, tid], dropna=False).transform("nunique")
    multi = (n_vehicles > 1) & tid.notna()

    hashed = pd.Series(
        [
            f"perf_{stable_id(str(s), str(t), str(v))}"
            for s, t, v in zip(sd.fillna(""), tid.fillna(""), veh.fillna(""))
        ],
        index=service_date.index,
        dtype="string",
    )

    perf = hashed if mode == "hashed" else tid.where(~multi, other=hashed)
    return perf, int(multi.sum())


# =============================================================================
# CORE CONVERSION
# =============================================================================


def convert_to_tides(df: pd.DataFrame) -> pd.DataFrame:
    """Convert runtime rows to the TIDES column layout, preserving unknown vehicles."""
    df = df.dropna(how="all").copy()

    missing = [c for c in REQ_COLS if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required input columns: {missing}")

    # Optional trip type filter (keep only Revenue, etc.)
    trip_type_col = COLUMN_MAP["trip_type"]
    assert trip_type_col is not None
    df, dropped_counts = summarize_trip_type_drops(
        df,
        trip_type_col,
        keep_trip_type=KEEP_TRIP_TYPE,
    )
    if dropped_counts:
        total_dropped = sum(dropped_counts.values())
        logging.warning(
            "Trip Type filter enabled (keep=%r): dropped %d rows of other types: %s",
            KEEP_TRIP_TYPE,
            total_dropped,
            dropped_counts,
        )

    if df.empty:
        logging.warning("No rows remain after Trip Type filtering.")
        return pd.DataFrame(columns=TIDES_COLS)

    # Parse datetimes robustly
    sched_start_dt = pd.to_datetime(
        normalize_dt_series(df[COLUMN_MAP["sched_start"]]),
        errors="coerce",
    )
    sched_end_dt = pd.to_datetime(
        normalize_dt_series(df[COLUMN_MAP["sched_end"]]),
        errors="coerce",
    )
    actual_start_dt = pd.to_datetime(
        normalize_dt_series(df[COLUMN_MAP["actual_start"]]),
        errors="coerce",
    )
    actual_end_dt = pd.to_datetime(
        normalize_dt_series(df[COLUMN_MAP["actual_end"]]),
        errors="coerce",
    )

    # Date the trip: prefer scheduled start; fallback to actual start
    best_start_dt = sched_start_dt.where(sched_start_dt.notna(), actual_start_dt)

    # Drop rows that cannot be dated at all
    mask_undated = best_start_dt.isna()
    if mask_undated.any():
        n_drop = int(mask_undated.sum())
        logging.warning(
            "Dropping %d rows: neither Scheduled Start Time nor Actual Start Time is parseable.",
            n_drop,
        )
        df = df.loc[~mask_undated].copy()
        sched_start_dt = sched_start_dt.loc[~mask_undated]
        sched_end_dt = sched_end_dt.loc[~mask_undated]
        actual_start_dt = actual_start_dt.loc[~mask_undated]
        actual_end_dt = actual_end_dt.loc[~mask_undated]
        best_start_dt = best_start_dt.loc[~mask_undated]

    if df.empty:
        logging.warning("No rows remain after dropping rows without a service date.")
        return pd.DataFrame(columns=TIDES_COLS)

    # Preserve usable observations even when no vehicle assignment is recorded.
    vehicle_col = COLUMN_MAP["vehicle"]
    if vehicle_col and vehicle_col in df.columns:
        vehicle_id = normalize_vehicle_id(df[vehicle_col])
    else:
        vehicle_id = pd.Series(pd.NA, index=df.index, dtype="string")
        logging.warning("Vehicle input column is absent; vehicle_id will be blank.")
    mask_no_vehicle = vehicle_id.isna()
    if mask_no_vehicle.any():
        n_missing = int(mask_no_vehicle.sum())
        if REQUIRE_VEHICLE_ID:
            raise ValueError(
                f"{n_missing} rows lack vehicle_id and REQUIRE_VEHICLE_ID=True. "
                "Conversion stopped without dropping these rows. Set "
                "REQUIRE_VEHICLE_ID=False to retain them with blank vehicle IDs."
            )
        complete_actual = actual_start_dt.notna() & actual_end_dt.notna()
        no_actual = actual_start_dt.isna() & actual_end_dt.isna()
        logging.warning(
            "Retained %d rows with missing vehicle_id (blank in output): "
            "%d have both actual timestamps, %d have one, %d have neither. "
            "These rows do not meet the TIDES required vehicle_id constraint.",
            n_missing,
            int((mask_no_vehicle & complete_actual).sum()),
            int((mask_no_vehicle & ~complete_actual & ~no_actual).sum()),
            int((mask_no_vehicle & no_actual).sum()),
        )

    out = pd.DataFrame(index=df.index)

    # Core trip fields
    out["service_date"] = service_date_from_start(best_start_dt, SERVICE_DAY_START_HOUR)
    out["vehicle_id"] = vehicle_id

    # GTFS trip_id from source trip_id field
    out["trip_id_scheduled"] = (
        df[COLUMN_MAP["trip_id"]].astype("string").str.strip().replace({"": pd.NA})
    )

    # Per schema: trip_id_performed must be unique within service_date
    trip_id_mode = str(TRIP_ID_MODE).strip().lower()
    if trip_id_mode not in {"token", "hashed"}:
        logging.warning("TRIP_ID_MODE=%r is invalid; defaulting to 'token'.", TRIP_ID_MODE)
        trip_id_mode = "token"
    out["trip_id_performed"], n_multi_rows = choose_trip_id_performed(
        out["service_date"],
        out["trip_id_scheduled"],
        out["vehicle_id"],
        mode=trip_id_mode,
    )
    if n_multi_rows and trip_id_mode == "token":
        logging.warning(
            "%d rows belong to TripIDs run by more than one vehicle on a service_date; "
            "used hashed trip_id_performed (service_date, TripID, vehicle_id) for those rows.",
            n_multi_rows,
        )
    n_repeat = int(out.duplicated(["service_date", "trip_id_performed"], keep=False).sum())
    if n_repeat:
        logging.warning(
            "%d rows share (service_date, trip_id_performed). Rows are retained; "
            "check duplicate exports or ambiguous trip instances before joining. "
            "An unknown vehicle must not be assumed to match a known vehicle.",
            n_repeat,
        )

    # Optional schema fields we can populate
    out["route_id"] = parse_route_id_from_route_text(df[COLUMN_MAP["route"]])
    out["direction_id"] = direction_id_from_text(df[COLUMN_MAP["direction"]])
    out["block_id"] = df[COLUMN_MAP["block"]].astype("string").str.strip().replace({"": pd.NA})

    if COLUMN_MAP["operator"] and COLUMN_MAP["operator"] in df.columns:
        out["operator_id"] = (
            df[COLUMN_MAP["operator"]].astype("string").str.strip().replace({"": pd.NA})
        )
    else:
        out["operator_id"] = pd.NA

    # Stops (text IDs are fine)
    if COLUMN_MAP["trip_start_stop"] and COLUMN_MAP["trip_start_stop"] in df.columns:
        out["trip_start_stop_id"] = (
            df[COLUMN_MAP["trip_start_stop"]].astype("string").str.strip().replace({"": pd.NA})
        )
    else:
        out["trip_start_stop_id"] = pd.NA

    if COLUMN_MAP["trip_end_stop"] and COLUMN_MAP["trip_end_stop"] in df.columns:
        out["trip_end_stop_id"] = (
            df[COLUMN_MAP["trip_end_stop"]].astype("string").str.strip().replace({"": pd.NA})
        )
    else:
        out["trip_end_stop_id"] = pd.NA

    # Times (allowed to be missing)
    out["schedule_trip_start"] = dt_to_iso(sched_start_dt)
    out["schedule_trip_end"] = dt_to_iso(sched_end_dt)
    out["actual_trip_start"] = dt_to_iso(actual_start_dt)
    out["actual_trip_end"] = dt_to_iso(actual_end_dt)

    # trip_type must match schema enum; map from source Trip Type
    out["trip_type"] = map_clever_trip_type_to_tides(df[COLUMN_MAP["trip_type"]])

    # Schedule relationship enum
    out["schedule_relationship"] = "Scheduled"

    # Fields not available from this export (leave blank)
    out["route_type"] = pd.NA
    out["shape_id"] = pd.NA
    out["pattern_id"] = pd.NA
    out["ntd_mode"] = pd.NA
    out["route_type_agency"] = pd.NA

    # Final order (schema-defined columns; extras left out)
    out = out.reindex(columns=TIDES_COLS)

    # Log missing actual times (expected; do not drop)
    n_missing_actual_start = int(out["actual_trip_start"].isna().sum())
    n_missing_actual_end = int(out["actual_trip_end"].isna().sum())
    if n_missing_actual_start or n_missing_actual_end:
        logging.warning(
            "Kept rows with missing actual times: %d missing actual start, %d missing actual end.",
            n_missing_actual_start,
            n_missing_actual_end,
        )

    # Core analytical keys remain mandatory. Missing vehicles are handled above.
    for req in ("service_date", "trip_id_performed"):
        if out[req].isna().any():
            bad = out.loc[out[req].isna()].head(10)
            raise ValueError(f"Nulls found in required column '{req}'. Sample:\n{bad}")

    return out


def convert_to_tides_with_gtfs(
    df: pd.DataFrame,
    gtfs_path: Path,
    *,
    audit_dir: Path | None = None,
    crosswalk_path: Path | None = None,
    report_dates: tuple[str, str] | None = None,
) -> pd.DataFrame:
    """Keep the performed key from CLEVER and resolve only the GTFS schedule fields.

    The standalone raw converter retains the source TripID. The paired converter
    calls this function when GTFS is available so both tables use the same AVL key.
    """
    out = convert_to_tides(df).drop_duplicates().reset_index(drop=True)
    if report_dates and all(report_dates):
        if report_dates[0] > report_dates[1]:
            raise ValueError("Reporting start must precede the end date.")
        out = out.loc[out.service_date.between(*report_dates)].copy()
    if out.empty:
        return out
    return reconcile(out, gtfs_path, audit_dir, crosswalk_path, report_dates)


def active_days(cal: pd.DataFrame, exceptions: pd.DataFrame, day: str) -> set[str]:
    """Apply both weekday rules and service-date overrides."""
    stamp = pd.Timestamp(day)
    key = stamp.strftime("%Y%m%d")
    weekday = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[
        stamp.weekday()
    ]
    ids = set()
    if not cal.empty:
        enabled = cal.start_date.le(key) & cal.end_date.ge(key) & cal[weekday].eq("1")
        ids = set(cal.loc[enabled, "service_id"])
    overrides = exceptions.loc[exceptions.date.eq(key)]
    ids.update(overrides.loc[overrides.exception_type.eq("1"), "service_id"])
    return ids - set(overrides.loc[overrides.exception_type.eq("2"), "service_id"])


def service_seconds(delta: pd.Series) -> pd.Series:
    """Use whole clock seconds for exact joins, including GTFS hours past 24.

    Floating-point conversion of nanoseconds can turn 08:15:00 into
    29700.000000000004 seconds. Keep missing times missing and reject
    fractional input instead of silently changing a scheduled time.
    """
    if (delta.dt.microseconds.fillna(0).ne(0) | delta.dt.nanoseconds.fillna(0).ne(0)).any():
        raise ValueError("Scheduled times must have whole-second precision.")
    return delta.dt.days * 86400 + delta.dt.seconds


def read_feed(
    path: Path, crosswalk_path: Path | None = None
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Read the schedule, retaining GTFS hours after midnight and exact identifiers."""

    def get_tables(files: list[str], source: Path | ZipFile) -> dict[str, pd.DataFrame]:
        names = ("calendar", "calendar_dates", "trips", "stop_times", "feed_info", "frequencies")
        tables = {}
        for name in names:
            choices = [
                p for p in files if p.split("/")[-1] == name + ".txt" and "__MACOSX" not in p
            ]
            if len(choices) > 1:
                raise ValueError(f"More than one {name}.txt in {path}.")
            if not choices:
                continue
            file = choices[0]
            handle = (
                source.open(file) if isinstance(source, ZipFile) else (source / file).open("rb")
            )
            with handle:
                tables[name] = pd.read_csv(
                    handle, dtype=str, keep_default_na=False, encoding="utf-8-sig"
                )
        return tables

    path = Path(path)
    if path.is_dir():
        tables = get_tables([p.relative_to(path).as_posix() for p in path.rglob("*.txt")], path)
    else:
        with ZipFile(path) as archive:
            tables = get_tables(archive.namelist(), archive)
    if not {"trips", "stop_times"}.issubset(tables) or not {
        "calendar",
        "calendar_dates",
    }.intersection(tables):
        raise ValueError("GTFS needs trips, stop_times and at least one service calendar.")
    if "frequencies" in tables and not tables["frequencies"].empty:
        raise ValueError("Expand frequencies.txt to fixed trips before matching schedules.")
    schedule = tables["trips"]
    times = tables["stop_times"]
    for field in ("block_id", "direction_id", "shape_id"):
        if field not in schedule:
            schedule[field] = ""
    cal = tables.get("calendar", pd.DataFrame())
    exceptions = tables.get(
        "calendar_dates", pd.DataFrame(columns=["date", "service_id", "exception_type"])
    )
    info = tables.get("feed_info", pd.DataFrame())
    version = info.feed_version.iloc[0] if "feed_version" in info and not info.empty else ""
    times["sequence"] = pd.to_numeric(times.stop_sequence)
    if times.duplicated(["trip_id", "sequence"]).any():
        raise ValueError("Duplicate stop_sequence within a GTFS trip.")
    if not schedule.trip_id.isin(times.trip_id).all():
        raise ValueError("Some GTFS trips have no stop_times records.")
    bounds = (
        times.sort_values(["trip_id", "sequence"])
        .groupby("trip_id", sort=False)
        .agg(start=("departure_time", "first"), finish=("arrival_time", "last"))
    )
    for col in ("start", "finish"):
        bounds[col] = service_seconds(pd.to_timedelta(bounds[col])).astype("int64")
    schedule = schedule.merge(
        bounds, how="left", left_on="trip_id", right_index=True, validate="one_to_one"
    )
    schedule["source_id"] = ""
    if crosswalk_path is not None and not version:
        logging.warning("Ignored trip crosswalk because feed_info.txt lacks feed_version.")
    if version and crosswalk_path is not None:
        rows = pd.read_csv(crosswalk_path, dtype=str, keep_default_na=False)
        rows = rows[rows.feed_version.eq(version)]
        if rows.empty:
            logging.warning("No crosswalk entries for feed version %s.", version)
        if rows.duplicated(["route", "tsde_trip_id"]).any():
            raise ValueError("Ambiguous source trip IDs in GTFS crosswalk.")
        lookup = rows.set_index(
            ["route", "gtfs_service_id", "gtfs_trip_id", "gtfs_block_id"]
        ).tsde_trip_id
        index = pd.MultiIndex.from_frame(
            schedule[["route_id", "service_id", "trip_id", "block_id"]]
        )
        schedule["source_id"] = lookup.reindex(index).fillna("").to_numpy()
    return schedule, cal, exceptions


def signup_windows(gtfs: Path, days: set[str]) -> list[tuple[Path, str, list[str]]]:
    """Resolve each requested service date against one explicit, inclusive GTFS window.

    Pass a feed as usual, or pass a CSV to the paired converter's --gtfs option.
    The CSV columns are signup,start_date,end_date,gtfs. For example:

        fall,2025-09-01,2025-12-31,feeds/fall.zip
        winter,2026-01-01,2026-03-31,feeds/winter

    Feed paths are relative to the CSV. The signup label appears in the audits.
    Explicit windows override overlapping feed publication horizons. The selected
    feed's calendar and exceptions still decide which trips actually run.
    """
    gtfs = Path(gtfs)
    if gtfs.is_dir() or gtfs.suffix.lower() != ".csv":
        return [(gtfs, "", sorted(days))]
    rows = pd.read_csv(gtfs, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    required = ["signup", "start_date", "end_date", "gtfs"]
    if rows.empty or not set(required).issubset(rows.columns):
        raise ValueError("GTFS manifest needs rows with signup,start_date,end_date,gtfs.")
    rows = rows[required].apply(lambda col: col.str.strip())
    if rows.eq("").any().any() or rows.signup.duplicated().any():
        raise ValueError("Supply all GTFS manifest fields and unique signup names.")
    windows = []
    pending = set(days)
    previous = ""
    for row in rows.sort_values("start_date").itertuples(index=False):
        for value in (row.start_date, row.end_date):
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError("Use YYYY-MM-DD for GTFS signup dates.")
        if row.start_date > row.end_date or row.start_date <= previous:
            raise ValueError(f"Reversed or overlapping GTFS signup dates at {row.signup}.")
        previous = row.end_date
        selected = sorted(day for day in days if row.start_date <= day <= row.end_date)
        if selected:
            windows.append((gtfs.parent / row.gtfs, row.signup, selected))
            pending.difference_update(selected)
    if pending:
        raise ValueError(f"No GTFS signup covers service date {min(pending)}.")
    return windows


def active_schedules(
    gtfs: Path, days: set[str], routes: set[str], crosswalk_path: Path | None
) -> Iterator[tuple[str, str, pd.DataFrame]]:
    """Read each selected feed once and yield its active trips in service-date order."""
    for path, signup, selected in signup_windows(gtfs, days):
        schedule, cal, exceptions = read_feed(path, crosswalk_path)
        schedule = schedule.loc[schedule.route_id.isin(routes)]
        for day in selected:
            ids = active_days(cal, exceptions, day)
            yield day, signup, schedule[schedule.service_id.isin(ids)]


def reconcile(
    tr: pd.DataFrame,
    gtfs: Path,
    dest: Path | None,
    crosswalk_path: Path | None = None,
    report_dates: tuple[str, str] | None = None,
) -> pd.DataFrame:
    """Match only an active service with consistent identifiers and exact scheduled times."""
    out = tr.reset_index(drop=True).copy()
    audit = (
        out[
            [
                "service_date",
                "route_id",
                "trip_id_performed",
                "trip_id_scheduled",
                "block_id",
                "schedule_trip_start",
                "schedule_trip_end",
            ]
        ]
        .astype("string")
        .fillna("")
        .copy()
    )
    audit = audit.rename(columns={"trip_id_scheduled": "clever_trip_id"})
    for label in ("start", "end"):
        stamp = pd.to_datetime(audit["schedule_trip_" + label].replace("", pd.NA), errors="coerce")
        audit[label] = service_seconds(stamp - pd.to_datetime(audit.service_date))
    decisions = {}
    totals = []
    days = set(audit.service_date)
    if report_dates and all(report_dates):
        days.update(pd.date_range(*report_dates).strftime("%Y-%m-%d"))
    signups = {}
    routes = set(tr.route_id.dropna())
    for day, signup, active in active_schedules(gtfs, days, routes, crosswalk_path):
        signups[day] = signup
        daily = audit.loc[audit.service_date == day]
        for route in sorted(set(active.route_id) | set(daily.route_id)):
            plan = active.loc[active.route_id.eq(route)]
            observed = daily.loc[daily.route_id.eq(route)]
            direct = dict(zip(plan.trip_id, plan.trip_id))
            tsde = {k: v for k, v in zip(plan.source_id, plan.trip_id) if k}
            by_key = {}
            details = {}
            for record in plan.itertuples():
                by_key.setdefault((record.start, record.finish), []).append(record.trip_id)
                details[record.trip_id] = record
            mapped = set()
            for item in observed.itertuples():
                key = item.clever_trip_id
                identity = direct.get(key) or tsde.get(key)
                method = "gtfs_id" if key in direct else "tsde_crosswalk"
                chosen = ""
                proposed = ""
                if key in direct and key in tsde and direct[key] != tsde[key]:
                    method = "ambiguous_id"
                elif identity:
                    proposed = identity
                    candidate = details[identity]
                    if (
                        (pd.notna(item.start) and item.start != candidate.start)
                        or (pd.notna(item.end) and item.end != candidate.finish)
                        or (
                            item.block_id
                            and candidate.block_id
                            and item.block_id != candidate.block_id
                        )
                    ):
                        method = "id_schedule_conflict"
                    elif (
                        method == "tsde_crosswalk"
                        and pd.isna(item.start)
                        and pd.isna(item.end)
                        and not (item.block_id and candidate.block_id)
                    ):
                        method = "unverified_tsde"
                    else:
                        chosen = identity
                elif pd.isna(item.start) or pd.isna(item.end):
                    method = "incomplete_schedule"
                else:
                    candidates = by_key.get((item.start, item.end), [])
                    if len(candidates) != 1:
                        method = "ambiguous" if candidates else "no_exact_schedule"
                    else:
                        proposed = candidates[0]
                        candidate = details[proposed]
                        if (
                            item.block_id
                            and candidate.block_id
                            and item.block_id != candidate.block_id
                        ):
                            method = "block_conflict"
                        else:
                            chosen = candidate.trip_id
                            method = (
                                "exact_times_block"
                                if item.block_id and candidate.block_id
                                else "exact_times"
                            )
                if chosen:
                    mapped.add(chosen)
                # Resolve attributes here. A trip ID can be reused by another signup.
                match = details.get(proposed) if proposed else None
                decisions[item.Index] = (
                    chosen,
                    method,
                    proposed,
                    match.block_id if match else "",
                    match.start if match else None,
                    match.finish if match else None,
                    match.direction_id if chosen and match else "",
                    match.shape_id if chosen and match else "",
                )
            totals.append(
                [day, route, len(plan), len(observed), len(mapped), len(plan) - len(mapped)]
            )
    result = pd.DataFrame.from_dict(
        decisions,
        orient="index",
        columns=[
            "gtfs_trip_id",
            "method",
            "candidate_gtfs_trip_id",
            "candidate_block_id",
            "start",
            "end",
            "direction_id",
            "shape_id",
        ],
    )
    audit = audit.join(
        result[["gtfs_trip_id", "method", "candidate_gtfs_trip_id", "candidate_block_id"]]
    )
    # Retain deltas for rejected candidates without overwriting performed keys.
    for label in ("start", "end"):
        scheduled = pd.to_numeric(result[label], errors="coerce")
        audit[f"{label}_delta_seconds"] = (audit[label] - scheduled).astype("Int64")
    audit = audit.drop(columns=["start", "end"])
    audit["shared_schedule_slot"] = audit.gtfs_trip_id.ne("") & audit.duplicated(
        ["service_date", "gtfs_trip_id"], keep=False
    )
    daily_table = pd.DataFrame(
        totals,
        columns=[
            "service_date",
            "route_id",
            "scheduled",
            "runtime_records",
            "distinct_matched_slots",
            "slots_without_match",
        ],
    )
    if any(signups.values()):
        for table in (audit, daily_table):
            table["signup"] = table.service_date.map(signups)
    out["trip_id_scheduled"] = audit.gtfs_trip_id
    for col in ("direction_id", "shape_id"):
        out[col] = result[col]
    checks = (
        audit.assign(matched=audit.gtfs_trip_id.ne(""))
        .groupby("route_id")
        .agg(
            records=("matched", "size"),
            matched=("matched", "sum"),
            shared_slot_rows=("shared_schedule_slot", "sum"),
        )
    )
    checks["unmatched"] = checks.records - checks.matched
    if dest is not None:
        dest.mkdir(exist_ok=True, parents=True)
        audit.to_csv(dest / "trip_match_audit.csv", index=False)
        daily_table.to_csv(dest / "schedule_by_date.csv", index=False)
        checks.to_csv(dest / "trip_match_summary.csv")
    if checks.unmatched.sum():
        logging.warning(
            "%d unmatched trips. Review trip_match_audit.csv before using schedule coverage.",
            checks.unmatched.sum(),
        )
    if audit.shared_schedule_slot.any():
        logging.warning(
            "%d rows share scheduled slots. Check for vehicle changes or duplicates.",
            audit.shared_schedule_slot.sum(),
        )
    logging.info("Trip matching methods: %s", audit.method.value_counts().to_dict())
    return out


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Run the AVL -> TIDES trips_performed conversion pipeline.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if INPUT_CSV == Path(r"Path\To\Event Runtime Analysis.csv") or OUTPUT_DIR == Path(
        r"Path\To\Your\Output_Folder"
    ):
        logging.warning(
            "INPUT_CSV and/or OUTPUT_DIR are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2

    if not INPUT_CSV.exists():
        logging.warning(
            "INPUT_CSV path does not exist: %s — update INPUT_CSV in the CONFIGURATION "
            "section to your actual Event Runtime Analysis export or folder before running.",
            INPUT_CSV,
        )
        logging.info("Completed (no data processed — update INPUT_CSV to proceed).")
        return 1

    if INPUT_CSV.is_dir():
        combined_csv = OUTPUT_DIR / COMBINED_INPUT_FILENAME if COMBINED_INPUT_FILENAME else None
        combined = read_input_folder(
            INPUT_CSV,
            pattern=INPUT_GLOB,
            recursive=INPUT_RECURSIVE,
            drop_duplicates=DROP_DUPLICATE_ROWS,
            exclude=tuple(p for p in (OUTPUT_CSV, combined_csv) if p is not None),
        )
        if combined.empty:
            logging.warning("No usable runtime rows in %s; nothing written.", INPUT_CSV)
            return 1
        for source, count in combined.groupby(SOURCE_FILE_COL, sort=False).size().items():
            logging.info("Rows kept from %s: %d", source, count)
        if combined_csv is not None:
            combined_csv.parent.mkdir(parents=True, exist_ok=True)
            combined.to_csv(combined_csv, index=False)
            logging.info("Wrote combined input (%d rows) -> %s", len(combined), combined_csv)
        df = combined.drop(columns=SOURCE_FILE_COL)
    else:
        # Read as text to preserve leading zeros in identifiers.
        df = pd.read_csv(INPUT_CSV, dtype=str, low_memory=False)
    logging.info("Read %d rows, %d columns", len(df), df.shape[1])

    out = convert_to_tides(df)

    OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(OUTPUT_CSV, index=False)
    logging.info("Wrote %d rows -> %s", len(out), OUTPUT_CSV)
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
