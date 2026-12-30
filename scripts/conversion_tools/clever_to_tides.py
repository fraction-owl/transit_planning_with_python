"""Convert nested CLEVER reports to TIDES with optional GTFS verification.

Run from run_planning_tools.py or with --folder and a fresh --output directory.
This file includes both converters. Select either table or both. Omitting GTFS
leaves scheduled trip IDs blank and limits daily checks to missing data. With GTFS,
runtime trips and timepoint observations have separate coverage warnings. Visits
alone can be compared by volume but cannot establish individual trip matches.
Start with data_collection_checklist.csv to find missing reports and route IDs
by date. Check the routes with input but no GTFS matches before exporting again.
Point GTFS_PATH or --gtfs to a folder of ZIPs with non-overlapping service dates.
If overlapping schedules disagree, specify dated signup windows in a CSV. Parquet requires
pyarrow. For data files only, select --no-diagnostics --no-run-log.
The source export dates and folder labels do not determine service dates or routes.
Set NON_REVENUE_ROUTES to a list of IDs or a UTF-8 text file, one ID per line.
Use a trailing * for a series. Exclusions apply to CLEVER and GTFS together.

Use --split-folders to scan only runtime/ and stop_events/ below --folder.
Keep overlapping exports together. Review runtime_intervals.csv for trips with
separate actual periods. To set unresolved conflicts aside and continue with
the remaining data, use --conflict-policy quarantine with diagnostics enabled.
Use --same-day-clocks only when visit clocks always fall on the calendar date
in Date. For overnight service supply complete timestamps. Runtime records
always require dated timestamps. Inspect source_files.csv for per-field counts
after row filtering and before deduplication. Blank fields are not parse errors.

When both reports are available, the default planning output uses departure
at the scheduled first timepoint and arrival at the scheduled last timepoint.
Original runtime stamps remain in raw_actual_trip_start and raw_actual_trip_end.
Unverified endpoints stay blank. Use --no-planning-times for the legacy schema.

Driver IDs are discarded by default as each file is read. operator_id stays in
trips_performed as a blank column. Use --no-drop-operator to keep them. Vehicle,
block and trip times remain, so records can still be linked to a driver by anyone
holding the roster.

The default writes one Parquet file per table and service month. Monthly runs
stage normalized input rows on disk and convert one service month at a time.
Use --output-grouping single or route to combine months in memory. For CSV
alone pass --csv --no-parquet. Use --start and --end for the full audit period,
including dates missing at either end. Supply --gtfs to check scheduled trips.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import date, datetime
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional, Sequence
from urllib.parse import quote
from zipfile import ZipFile, is_zipfile

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
INPUT_DIR: Path | None = None  # Nested Event Runtime Analysis and Stop Visit Events
# Set to a folder of GTFS ZIPs with non-overlapping service dates, e.g. Path("feeds").
GTFS_PATH: Path | list[Path] | None = None  # None skips GTFS checks with a warning.
OUTPUT_DIR: Path | None = None  # Empty destination outside the export tree
CROSSWALK_PATH: Path | None = None
SPLIT_FOLDERS = False
SAME_DAY_CLOCKS = False
PLANNING_TIMES = True  # Paired exports use terminal times in both CSV and Parquet.
DROP_OPERATOR = True  # False writes driver IDs to operator_id in trips_performed
ROUTES: list[str] = []  # Optional source route IDs that agree with GTFS route_id
# Use e.g. ["9999*", "TEST"] or Path("non_revenue_routes.txt").
NON_REVENUE_ROUTES: list[str] | Path = []
START_DATE = ""
END_DATE = ""
EXPORT_STOP_VISITS = True  # Also allow runtime-only folders when both are selected
EXPORT_TRIPS_PERFORMED = True
EXPORT_CSV = False
EXPORT_PARQUET = True  # Requires pyarrow
OUTPUT_GROUPING = "month"  # month, single or route, per selected table
CONFLICT_POLICY = "error"  # "quarantine" saves disputed records separately and continues.
MIN_COVERAGE_PCT = 80.0  # Zero always warns. Set to 0 to flag only missing records.
SERVICE_GROUPS: dict[str, str] = {}  # Exact service_id to label, e.g. {"4": "Weekday"}
SAVE_DIAGNOSTICS = True
SAVE_RUN_LOG = True
REQUIRE_RUN_LOG = True  # Fail if a requested log cannot be written
SERVICE_DAY_START_HOUR = 3
# === END CONFIG ===

logger = logging.getLogger("clever_to_tides")
logger.setLevel(logging.INFO)
TRIP_ID_MODE = "hashed"
KEEP_TRIP_TYPE = "Revenue"

VISIT_COLUMN_MAP: dict[str, str | None] = {
    "date": "Date",
    "trip": "Trip",
    "route": "Route",
    "direction": "Direction",
    "vehicle": "Vehicle",
    "variation": "Variation",
    "timepoint_order": "Timepoint Order",
    "timepoint_id": "Timepoint ID",
    "actual_time": "Actual Time",
    "arrival_time": "Arrival Time",
    "departure_time": "Departure Time",
    "scheduled_passing": "Scheduled Passing Time",
}

# TIDES stop_visits output columns in the exact order of the template.
VISIT_TIDES_COLS: list[str] = [
    "service_date",
    "trip_id_performed",
    "trip_stop_sequence",
    "scheduled_stop_sequence",
    "pattern_id",
    "vehicle_id",
    "dwell",
    "stop_id",
    "timepoint",
    "schedule_arrival_time",
    "schedule_departure_time",
    "actual_arrival_time",
    "actual_departure_time",
    "distance",
    "boarding_1",
    "alighting_1",
    "boarding_2",
    "alighting_2",
    "departure_load",
    "door_open",
    "door_close",
    "door_status",
    "ramp_deployed_time",
    "ramp_failure",
    "kneel_deployed_time",
    "lift_deployed_time",
    "bike_rack_deployed",
    "bike_load",
    "revenue",
    "number_of_transactions",
    "schedule_relationship",
]

# Required input columns to produce a useful stop_visits file.
VISIT_REQ_COLS: list[str] = [
    v
    for k in ("date", "trip", "timepoint_order", "timepoint_id")
    if (v := VISIT_COLUMN_MAP[k]) is not None
]

# Optional input columns (used when present).
VISIT_OPT_COLS: list[str] = [
    v
    for k in (
        "route",
        "direction",
        "vehicle",
        "variation",
        "actual_time",
        "arrival_time",
        "departure_time",
        "scheduled_passing",
    )
    if (v := VISIT_COLUMN_MAP[k]) is not None
]


def normalize_text(series: pd.Series) -> pd.Series:
    """Normalize text values: strip, collapse whitespace, coerce common blanks to NA."""
    return (
        series.astype("string")
        .str.strip()
        .str.replace(r"\s+", " ", regex=True)
        .replace({"": pd.NA, "nan": pd.NA, "NaN": pd.NA, "N/A": pd.NA})
    )


def parse_service_date(date_series: pd.Series) -> pd.Series:
    """Parse Date (m/d/YYYY) into ISO service_date (YYYY-MM-DD)."""
    s = normalize_text(date_series)
    dt = pd.to_datetime(s, errors="coerce", format="%m/%d/%Y")
    bad = int(dt.isna().sum())
    if bad:
        logger.warning("Failed to parse %d Date values; emitting blanks for those rows.", bad)
    return dt.dt.strftime("%Y-%m-%d").astype("string")


def split_trip_token(trip_series: pd.Series) -> pd.Series:
    """Extract the trip token from the Trip field.

    # CLEVER Trip field format: "HH:MM <trip_token>" (e.g. "04:02 1550064")
    If parsing fails, emits NA and logs a warning.
    """
    s = normalize_text(trip_series).fillna("")
    parts = s.str.split(r"\s+", n=1, expand=True)

    trip_token = (
        parts[1].astype("string").fillna("").str.strip()
        if parts.shape[1] > 1
        else pd.Series("", index=s.index, dtype="string")
    )

    if (trip_token == "").any():
        logger.warning(
            "Some Trip values did not include a second token (trip token). "
            "trip_id_performed may be blank for those rows."
        )

    return trip_token.replace({"": pd.NA}).astype("string")


def parse_route_short(route_text: pd.Series) -> pd.Series:
    """Route like '101 - Fort Hunt - Mount Vernon' -> '101' (best-effort).

    # CLEVER default format
    """
    s = normalize_text(route_text).fillna("")
    left = s.str.split(r"\s+[-–—]\s*|[-–—]\s+", n=1, expand=True)[0].astype("string").str.strip()
    digits = left.str.extract(r"^\s*([0-9A-Za-z]+)\s*$")[0]
    return digits.fillna(left).replace({"": pd.NA}).astype("string")


def visit_normalize_vehicle_id(vehicle_series: pd.Series) -> pd.Series:
    """Normalize vehicle id values (trim whitespace, strip float suffix).

    # CLEVER sometimes exports vehicle IDs as floats (e.g. "7906.0")
    """
    s = normalize_text(vehicle_series)
    return s.str.replace(r"\.0$", "", regex=True).replace({"<NA>": pd.NA}).astype("string")


def visit_normalize_dt_series(series: pd.Series) -> pd.Series:
    """Normalize datetime-like strings prior to pandas parsing."""
    return normalize_text(series)


def parse_dt(series: pd.Series, *, col_name: str) -> pd.Series:
    """Parse datetime series robustly; logs count of unparseable values."""
    values = visit_normalize_dt_series(series)
    if int(pd.__version__.split(".")[0]) >= 2:
        dt = pd.to_datetime(values, errors="coerce", format="mixed")
    else:
        dt = pd.to_datetime(values, errors="coerce")
    bad = int((values.notna() & dt.isna()).sum())
    missing = int(values.isna().sum())
    if missing:
        logger.info("%d blank %s values before time fallback.", missing, col_name)
    if bad:
        logger.warning("Failed to parse %d values in %r.", bad, col_name)
    return dt


def visit_dt_to_iso(series: pd.Series) -> pd.Series:
    """Datetime -> ISO string (YYYY-MM-DDTHH:MM:SS); NaT -> NA."""
    return series.dt.strftime("%Y-%m-%dT%H:%M:%S").astype("string")


def warn_missing_columns(df: pd.DataFrame) -> None:
    """Check for missing columns and log warnings or raise errors."""
    missing_req = [c for c in VISIT_REQ_COLS if c not in df.columns]
    if missing_req:
        raise ValueError(f"Missing required input columns: {missing_req}")

    missing_opt = [c for c in VISIT_OPT_COLS if c not in df.columns]
    if missing_opt:
        logger.warning("Missing optional input columns (will continue): %s", missing_opt)


# Column read_input_folder adds to name the file each row came from.


def normalize_timepoint_order(series: pd.Series, trip_key: pd.DataFrame | None = None) -> pd.Series:
    """Parse Timepoint Order as integer-ish sequence.

    Policy:
    - If values parse as numeric:
        - if any are < 0, we drop them to NA and warn.
        - a trip whose smallest value is 0 is zero-based, so its whole
          sequence is shifted by +1 and we warn (schema expects min 1).
          Shifting only the zero would collide with the trip's existing 1
          ([0, 1, 2] -> [1, 1, 2]).
    - If unparseable, NA with warning elsewhere.

    Args:
        series: Raw Timepoint Order values.
        trip_key: Columns identifying each trip (e.g. ``service_date`` and
            ``trip_id_performed``), aligned with *series*. When omitted, the
            whole series is treated as one trip.
    """
    seq = pd.to_numeric(series, errors="coerce")

    neg = seq.notna() & (seq < 0)
    if neg.any():
        logger.warning(
            "Found %d rows with negative %r; setting those sequences to blank.",
            int(neg.sum()),
            VISIT_COLUMN_MAP["timepoint_order"],
        )
        seq = seq.mask(neg)

    if trip_key is None:
        trip_key = pd.DataFrame({"_trip": 0}, index=seq.index)
    groups = [trip_key[c] for c in trip_key.columns]
    zero_based = seq.groupby(groups, dropna=False).transform("min").eq(0)
    if zero_based.any():
        logger.warning(
            "Found %d trip(s) whose %r starts at 0; shifting each such trip's "
            "sequence by +1 (%d rows).",
            len(trip_key.loc[zero_based].drop_duplicates()),
            VISIT_COLUMN_MAP["timepoint_order"],
            int(zero_based.sum()),
        )
        seq = seq.mask(zero_based, seq + 1)

    # Keep as nullable Int64
    return seq.round(0).astype("Int64")


def warn_nonconsecutive_sequences(
    df_out: pd.DataFrame,
    *,
    service_date_col: str = "service_date",
    trip_id_col: str = "trip_id_performed",
    seq_col: str = "trip_stop_sequence",
) -> None:
    """Warn if sequences within (service_date, trip_id_performed) are not consecutive starting at 1.

    We do NOT fix them (user asked to accept timepoint order), but we do make it visible.
    """
    if df_out.empty:
        return

    key_cols = [service_date_col, trip_id_col]
    missing_keys = [c for c in key_cols + [seq_col] if c not in df_out.columns]
    if missing_keys:
        return

    tmp = df_out[key_cols + [seq_col]].copy()
    tmp = tmp.dropna(subset=key_cols, how="any")

    def _is_consecutive(s: pd.Series) -> bool:
        vals = pd.to_numeric(s, errors="coerce").dropna().astype(int).tolist()
        if not vals:
            return True
        vals_sorted = sorted(set(vals))
        return vals_sorted[0] == 1 and vals_sorted == list(range(1, vals_sorted[-1] + 1))

    bad_groups = 0
    for _, g in tmp.groupby(key_cols, dropna=False):
        if not _is_consecutive(g[seq_col]):
            bad_groups += 1

    if bad_groups:
        logger.warning(
            "Timepoint-based sequencing: %d trip(s) have non-consecutive %r values. "
            "This may violate strict TIDES schema expectations for stop order.",
            bad_groups,
            seq_col,
        )


def warn_duplicate_sequences(
    df_out: pd.DataFrame,
    *,
    service_date_col: str = "service_date",
    trip_id_col: str = "trip_id_performed",
    seq_col: str = "trip_stop_sequence",
) -> None:
    """Warn if a sequence value repeats within (service_date, trip_id_performed).

    The consecutiveness check above looks at distinct values only, so it cannot
    see a repeated value; a repeat makes stop order within the trip ambiguous.
    """
    key_cols = [service_date_col, trip_id_col, seq_col]
    if df_out.empty or any(c not in df_out.columns for c in key_cols):
        return

    tmp = df_out[key_cols].dropna(subset=[seq_col])
    dup = tmp.duplicated(keep=False)
    if dup.any():
        logger.warning(
            "%d trip(s) repeat a %r value (%d rows); stop order within those trips is ambiguous.",
            len(tmp.loc[dup, [service_date_col, trip_id_col]].drop_duplicates()),
            seq_col,
            int(dup.sum()),
        )


# =============================================================================
# CORE CONVERSION
# =============================================================================


def visit_convert_to_tides(df: pd.DataFrame, *, include_sources: bool = False) -> pd.DataFrame:
    """Convert an AVL stop visit export to TIDES stop_visits.csv."""
    nonblank = df.astype("string").apply(lambda column: column.str.strip().fillna("").ne(""))
    df = df.loc[nonblank.any(axis=1)].copy()
    warn_missing_columns(df)

    out = pd.DataFrame(index=df.index)

    # service_date
    out["service_date"] = parse_service_date(df[VISIT_COLUMN_MAP["date"]])

    # Trip token + vehicle_id (both feed trip_id_performed below)
    trip_token = split_trip_token(df[VISIT_COLUMN_MAP["trip"]])

    if VISIT_COLUMN_MAP["vehicle"] in df.columns:
        vehicle_id = visit_normalize_vehicle_id(df[VISIT_COLUMN_MAP["vehicle"]])
    else:
        vehicle_id = pd.Series(pd.NA, index=df.index, dtype="string")

    # trip_id_performed
    trip_id_mode = str(TRIP_ID_MODE).strip().lower()
    if trip_id_mode not in {"token", "hashed"}:
        logger.warning("TRIP_ID_MODE=%r is invalid; defaulting to 'token'.", TRIP_ID_MODE)
        trip_id_mode = "token"

    # Hash inputs match choose_trip_id_performed
    # exactly; change both together or the two outputs stop joining.
    hashed = pd.Series(
        [
            f"perf_{stable_id(str(sd), str(tt), str(vv))}"
            for sd, tt, vv in zip(
                out["service_date"].fillna(""),
                trip_token.fillna(""),
                vehicle_id.fillna(""),
            )
        ],
        index=df.index,
        dtype="string",
    ).replace({"perf_" + stable_id("", "", ""): pd.NA})

    if trip_id_mode == "token":
        # A token run by more than one vehicle on a date is a split or doubled
        # trip; hash each vehicle's instance, as the trips_performed converter does.
        n_vehicles = vehicle_id.groupby([out["service_date"], trip_token], dropna=False).transform(
            "nunique"
        )
        multi = (n_vehicles > 1) & trip_token.notna()
        if multi.any():
            logger.warning(
                "%d rows belong to trip tokens run by more than one vehicle on a "
                "service_date; used hashed trip_id_performed (service_date, trip token, "
                "vehicle_id) for those rows.",
                int(multi.sum()),
            )
        out["trip_id_performed"] = trip_token.where(~multi, hashed)
    else:
        out["trip_id_performed"] = hashed

    # sequences + stop_id
    seq = normalize_timepoint_order(
        df[VISIT_COLUMN_MAP["timepoint_order"]],
        out[["service_date", "trip_id_performed"]],
    )
    bad_seq = int(seq.isna().sum())
    if bad_seq:
        logger.warning(
            "Failed to parse %d %r values as integers; emitting blanks for those rows.",
            bad_seq,
            VISIT_COLUMN_MAP["timepoint_order"],
        )

    out["trip_stop_sequence"] = seq
    out["scheduled_stop_sequence"] = seq

    out["stop_id"] = normalize_text(df[VISIT_COLUMN_MAP["timepoint_id"]])

    # vehicle_id
    out["vehicle_id"] = vehicle_id
    if out["vehicle_id"].isna().any():
        logger.warning("vehicle_id is missing on %d rows.", int(out["vehicle_id"].isna().sum()))

    # pattern_id (synthetic)
    route_short = (
        parse_route_short(df[VISIT_COLUMN_MAP["route"]])
        if VISIT_COLUMN_MAP["route"] in df.columns
        else pd.Series(pd.NA, index=df.index)
    )
    direction = (
        normalize_text(df[VISIT_COLUMN_MAP["direction"]])
        if VISIT_COLUMN_MAP["direction"] in df.columns
        else pd.Series(pd.NA, index=df.index)
    )

    if VISIT_COLUMN_MAP["variation"] in df.columns:
        var = (
            pd.to_numeric(df[VISIT_COLUMN_MAP["variation"]], errors="coerce")
            .astype("Int64")
            .astype("string")
        )
        var = var.replace({"<NA>": pd.NA})
    else:
        var = pd.Series(pd.NA, index=df.index, dtype="string")

    pattern = (
        route_short.fillna("").astype("string").str.strip()
        + "|"
        + direction.fillna("").astype("string").str.strip()
        + "|"
        + var.fillna("").astype("string").str.strip()
    ).str.strip("|")
    out["pattern_id"] = pattern.replace({"": pd.NA}).astype("string")

    # timepoint flag (boolean per schema)
    out["timepoint"] = True

    # --- Times: scheduled + actual
    # Scheduled Passing Time -> schedule_arrival_time + schedule_departure_time
    if VISIT_COLUMN_MAP["scheduled_passing"] in df.columns:
        sched_dt = parse_dt(
            df[VISIT_COLUMN_MAP["scheduled_passing"]],
            col_name=VISIT_COLUMN_MAP["scheduled_passing"],
        )
        sched_iso = visit_dt_to_iso(sched_dt).where(sched_dt.notna(), pd.NA)
        out["schedule_arrival_time"] = sched_iso
        out["schedule_departure_time"] = sched_iso
    else:
        out["schedule_arrival_time"] = pd.NA
        out["schedule_departure_time"] = pd.NA

    # Arrival/Departure -> actual arrival/departure; fallback to Actual Time
    arrival_dt = (
        parse_dt(
            df[VISIT_COLUMN_MAP["arrival_time"]],
            col_name=VISIT_COLUMN_MAP["arrival_time"],
        )
        if VISIT_COLUMN_MAP["arrival_time"] in df.columns
        else pd.Series(pd.NaT, index=df.index)
    )
    depart_dt = (
        parse_dt(
            df[VISIT_COLUMN_MAP["departure_time"]],
            col_name=VISIT_COLUMN_MAP["departure_time"],
        )
        if VISIT_COLUMN_MAP["departure_time"] in df.columns
        else pd.Series(pd.NaT, index=df.index)
    )
    actual_dt = (
        parse_dt(
            df[VISIT_COLUMN_MAP["actual_time"]],
            col_name=VISIT_COLUMN_MAP["actual_time"],
        )
        if VISIT_COLUMN_MAP["actual_time"] in df.columns
        else pd.Series(pd.NaT, index=df.index)
    )

    arrival_best = arrival_dt.where(arrival_dt.notna(), actual_dt)
    depart_best = depart_dt.where(depart_dt.notna(), actual_dt)

    out["actual_arrival_time"] = visit_dt_to_iso(arrival_best).where(arrival_best.notna(), pd.NA)
    out["actual_departure_time"] = visit_dt_to_iso(depart_best).where(depart_best.notna(), pd.NA)

    # dwell seconds (only when both present and non-negative)
    dwell_sec = (depart_best - arrival_best).dt.total_seconds()
    dwell_ok = dwell_sec.notna() & (dwell_sec >= 0)
    if (~dwell_ok & dwell_sec.notna()).any():
        logger.warning(
            "Found %d rows with negative dwell (departure before arrival); "
            "leaving dwell blank for those rows.",
            int((~dwell_ok & dwell_sec.notna()).sum()),
        )
    out["dwell"] = dwell_sec.where(dwell_ok, pd.NA).round(0).astype("Int64")

    # Fields CLEVER Stop Visit Events doesn't provide: leave blank
    blanks = [
        "distance",
        "boarding_1",
        "alighting_1",
        "boarding_2",
        "alighting_2",
        "departure_load",
        "door_open",
        "door_close",
        "door_status",
        "ramp_deployed_time",
        "ramp_failure",
        "kneel_deployed_time",
        "lift_deployed_time",
        "bike_rack_deployed",
        "bike_load",
        "revenue",
        "number_of_transactions",
    ]
    for c in blanks:
        out[c] = pd.NA

    # schedule_relationship: schema enum value
    out["schedule_relationship"] = "Scheduled"

    # Warn about strict-schema expectations we are knowingly violating / risking
    warn_nonconsecutive_sequences(out)
    warn_duplicate_sequences(out)

    # Minimal sanity warnings
    if out["service_date"].isna().any():
        logger.warning("service_date is missing on %d rows.", int(out["service_date"].isna().sum()))
    if out["stop_id"].isna().any():
        logger.warning("stop_id is missing on %d rows.", int(out["stop_id"].isna().sum()))
    if out["trip_id_performed"].isna().any():
        logger.warning(
            "trip_id_performed is missing on %d rows.",
            int(out["trip_id_performed"].isna().sum()),
        )
    if out["trip_stop_sequence"].isna().any():
        logger.warning(
            "trip_stop_sequence is missing on %d rows (unparseable %r).",
            int(out["trip_stop_sequence"].isna().sum()),
            VISIT_COLUMN_MAP["timepoint_order"],
        )

    # Final order + stable dtypes for CSV output
    out = out.reindex(columns=VISIT_TIDES_COLS)
    if include_sources:
        for event, direct in [("arrival", arrival_dt), ("departure", depart_dt)]:
            source = pd.Series("missing", index=out.index, dtype="string")
            source.loc[actual_dt.notna()] = "actual_time"
            source.loc[direct.notna()] = f"{event}_time"
            out[f"{event}_time_source"] = source

    # Convert nullable Int64 columns to plain strings/blank for cleaner CSV, if desired.
    # Keep as numeric if you prefer strict typing in downstream ingestion.
    # Here we keep numeric for seq + dwell, which is generally what schemas expect.
    return out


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

# Required input columns for this converter (excluding optional operator/stops).
REQ_COLS: list[str] = [
    v
    for k in (
        "vehicle",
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
        logger.info(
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
    exports, so the stop visit converter derives identical IDs. In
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
    """Convert an AVL runtime export to TIDES trips_performed.csv."""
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
        logger.warning(
            "Trip Type filter enabled (keep=%r): dropped %d rows of other types: %s",
            KEEP_TRIP_TYPE,
            total_dropped,
            dropped_counts,
        )

    if df.empty:
        logger.warning("No rows remain after Trip Type filtering.")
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
        logger.warning(
            "Dropping %d rows: neither Scheduled Start Time nor Actual Start Time is parseable.",
            n_drop,
        )
        df = df.loc[~mask_undated].copy()
        sched_start_dt = sched_start_dt.loc[~mask_undated]
        sched_end_dt = sched_end_dt.loc[~mask_undated]
        actual_start_dt = actual_start_dt.loc[~mask_undated]
        actual_end_dt = actual_end_dt.loc[~mask_undated]
        best_start_dt = best_start_dt.loc[~mask_undated]

    # vehicle_id is required by schema
    vehicle_id = normalize_vehicle_id(df[COLUMN_MAP["vehicle"]])
    mask_no_vehicle = vehicle_id.isna()
    if mask_no_vehicle.any():
        n_drop = int(mask_no_vehicle.sum())
        logger.warning("Dropping %d rows: missing Vehicle / vehicle_id.", n_drop)
        df = df.loc[~mask_no_vehicle].copy()
        vehicle_id = vehicle_id.loc[~mask_no_vehicle]
        sched_start_dt = sched_start_dt.loc[~mask_no_vehicle]
        sched_end_dt = sched_end_dt.loc[~mask_no_vehicle]
        actual_start_dt = actual_start_dt.loc[~mask_no_vehicle]
        actual_end_dt = actual_end_dt.loc[~mask_no_vehicle]
        best_start_dt = best_start_dt.loc[~mask_no_vehicle]

    if df.empty:
        logger.warning("No rows remain after dropping missing vehicle_id.")
        return pd.DataFrame(columns=TIDES_COLS)

    out = pd.DataFrame(index=df.index)

    # Required schema fields
    out["service_date"] = service_date_from_start(best_start_dt, SERVICE_DAY_START_HOUR)
    out["vehicle_id"] = vehicle_id

    # GTFS trip_id from source trip_id field
    out["trip_id_scheduled"] = (
        df[COLUMN_MAP["trip_id"]].astype("string").str.strip().replace({"": pd.NA})
    )

    # Per schema: trip_id_performed must be unique within service_date
    trip_id_mode = str(TRIP_ID_MODE).strip().lower()
    if trip_id_mode not in {"token", "hashed"}:
        logger.warning("TRIP_ID_MODE=%r is invalid; defaulting to 'token'.", TRIP_ID_MODE)
        trip_id_mode = "token"
    out["trip_id_performed"], n_multi_rows = choose_trip_id_performed(
        out["service_date"],
        out["trip_id_scheduled"],
        out["vehicle_id"],
        mode=trip_id_mode,
    )
    if n_multi_rows and trip_id_mode == "token":
        logger.warning(
            "%d rows belong to TripIDs run by more than one vehicle on a service_date; "
            "used hashed trip_id_performed (service_date, TripID, vehicle_id) for those rows.",
            n_multi_rows,
        )
    n_repeat = int(out.duplicated(["service_date", "trip_id_performed"], keep=False).sum())
    if n_repeat:
        logger.warning(
            "%d rows repeat a service_date, TripID, and vehicle, so they share a "
            "trip_id_performed. Checking for equivalent records or separate intervals.",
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
        logger.warning(
            "Kept rows with missing actual times: %d missing actual start, %d missing actual end.",
            n_missing_actual_start,
            n_missing_actual_end,
        )

    # Required field checks per schema (service_date, trip_id_performed, vehicle_id)
    for req in ("service_date", "trip_id_performed", "vehicle_id"):
        if out[req].isna().any():
            bad = out.loc[out[req].isna()].head(10)
            raise ValueError(f"Nulls found in required column '{req}'. Sample:\n{bad}")

    return out


def active_days(cal: pd.DataFrame, exceptions: pd.DataFrame, day: str) -> set[str]:
    """Apply both weekday rules and service-date overrides."""
    stamp = pd.Timestamp(day)
    key = stamp.strftime("%Y%m%d")
    weekday = (
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    )[stamp.weekday()]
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


def feed_tables(path: Path, names: tuple[str, ...]) -> dict[str, pd.DataFrame]:
    """Read selected GTFS tables without extracting archives."""

    def get_tables(files: list[str], source: Path | ZipFile) -> dict[str, pd.DataFrame]:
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
        return get_tables([p.relative_to(path).as_posix() for p in path.rglob("*.txt")], path)
    else:
        with ZipFile(path) as archive:
            return get_tables(archive.namelist(), archive)


def non_revenue_rules(source: Sequence[str] | Path | str | None) -> list[str]:
    """Accept explicit textual IDs or a one-entry-per-line UTF-8 route list."""
    if source is None:
        return []
    if isinstance(source, (str, Path)):
        path = Path(source).expanduser()
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read non-revenue route list {path}: {exc}") from exc
        source = [line.partition("#")[0] for line in lines]
    rules = []
    for entry in source:
        if not isinstance(entry, str):
            raise ValueError("Use quoted text IDs for NON_REVENUE_ROUTES.")
        rule = entry.strip()
        if rule == "*" or "*" in rule[:-1]:
            raise ValueError(f"Use an exact route ID or a prefix with one trailing *: {rule!r}")
        if rule and rule not in rules:
            rules.append(rule)
    return rules


class RouteExclusions:
    """Apply the same route rules to both CLEVER reports and each GTFS feed."""

    def __init__(self, rules: list[str]) -> None:
        """Track excluded input rows separately from scheduled trip definitions."""
        self.exact = {r for r in rules if not r.endswith("*")}
        self.prefixes = tuple(r[:-1] for r in rules if r.endswith("*"))
        self.counts: dict[str, Counter[str]] = defaultdict(Counter)

    def matches(self, route: str) -> bool:
        """Preserve leading zeros, hyphens and case in route IDs."""
        return route in self.exact or route.startswith(self.prefixes)

    def mask(self, routes: pd.Series, kind: str) -> pd.Series:
        """Count each excluded row once even if several rules match."""
        excluded = {r for r in routes.dropna().unique() if self.matches(r)}
        mask = routes.isin(excluded)
        for route, count in routes[mask].value_counts().items():
            self.counts[str(route)][kind] += count
        return mask

    def report(self, dest: Path) -> str:
        """Show the actual route IDs excluded from this run."""
        if not self.counts:
            logger.warning("No routes matched the configured non-revenue list.")
            return ". No matching non-revenue routes"
        fields = ["runtime_rows", "visit_rows", "gtfs_trips"]
        rows = [[r, *(counts[k] for k in fields)] for r, counts in sorted(self.counts.items())]
        pd.DataFrame(rows, columns=["route_id", *fields]).to_csv(
            dest / "excluded_routes.csv", index=False
        )
        return ". Excluded non-revenue routes " + ", ".join(sorted(self.counts))


def read_feed(
    path: Path, crosswalk_path: Path | None = None, exclusions: RouteExclusions | None = None
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Read the schedule, retaining GTFS hours after midnight and exact identifiers."""
    tables = feed_tables(
        path,
        (
            "calendar",
            "calendar_dates",
            "trips",
            "stop_times",
            "feed_info",
            "frequencies",
        ),
    )
    if not {"trips", "stop_times"}.issubset(tables) or not {
        "calendar",
        "calendar_dates",
    }.intersection(tables):
        raise ValueError("GTFS needs trips, stop_times and at least one service calendar.")
    schedule = tables["trips"]
    times = tables["stop_times"]
    frequencies = tables.get("frequencies", pd.DataFrame())
    if exclusions:
        excluded = exclusions.mask(schedule.route_id, "gtfs_trips")
        if excluded.any():
            removed = schedule.loc[excluded, "trip_id"]
            schedule = schedule.loc[~excluded].copy()
            times = times.loc[~times.trip_id.isin(removed)].copy()
            if not frequencies.empty:
                frequencies = frequencies.loc[~frequencies.trip_id.isin(removed)]
            logger.info("Excluded %d non-revenue GTFS trips from %s.", len(removed), path.name)
    if not frequencies.empty:
        raise ValueError("Expand frequencies.txt to fixed trips before matching schedules.")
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
    times = times.sort_values(["trip_id", "sequence"])
    bounds = times.groupby("trip_id", sort=False).agg(
        start=("departure_time", "first"), finish=("arrival_time", "last")
    )
    for col in ("start", "finish"):
        bounds[col] = service_seconds(pd.to_timedelta(bounds[col])).astype("int64")
    schedule = schedule.merge(
        bounds, how="left", left_on="trip_id", right_index=True, validate="one_to_one"
    )
    # CLEVER timepoint order can differ from GTFS stop_sequence. Keep the stop
    # and scheduled service clock for matching, including times after midnight.
    points: dict[str, list[tuple]] = defaultdict(list)
    if "timepoint" in times:
        marked = times.loc[times.timepoint.eq("1")]
        clock = marked.departure_time.replace("", pd.NA).fillna(marked.arrival_time)
        seconds = service_seconds(pd.to_timedelta(clock))
        for row, stamp in zip(marked.itertuples(), seconds):
            points[str(row.trip_id)].append(
                (row.sequence, getattr(row, "stop_id", ""), int(stamp) if pd.notna(stamp) else None)
            )
    schedule["points"] = pd.Series(
        [tuple(points.get(tid, ())) for tid in schedule.trip_id], index=schedule.index, dtype=object
    )
    # Only unknown (vendor) IDs can use the clock alone. A known ordinary stop
    # can share a scheduled minute with a nearby timepoint.
    ordinary = {}
    if points and "stop_id" in times:
        regular = times.loc[times.timepoint.ne("1"), ["trip_id", "stop_id"]]
        ordinary = regular.groupby("trip_id", sort=False).stop_id.agg(frozenset).to_dict()
    schedule["ordinary_stops"] = schedule.trip_id.map(ordinary.get)
    schedule["source_id"] = ""
    if crosswalk_path is not None and not version:
        logger.warning("Ignored trip crosswalk because feed_info.txt lacks feed_version.")
    if version and crosswalk_path is not None:
        rows = pd.read_csv(crosswalk_path, dtype=str, keep_default_na=False)
        rows = rows[rows.feed_version.eq(version)]
        if exclusions and not rows.empty:
            rows = rows.loc[~rows.route.map(exclusions.matches)]
        if rows.empty:
            logger.warning("No crosswalk entries for feed version %s.", version)
        if rows.duplicated(["route", "tsde_trip_id"]).any():
            raise ValueError("Ambiguous source trip IDs in GTFS crosswalk.")
        lookup = rows.set_index(
            ["route", "gtfs_service_id", "gtfs_trip_id", "gtfs_block_id"]
        ).tsde_trip_id
        index = pd.MultiIndex.from_frame(
            schedule[["route_id", "service_id", "trip_id", "block_id"]]
        )
        schedule["source_id"] = lookup.reindex(index).fillna("").to_numpy()
    return schedule, cal, exceptions, info


def signup_windows(gtfs: Path, days: set[str]) -> list[tuple[Path, str, list[str]]]:
    """Resolve each requested service date against one explicit, inclusive GTFS window.

    Set GTFS_PATH to a single feed or an explicit CSV.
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


def gtfs_input(value: Path | str | Sequence[Path | str] | None) -> Path | list[Path] | None:
    """Validate notebook and CLI paths before scanning potentially large CLEVER exports."""
    if not value or (isinstance(value, str) and not value.strip()):
        return None
    entries = value if isinstance(value, (list, tuple)) else [value]
    paths = []
    for entry in entries:
        if not isinstance(entry, (str, Path)) or not str(entry).strip():
            raise ValueError("GTFS_PATH must contain paths to ZIPs or extracted feed folders.")
        path = Path(entry).expanduser()
        if not path.is_dir():
            if not path.is_file():
                raise ValueError(f"GTFS path not found: {path}. Check GTFS_PATH or --gtfs.")
            if path.suffix.lower() == ".csv":
                if len(entries) > 1:
                    raise ValueError(
                        "Supply a dated signup CSV by itself, separate from feed paths."
                    )
            elif not is_zipfile(path):
                raise ValueError(f"Expected a GTFS ZIP, extracted folder or signup CSV: {path}")
        if path not in paths:
            paths.append(path)
    return paths[0] if len(paths) == 1 else paths


def feed_span(cal: pd.DataFrame, exc: pd.DataFrame, info: pd.DataFrame) -> tuple[str, str]:
    """Separate dates outside the feed from dates with no scheduled service."""
    bounds = []
    if not cal.empty:
        bounds.append((cal.start_date.min(), cal.end_date.max()))
    if not exc.empty:
        bounds.append((exc.date.min(), exc.date.max()))
    limits = info.iloc[0] if len(info) == 1 else {}
    starts = limits.get("feed_start_date") or min((a for a, _ in bounds), default="")
    ends = limits.get("feed_end_date") or max((b for _, b in bounds), default="")
    return starts, ends


def combined_schedules(
    feeds: list[Path],
    days: set[str],
    routes: set[str],
    crosswalk_path: Path | None,
    *,
    discovered: bool = False,
    exclusions: RouteExclusions | None = None,
    outside_feed: set[str] | None = None,
) -> Iterator[tuple[str, str, pd.DataFrame]]:
    """Use calendar dates and require agreement on overlapping active schedules."""
    fields = [
        "route_id",
        "trip_id",
        "service_id",
        "block_id",
        "start",
        "finish",
        "direction_id",
        "shape_id",
        "source_id",
        "points",
        "ordinary_stops",
    ]
    empty = pd.DataFrame(columns=fields)
    plans: dict[str, pd.DataFrame] = {}
    sources: dict[str, list[str]] = {}
    date_keys = {day: day.replace("-", "") for day in sorted(days)}
    uncovered = days.copy()
    for path in feeds:
        # Avoid loading potentially large stop_times files for historical signups.
        meta = feed_tables(path, ("calendar", "calendar_dates", "feed_info"))
        if not {"calendar", "calendar_dates"}.intersection(meta):
            if not discovered:
                raise ValueError(f"{path} has no GTFS calendar. Check the selected feed paths.")
            with ZipFile(path) as z:
                if any(Path(n).name == "trips.txt" for n in z.namelist()):
                    raise ValueError(f"{path.name} has trips but no GTFS calendar.")
            logger.info("Skipping non-schedule ZIP %s", path.name)
            continue
        cal = meta.get("calendar", pd.DataFrame())
        exc = meta.get(
            "calendar_dates",
            pd.DataFrame(columns=["date", "service_id", "exception_type"]),
        )
        info = meta.get("feed_info", pd.DataFrame())
        if cal.empty and exc.empty:
            raise ValueError(f"{path.name} has no GTFS calendar dates.")
        starts, ends = feed_span(cal, exc, info)
        eligible = [day for day, key in date_keys.items() if starts <= key <= ends]
        if not eligible:
            continue
        uncovered.difference_update(eligible)
        logger.info("Checking GTFS %s for %s through %s", path.name, eligible[0], eligible[-1])
        schedule, _, _, _ = read_feed(path, crosswalk_path, exclusions)
        if routes:
            schedule = schedule.loc[schedule.route_id.isin(routes)]
        cache = {}
        for day in eligible:
            services = frozenset(active_days(cal, exc, day))
            if not services:
                continue
            if services not in cache:
                active = schedule.loc[schedule.service_id.isin(services), fields]
                cache[services] = active.sort_values("trip_id", ignore_index=True)
            plan = cache[services]
            if day in plans and not plans[day].equals(plan):
                raise ValueError(
                    f"Conflicting GTFS schedules on {day} in {sources[day][0]} and {path.name}. "
                    "Set GTFS_PATH to a signup CSV with signup,start_date,end_date,gtfs "
                    "using confirmed dates, or set GTFS_PATH = None to skip GTFS."
                )
            plans[day] = plan
            sources.setdefault(day, []).append(path.name)
    if uncovered:
        if outside_feed is not None:
            outside_feed.update(uncovered)
        logger.warning(
            "Cannot check scheduled coverage for dates outside all GTFS feed ranges: %s",
            date_ranges(uncovered),
        )
    overlaps = sum(len(names) > 1 for names in sources.values())
    if overlaps:
        logger.info("Overlapping GTFS feeds agreed on matching fields for %d dates.", overlaps)
    for day in sorted(days):
        yield day, " | ".join(sources.get(day, [])), plans.get(day, empty)


def active_schedules(
    gtfs: Path | list[Path],
    days: set[str],
    routes: set[str],
    crosswalk_path: Path | None,
    exclusions: RouteExclusions | None = None,
    outside_feed: set[str] | None = None,
) -> Iterator[tuple[str, str, pd.DataFrame]]:
    """Read each selected feed once and yield its active trips in service-date order."""
    if isinstance(gtfs, list):
        yield from combined_schedules(
            gtfs, days, routes, crosswalk_path, exclusions=exclusions, outside_feed=outside_feed
        )
        return
    if gtfs.is_dir() and not (gtfs / "trips.txt").is_file():
        archives = sorted(
            p
            for p in gtfs.iterdir()
            if p.is_file() and p.suffix.lower() == ".zip" and not p.name.startswith((".", "~$"))
        )
        if archives:
            yield from combined_schedules(
                archives,
                days,
                routes,
                crosswalk_path,
                discovered=True,
                exclusions=exclusions,
                outside_feed=outside_feed,
            )
            return
    for path, signup, selected in signup_windows(gtfs, days):
        schedule, cal, exceptions, info = read_feed(path, crosswalk_path, exclusions)
        starts, ends = feed_span(cal, exceptions, info)
        if routes:
            schedule = schedule.loc[schedule.route_id.isin(routes)]
        for day in selected:
            ids = active_days(cal, exceptions, day)
            if outside_feed is not None and not starts <= day.replace("-", "") <= ends:
                outside_feed.add(day)
            yield day, signup, schedule[schedule.service_id.isin(ids)]


def match_timepoint(
    points: tuple, ordinary: frozenset | None, stop: str, order: int, clock: float
) -> int | None:
    """Match a unique stop on a linked trip, disambiguating loops and vendor IDs."""
    candidates = [p for p in points if p[1] == stop]
    if len(candidates) == 1:
        return candidates[0][0]
    if not candidates and ordinary and stop in ordinary:
        return None
    # CLEVER numbers timepoints, while GTFS numbers all stops. On a loop the
    # order can coincide with the sequence of a different visit to this stop.
    if pd.notna(clock):
        timed = [p for p in (candidates or points) if p[2] == clock]
        if len(timed) == 1:
            return timed[0][0]
        if candidates and timed:
            candidates = timed
    # Sequence can break a tie for a known stop, never for an unknown vendor ID.
    return next((seq for seq, _, _ in candidates if seq == order), None)


class Audit:
    """Collect small run-wide counts while trip and visit records stay in their batch."""

    def __init__(self) -> None:
        """Start an audit for one run."""
        self.active_pairs = 0
        self.flags: Counter[str] = Counter()
        self.visit_flags: Counter[str] = Counter()
        self.daily: list[tuple] = []
        self.service: list[tuple] = []
        self.checks: list[pd.DataFrame] = []
        self.routes: list[pd.DataFrame] = []
        self.visit_routes: set[str] = set()
        self.scheduled_routes: set[str] = set()
        self.visit_plan: list[tuple] = []
        self.visit_counts: Counter[tuple] = Counter()
        self.visit_input: Counter[tuple] = Counter()
        self.actual_visit_dates: set[str] = set()
        self.runtime_dates: set[str] = set()
        self.outside_feed: set[str] = set()
        self.collection: dict[str, dict] = defaultdict(dict)
        self.quarantined: Counter[str] = Counter()
        self.intervals: Counter[str] = Counter()

    def plan_visits(self, day: str, signup: str, active: pd.DataFrame) -> None:
        """Use explicit GTFS calls, falling back to trips for routes without markers."""
        trips = Counter(active.route_id)
        calls: Counter[str] = Counter()
        for route, points in zip(active.route_id, active.points):
            calls[route] += len(points)
        for route in sorted(trips):
            basis = "timepoint_calls" if calls[route] else "trips_with_visits"
            self.visit_plan.append((day, route, signup, basis, calls[route] or trips[route]))

    def count_visits(self, visits: pd.DataFrame, tokens: pd.Series, links: dict | None) -> None:
        """Count each observed call once, even across vehicles on the same departure."""
        dates = ["service_date", "route_id"]
        data = visits[[*KEY, "route_id", "stop_id", "trip_stop_sequence"]].copy()
        data["token"] = tokens.loc[data.index]
        counts = (
            data.drop_duplicates([*dates, "token", "trip_stop_sequence"])
            .groupby(dates, as_index=False)
            .agg(events=("token", "size"), trips=("token", "nunique"))
        )
        for day, route, events, trips in counts.itertuples(index=False, name=None):
            self.visit_input[day, route] += events
            if links is None:
                # Visits alone cannot verify trip assignments. Compare input volumes.
                self.visit_counts[day, route, "timepoint_calls"] += events
                self.visit_counts[day, route, "trips_with_visits"] += trips
        if links is None:
            return

        stamps = pd.to_datetime(visits.schedule_departure_time, errors="coerce")
        data["clock"] = service_seconds(stamps - pd.to_datetime(data.service_date))
        # Keep only one day's worth of distinct scheduled calls in memory.
        fields = ["route_id", "trip_id_performed", "stop_id", "trip_stop_sequence", "clock"]
        for day, group in data.groupby("service_date", sort=False):
            seen = set()
            for route, performed, stop, order, clock in group[fields].itertuples(
                index=False, name=None
            ):
                link = links.get((day, route, performed))
                if not link:
                    continue
                trip, points, ordinary = link
                seq = match_timepoint(points, ordinary, stop, order, clock) if points else None
                if points and seq is None:
                    continue
                slot = (trip, seq)
                if slot not in seen:
                    seen.add(slot)
                    basis = "timepoint_calls" if points else "trips_with_visits"
                    self.visit_counts[day, route, basis] += 1

    def record_day(
        self, day: str, signup: str, active: pd.DataFrame, observed: pd.DataFrame, mapped: set[str]
    ) -> None:
        """Count each scheduled trip once, even if two vehicles reported it."""
        plan = Counter(active.route_id)
        records = Counter(observed.route_id)
        matched = active.loc[active.trip_id.isin(mapped)]
        hits = Counter(matched.route_id)
        self.scheduled_routes.update(plan)
        for route in sorted(plan.keys() | records.keys()):
            self.daily.append(
                (
                    day,
                    route,
                    plan[route],
                    records[route],
                    hits[route],
                    plan[route] - hits[route],
                    signup,
                )
            )
        by_service = Counter(matched.service_id)
        for sid, scheduled in Counter(active.service_id).items():
            self.service.append((day, signup, sid, scheduled, by_service[sid], bool(records)))


def reconcile(
    tr: pd.DataFrame,
    schedules: Iterator[tuple[str, str, pd.DataFrame]],
    dest: Path,
    summary: Audit,
    links: dict | None = None,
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
    signups = {}
    dates = audit.groupby("service_date").indices
    for day, signup, active in schedules:
        signups[day] = signup
        if links is not None:
            summary.plan_visits(day, signup, active)
        daily = audit.iloc[dates.get(day, [])]
        mapped: set[str] = set()
        # Missing dates still count against coverage but need no per-trip lookup.
        plans = active.groupby("route_id").indices if not daily.empty else {}
        for route, observed in daily.groupby("route_id"):
            plan = active.iloc[plans.get(route, [])]
            direct = dict(zip(plan.trip_id, plan.trip_id))
            tsde = {k: v for k, v in zip(plan.source_id, plan.trip_id) if k}
            by_key = {}
            details = {}
            for record in plan.itertuples():
                by_key.setdefault((record.start, record.finish), []).append(record.trip_id)
                details[record.trip_id] = record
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
                    mapped.add(str(chosen))
                    if links is not None:
                        slot = details[chosen]
                        links[day, route, item.trip_id_performed] = (
                            chosen,
                            slot.points,
                            slot.ordinary_stops,
                        )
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
        summary.record_day(day, signup, active, daily, mapped)
    if audit.empty:
        return out
    uncovered = sorted(day for day in set(audit.service_date) if not signups.get(day))
    if uncovered and any(signups.values()):
        logger.warning(
            "No active feed for %d dates (first %s). Scheduled IDs remain blank.",
            len(uncovered),
            uncovered[0],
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
    audit["signup"] = audit.service_date.map(signups)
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
    append_csv(audit, dest / "trip_match_audit.csv")
    summary.checks.append(checks)
    if checks.unmatched.sum():
        logger.warning(
            "%d unmatched trips. Enable SAVE_DIAGNOSTICS for the GTFS audit.",
            checks.unmatched.sum(),
        )
    if audit.shared_schedule_slot.any():
        logger.warning(
            "%d rows share scheduled slots. Check for vehicle changes or duplicates.",
            audit.shared_schedule_slot.sum(),
        )
    logger.info("Trip matching methods: %s", audit.method.value_counts().to_dict())
    return out


KEY = ["service_date", "trip_id_performed"]
MATCH = KEY + ["route_id", "vehicle_id"]
TP = [
    "Date",
    "Trip",
    "Route",
    "Timepoint ID",
    "Timepoint Order",
    "Scheduled Passing Time",
]
COLUMNS = {
    # The paired join needs Vehicle even if standalone runtime reports allow it to be absent.
    "runtime": [v for v in COLUMN_MAP.values() if v],
    "visits": [name for name in VISIT_COLUMN_MAP.values() if name],
}
EXCEL_SUFFIXES = {".xls", ".xlsx", ".xlsm", ".xlsb"}  # Reported, never read
TIME_FIELDS = {
    "Scheduled Passing Time",
    "Actual Time",
    "Departure Time",
    "Arrival Time",
    "Scheduled Start Time",
    "Scheduled Finish Time",
    "Actual Start Time",
    "Actual Finish Time",
}


def clean(value: str) -> str:
    """Allow case, spaces, underscores and punctuation variations in column names."""
    return re.sub("[^a-z0-9]", "", value.casefold())


def read_report(path: Path, runtime: bool = True, visits: bool = True) -> tuple[str, pd.DataFrame]:
    """Find a report header even after banner lines and preserve text IDs."""
    aliases = {clean(c): c for names in COLUMNS.values() for c in names}
    aliases.update({"triptype": "Trip Type", "timepointsequence": "Timepoint Order"})
    with path.open("rb") as f:
        probe = f.read(8192)
    if probe.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        try:
            probe.decode("utf-8-sig")
            encoding = "utf-8-sig"
        except UnicodeDecodeError:
            encoding = "cp1252"
    hint = clean(path.stem)
    kind = ""
    with path.open(encoding=encoding, errors="replace", newline="") as f:
        for offset, line in enumerate(f):
            if offset >= 40:
                break
            sep = max([",", "\t", ";"], key=line.count)
            fields = [clean(c) for c in next(csv.reader([line], delimiter=sep), [])]
            if {"tripid", "route", "triptype"} <= set(fields):
                kind = "runtime"
                break
            if {"trip", "date", "timepointid"} <= set(fields):
                kind = "visits"
                break
    if (kind == "runtime" and not runtime) or (kind == "visits" and not visits):
        return "disabled", pd.DataFrame()
    if not kind:
        if (runtime and "eventruntimeanalysis" in hint) or (visits and "stopvisitevents" in hint):
            raise ValueError("Report header not found. Export a detailed CLEVER CSV with headers.")
        return "ignored", pd.DataFrame()
    try:
        df = pd.read_csv(
            path,
            dtype=str,
            keep_default_na=False,
            skiprows=offset,
            sep=sep,
            encoding=encoding,
            index_col=False,
        )
    except UnicodeDecodeError:
        df = pd.read_csv(
            path,
            dtype=str,
            keep_default_na=False,
            skiprows=offset,
            sep=sep,
            encoding="cp1252",
            index_col=False,
        )
    df.columns = [aliases.get(clean(c), c) for c in df.columns]
    if df.columns.duplicated().any():
        raise ValueError("Duplicate header after normalization.")
    required = REQ_COLS if kind == "runtime" else TP + ["Vehicle"]
    missing = set(required) - set(df.columns)
    if missing:
        raise ValueError(f"Missing {kind} columns {sorted(missing)}")
    if kind == "visits" and not {"Arrival Time", "Departure Time", "Actual Time"} & set(df):
        raise ValueError("Stop Visit Events needs an actual, arrival or departure time column.")
    return kind, df[[name for name in COLUMNS[kind] if name in df]].copy()


def parse_times(col: pd.Series) -> pd.Series:
    """Normalize mixed US date/time formats for pandas 1.x and 2.x."""
    raw = col.astype("string").str.strip().str.replace(r"\s+", " ", regex=True)
    raw = raw.where(raw.str.contains(r"\d+[/\-]\d+[/\-]\d+", na=False))
    if int(pd.__version__.split(".")[0]) >= 2:
        parsed = pd.to_datetime(raw, errors="coerce", format="mixed")
    else:
        parsed = pd.to_datetime(raw, errors="coerce")
    lost = col.fillna("").astype(str).str.strip().ne("") & parsed.isna()
    if lost.any():
        logger.warning("Could not parse %d nonblank %s timestamps.", lost.sum(), col.name)
    return parsed


def date_ranges(days: set[str]) -> str:
    """List every missing date, compressing consecutive dates within each month."""
    ranges = []
    start = last = ""
    for day in sorted(days):
        if last and (day[:7] != last[:7] or int(day[-2:]) != int(last[-2:]) + 1):
            ranges.append(start if start == last else f"{start} through {last}")
            start = ""
        start = start or day
        last = day
    if last:
        ranges.append(start if start == last else f"{start} through {last}")
    return ", ".join(ranges)


class Reports:
    """Keep normalized rows together by service month, independent of source filenames."""

    def __init__(self, monthly_dir: Path | None) -> None:
        """Use temporary disk storage for monthly conversion."""
        self.monthly_dir = monthly_dir
        self.dates: dict[str, set[str]] = defaultdict(set)
        self.duplicates: Counter[str] = Counter()
        self.frames: dict[str, list[pd.DataFrame]] = defaultdict(list)
        self.files: dict[tuple[str, str], list[Path]] = defaultdict(list)
        self.sources: dict[tuple[str, str], list[str]] = defaultdict(list)

    def add(self, kind: str, frame: pd.DataFrame, dates: pd.Series, source: str) -> None:
        """Stage only dated, filtered rows. Keep optional columns specific to each source."""
        dates = dates.loc[frame.index]
        if dates.isna().any():
            logger.warning("Excluded %d undated %s rows.", dates.isna().sum(), kind)
            frame = frame.loc[dates.notna()]
            dates = dates.dropna()
        if frame.empty:
            return
        self.dates[kind].update(dates.unique())
        if self.monthly_dir is None:
            self.frames[kind].append(frame)
            self.sources[kind, ""].append(source)
            return
        for month, part in frame.groupby(dates.str[:7]):
            files = self.files[kind, str(month)]
            path = self.monthly_dir / f"{kind}_{month}_{len(files)}.csv"
            part.to_csv(path, index=False)
            files.append(path)
            self.sources[kind, str(month)].append(source)

    def read(self, month: str = "") -> dict[str, pd.DataFrame]:
        """Deduplicate across overlapping exports before building performed keys."""
        result = {}
        for kind in sorted(self.dates):
            frames = self.frames.pop(kind, [])
            for path in self.files.get((kind, month), []):
                frames.append(pd.read_csv(path, dtype="string", keep_default_na=False))
            if frames:
                # Keep the representative file for each variant without writing
                # repeated path strings into every monthly staging file.
                for frame, source in zip(frames, self.sources[kind, month]):
                    frame["_source_file"] = source
                union = pd.concat(frames, ignore_index=True)
                fields = [c for c in union if c != "_source_file"]
                result[kind] = union.drop_duplicates(fields).reset_index(drop=True)
                removed = len(union) - len(result[kind])
                self.duplicates[kind] += removed
                logger.log(
                    logging.WARNING if removed else logging.INFO,
                    "%s: %d file%s, %d duplicate source row%s removed.",
                    kind,
                    len(frames),
                    "" if len(frames) == 1 else "s",
                    removed,
                    "" if removed == 1 else "s",
                )
        return result


def load(
    folder: Path,
    dest: Path,
    routes: list[str],
    start: str = "",
    end: str = "",
    *,
    split_folders: bool = False,
    runtime: bool = True,
    visits: bool = True,
    same_day_clocks: bool = False,
    drop_operator: bool = DROP_OPERATOR,
    monthly_dir: Path | None = None,
    exclusions: RouteExclusions | None = None,
) -> Reports:
    """Scan all input files once, optionally staging batches in a private directory."""
    data = Reports(monthly_dir)
    operator = COLUMN_MAP["operator"]
    audit = []
    errors = []
    if not folder.is_dir():
        raise ValueError(f"Cannot open CLEVER folder {folder}. Check INPUT_DIR.")
    roots = [folder]
    if split_folders:
        roots = [
            folder / part
            for part, enabled in (("runtime", runtime), ("stop_events", visits))
            if enabled
        ]
    for root in roots:
        if not root.is_dir():
            raise ValueError(f"Missing CLEVER input directory {root}.")
    found = sorted(
        (
            p
            for root in roots
            for p in root.rglob("*")
            if p.is_file() and not p.name.startswith(("~$", "."))
        ),
        key=lambda p: str(p).casefold(),
    )
    files = [p for p in found if p.suffix.lower() == ".csv"]
    logger.info("Found %d CLEVER CSV files.", len(files))
    workbooks = [str(p.relative_to(folder)) for p in found if p.suffix.lower() in EXCEL_SUFFIXES]
    if workbooks:
        more = f" and {len(workbooks) - 5} more" if len(workbooks) > 5 else ""
        logger.warning(
            "Skipped %d Excel file(s). Only .csv is read, so export them as CSV to include "
            "their data: %s%s",
            len(workbooks),
            ", ".join(workbooks[:5]),
            more,
        )
    for path in files:
        item = {
            "file": str(path.relative_to(folder)),
            "report": "error",
            "rows": 0,
            "non_revenue_rows": 0,
            "route_rows": 0,
            "issue": "",
        }
        audit.append(item)
        try:
            kind, df = read_report(path, runtime, visits)
            if drop_operator and kind == "runtime" and operator:
                df = df.drop(columns=operator, errors="ignore")
            item.update(report=kind, rows=len(df))
            if kind == "disabled":
                continue
            if kind == "ignored":
                logger.warning("Ignored unrecognized CSV %s", item["file"])
                continue
            df = df.loc[df["Route"].str.strip().ne("")].copy()
            item["nonblank_route_rows"] = len(df)
            for col in df:
                df[col] = df[col].astype("string").str.strip()
            # The label precedes the spaced dash in the CLEVER display name.
            route = parse_route_id_from_route_text(df["Route"])
            df["Route"] = route.str.replace(r"\s+", "", regex=True)
            if exclusions:
                field = "runtime_rows" if kind == "runtime" else "visit_rows"
                excluded = exclusions.mask(df.Route, field)
                item["non_revenue_rows"] = int(excluded.sum())
                df = df.loc[~excluded].copy()
            if routes:
                df = df[df.Route.isin(routes)].copy()
            item["route_rows"] = len(df)
            if df.empty:
                continue
            df["Vehicle"] = normalize_vehicle_id(df["Vehicle"])
            if kind == "runtime":
                df["TripID"] = df["TripID"].str.replace(r"\.0$", "", regex=True)
                is_revenue = df["Trip Type"].str.casefold().isin(["revenue", "in service"])
                df.loc[is_revenue, "Trip Type"] = "Revenue"
                df = df.loc[is_revenue].copy()
                bad = df["TripID"].fillna("").eq("")
                if bad.any():
                    logger.warning(
                        "Excluded %d missing runtime trip IDs in %s",
                        int(bad.sum()),
                        path.name,
                    )
                df = df.loc[~bad].copy()
            else:
                df["Date"] = parse_times(df["Date"]).dt.strftime("%m/%d/%Y")
                df["Trip"] = df["Trip"].str.replace(r"\.0$", "", regex=True)
                bare = df["Trip"].str.fullmatch(r"[A-Za-z0-9_-]+", na=False)
                df.loc[bare, "Trip"] = "ID " + df.loc[bare, "Trip"]
                if "Variation" in df:
                    n = pd.to_numeric(df["Variation"], errors="coerce")
                    df["Variation"] = n.where(n.mod(1).eq(0))
            if kind == "runtime":
                first = parse_times(df["Scheduled Start Time"])
                first = first.fillna(parse_times(df["Actual Start Time"]))
                dates = service_date_from_start(first, SERVICE_DAY_START_HOUR)
            else:
                dates = pd.to_datetime(df["Date"], format="%m/%d/%Y", errors="coerce").dt.strftime(
                    "%Y-%m-%d"
                )
            item["undated"] = int(dates.isna().sum())
            item["first_date"] = dates.dropna().min() if dates.notna().any() else ""
            item["last_date"] = dates.dropna().max() if dates.notna().any() else ""
            if start or end:
                df = df.loc[
                    dates.fillna("").between(start or "0001-01-01", end or "9999-12-31")
                ].copy()
            item["in_window"] = len(df)
            item["vehicle_blank_in_window"] = int(df.Vehicle.isna().sum())
            if item["vehicle_blank_in_window"]:
                logger.warning(
                    "Excluded %d rows missing vehicle in %s.",
                    item["vehicle_blank_in_window"],
                    item["file"],
                )
                rejected = df.loc[df.Vehicle.isna()].copy()
                rejected.insert(0, "source_file", item["file"])
                rejected.insert(1, "reason", "missing_vehicle")
                rejected.insert(2, "service_date", dates.loc[rejected.index])
                reject_path = dest / f"rejected_{kind}.csv"
                fields = [
                    "source_file",
                    "reason",
                    "service_date",
                    *[c for c in COLUMNS[kind] if c != operator],
                ]
                rejected.reindex(columns=fields).to_csv(
                    reject_path, mode="a", header=not reject_path.exists(), index=False
                )
                df = df.loc[df.Vehicle.notna()].copy()
            if df.empty:
                continue
            for col in TIME_FIELDS.intersection(df.columns):
                values = df[col]
                item[clean(col) + "_supplied"] = int(values.fillna("").ne("").sum())
                if same_day_clocks and kind == "visits":
                    clock = values.str.fullmatch(
                        r"(?i)\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?", na=False
                    )
                    values = values.mask(clock, df["Date"] + " " + values)
                parsed = parse_times(values)
                item[clean(col) + "_parsed"] = int(parsed.notna().sum())
                df[col] = parsed.dt.strftime("%Y-%m-%d %H:%M:%S")
            data.add(kind, df, dates, str(item["file"]))
        except (OSError, ValueError, csv.Error, TypeError) as err:
            item["issue"] = str(err)
            errors.append(f"{item['file']} - {err}")
    pd.DataFrame(
        audit,
        columns=[
            "file",
            "report",
            "rows",
            "nonblank_route_rows",
            "non_revenue_rows",
            "route_rows",
            "undated",
            "first_date",
            "last_date",
            "in_window",
            "vehicle_blank_in_window",
            *[
                clean(c) + suffix
                for c in sorted(TIME_FIELDS)
                for suffix in ("_supplied", "_parsed")
            ],
            "issue",
        ],
    ).to_csv(dest / "source_files.csv", index=False)
    if errors:
        raise ValueError("\n".join(errors))
    if runtime and "runtime" not in data.dates:
        raise ValueError("No runtime trips in range. Check routes and dates.")
    if not data.dates:
        raise ValueError("No Stop Visit Events in range. Check headers, dates and routes.")
    return data


def separate_intervals(variants: pd.DataFrame) -> str | None:
    """Recognize disjoint actual periods for one otherwise identical scheduled trip."""
    start = variants.schedule_trip_start.iloc[0]
    end = variants.schedule_trip_end.iloc[0]
    if pd.isna(start) or pd.isna(end) or start >= end:
        return None
    # All four timestamps are normalized ISO strings with the full calendar date.
    starts = variants.actual_trip_start
    ends = variants.actual_trip_end
    if starts.isna().any() or ends.isna().any() or not starts.lt(ends).all():
        return None
    if any(finish > following for finish, following in zip(ends, starts.iloc[1:])):
        return None
    in_window = starts.lt(end) & ends.gt(start)
    if in_window.sum() == 1 and ends.iloc[:-1].le(start).all():
        return "single_interval_in_schedule"
    if in_window.all():
        return "multiple_intervals_in_schedule"
    return None


def resolve_overlaps(
    frame: pd.DataFrame,
    source: pd.DataFrame,
    label: str,
    dest: Path,
    args: argparse.Namespace,
    summary: Audit,
) -> pd.DataFrame:
    """Resolve repeated observations before matching trips or counting timepoints."""
    keys = KEY if label == "trips" else [*KEY, "trip_stop_sequence"]
    repeated = frame.duplicated(keys, keep=False)
    if not repeated.any():
        return frame

    keep = ~repeated
    conflicts = []
    intervals = []
    ambiguous = []
    fields = set()
    candidates = frame.loc[repeated].drop_duplicates()
    collapsed = int(repeated.sum()) - len(candidates)
    disputed = candidates.duplicated(keys, keep=False)
    keep.loc[candidates.index[~disputed]] = True
    for _, variants in candidates.loc[disputed].groupby(keys, sort=False, dropna=False):
        # One row must contain every supplied value. Never splice together
        # different observations or prefer a file based on name or scan order.
        present = variants.notna()
        complete = present.loc[:, present.any()].all(axis=1)
        if complete.any() and variants.nunique().le(1).all():
            keep.loc[complete[complete].index[0]] = True
            collapsed += len(variants) - 1
            continue
        distinct = variants.nunique(dropna=False)
        changed = distinct.index[distinct.gt(1)].tolist()
        if label == "trips" and set(changed) == {"actual_trip_start", "actual_trip_end"}:
            periods = variants.sort_values("actual_trip_start")
            reason = separate_intervals(periods)
            if reason:
                # Keep one departure for GTFS matching and the visit join. If
                # several periods overlap service, avoid manufacturing a duration.
                idx = periods.index[-1]
                keep.loc[idx] = True
                intervals.append(periods.assign(resolution=reason))
                summary.intervals[reason] += 1
                if reason == "multiple_intervals_in_schedule":
                    ambiguous.append(idx)
                continue
        fields.update(changed)
        conflicts.append(variants.assign(differing_fields=", ".join(changed)))

    if collapsed:
        logger.info("Removed %d equivalent or less complete %s records.", collapsed, label)
    if intervals:
        audit = pd.concat(intervals).rename(columns={"trip_id_scheduled": "clever_trip_id"})
        audit.insert(0, "source_file", source.loc[audit.index, "_source_file"])
        append_csv(audit, dest / "runtime_intervals.csv")
        logger.warning(
            "Retained %d trips with separate actual intervals. Kept the only period "
            "overlapping scheduled service for %d and left ambiguous raw times blank for %d. %s",
            len(intervals),
            len(intervals) - len(ambiguous),
            len(ambiguous),
            "See runtime_intervals.csv." if args.diagnostics else "Enable diagnostics for details.",
        )
    if conflicts:
        rows = pd.concat(conflicts)
        rows.insert(0, "source_file", source.loc[rows.index, "_source_file"])
        if label == "trips":
            # At this stage the column still holds the original CLEVER token.
            rows = rows.rename(columns={"trip_id_scheduled": "clever_trip_id"})
        else:
            rows.insert(1, "clever_trip_id", split_trip_token(source.loc[rows.index, "Trip"]))
        path = dest / f"{label}_conflicts.csv"
        append_csv(rows, path)
        detail = (
            f"{label}: {len(rows)} conflicting rows for {len(conflicts)} keys. "
            f"Differing fields: {', '.join(sorted(fields))}."
        )
        if args.diagnostics:
            detail += f" See {path.name}."
        if args.conflict_policy == "error":
            raise ValueError(detail + " Use --conflict-policy quarantine to exclude disputed keys.")
        logger.warning("Quarantined %s", detail)
        summary.quarantined[label] += len(conflicts)
    result = frame.loc[keep].copy()
    if ambiguous:
        result.loc[ambiguous, ["actual_trip_start", "actual_trip_end"]] = pd.NA
    return result


def apply_planning_times(trips: pd.DataFrame, visits: pd.DataFrame) -> pd.DataFrame:
    """Use scheduled terminal events for the planning clock, retaining both original stamps.

    Trips and visits must already be matched and deduplicated. Match full scheduled
    datetimes as well as sequence so a truncated visit list cannot silently shorten
    a trip. A single validated endpoint can still be useful for OTP or a turnaround.
    """
    if "raw_actual_trip_start" in trips or "raw_actual_trip_end" in trips:
        raise ValueError("Use the original trip records when applying planning times.")
    keys = [*KEY, "vehicle_id"]
    out = trips.copy().reset_index(drop=True)
    seq = pd.to_numeric(visits.scheduled_stop_sequence, errors="raise")
    last = seq.groupby([visits[k] for k in keys]).transform("max")
    served = visits.schedule_relationship.fillna("").str.lower().ne("skipped")
    for side, event, endpoint in [
        ("start", "departure", seq.eq(1)),
        ("end", "arrival", seq.eq(last) & seq.gt(1)),
    ]:
        stamp = f"actual_trip_{side}"
        actual = f"actual_{event}_time"
        scheduled = f"schedule_{event}_time"
        origin = f"{event}_time_source"
        match = f"schedule_trip_{side}"
        out[f"raw_{stamp}"] = out[stamp]
        # A duplicated scheduled time at multiple stops is not a unique terminal match.
        ambiguous = visits.duplicated([*keys, scheduled], keep=False)
        candidates = visits.loc[
            served & endpoint & ~ambiguous & visits[scheduled].notna(),
            [*keys, scheduled, actual, origin],
        ].rename(columns={scheduled: match})
        linked = out[[*keys, match]].merge(
            candidates, on=[*keys, match], how="left", validate="one_to_one"
        )
        source = linked[origin].fillna("no_terminal").astype("string")
        verified = source.eq(f"{event}_time")
        out[stamp] = linked[actual].astype("string").where(verified)
        out[f"{stamp}_source"] = source

    duration = (
        pd.to_datetime(out.actual_trip_end) - pd.to_datetime(out.actual_trip_start)
    ).dt.total_seconds() / 60
    invalid = duration.le(0)
    if invalid.any():
        out.loc[invalid, ["actual_trip_start", "actual_trip_end"]] = pd.NA
        out.loc[invalid, ["actual_trip_start_source", "actual_trip_end_source"]] = "invalid_order"
    out["planning_runtime_min"] = duration.where(duration.gt(0))
    status = pd.Series("complete", index=out.index, dtype="string")
    status.loc[out.actual_trip_start.isna()] = "missing_departure"
    status.loc[out.actual_trip_end.isna()] = "missing_arrival"
    status.loc[out.actual_trip_start.isna() & out.actual_trip_end.isna()] = "missing_both"
    status.loc[invalid] = "invalid_order"
    out["trip_timing_status"] = status
    logger.info("Planning trip coverage: %s", status.value_counts().to_dict())
    return out


def runtime_summary(df: pd.DataFrame, dest: Path) -> None:
    """Summarize paired nonnegative trip lengths even without Stop Visit Events."""
    detail = df[KEY + ["route_id"]].copy()
    for kind in ("schedule", "actual"):
        start = pd.to_datetime(df[kind + "_trip_start"], errors="coerce")
        end = pd.to_datetime(df[kind + "_trip_end"], errors="coerce")
        minutes = (end - start).dt.total_seconds() / 60
        detail[kind] = minutes.where(minutes >= 0)
    detail["paired"] = detail["actual"].notna() & detail["schedule"].notna()
    for kind in ("schedule", "actual"):
        detail[kind] = detail[kind].where(detail["paired"])
    table = detail.groupby(["service_date", "route_id"], as_index=False).agg(
        revenue_records=("trip_id_performed", "size"),
        paired_trips=("paired", "sum"),
        mean_scheduled_minutes=("schedule", "mean"),
        mean_actual_minutes=("actual", "mean"),
    )
    table["mean_difference_minutes"] = table.mean_actual_minutes - table.mean_scheduled_minutes
    append_csv(table.round(2), dest / "runtime_by_date.csv")


def append_csv(table: pd.DataFrame, path: Path) -> None:
    """Append one batch to a run-wide diagnostic in the fresh staging directory."""
    table.to_csv(path, mode="a", header=not path.exists(), index=False)


def parquet_compression() -> str | None:
    """Test actual writes because packaged PyArrow builds can omit codecs."""
    from io import BytesIO

    sample = pd.DataFrame({"probe": [1, 2]})
    for codec in ("zstd", "snappy", "gzip", None):
        try:
            sample.to_parquet(BytesIO(), engine="pyarrow", index=False, compression=codec)
        except ImportError as exc:
            raise ValueError("Install pyarrow for Parquet or select --csv --no-parquet.") from exc
        except (NotImplementedError, ValueError, OSError) as exc:
            if codec is None or not any(
                word in str(exc).lower() for word in ("codec", "compression", codec)
            ):
                raise
            logger.info("Skipping unavailable Parquet codec %s.", codec)
            continue
        logger.info("Parquet compression selected: %s", codec or "uncompressed")
        return codec


def convert_batch(
    args: argparse.Namespace,
    dest: Path,
    raw: dict[str, pd.DataFrame],
    schedules: Iterator[tuple[str, str, pd.DataFrame]],
    summary: Audit,
    paired: bool,
) -> dict[str, pd.DataFrame]:
    """Convert one service month or the whole range with the same matching rules."""
    tables: dict[str, pd.DataFrame] = {}
    tr = pd.DataFrame(columns=TIDES_COLS)
    sv = pd.DataFrame(columns=VISIT_TIDES_COLS)
    links: dict | None = {} if args.trips_performed and args.gtfs and args.stop_visits else None
    if args.trips_performed:
        if "runtime" in raw:
            tr = convert_to_tides(raw["runtime"])
            tr = resolve_overlaps(tr, raw["runtime"], "trips", dest, args, summary)
        if args.gtfs:
            tr = reconcile(tr, schedules, dest, summary, links)
            tr["trip_id_scheduled"] = tr.trip_id_scheduled.replace("", pd.NA)
        else:
            # CLEVER TripID contributes to the performed key but is not a verified GTFS ID.
            tr["trip_id_scheduled"] = pd.Series(pd.NA, index=tr.index, dtype="string")

    if "visits" in raw:
        source = raw["visits"]
        planning = args.planning_times and args.trips_performed
        sv = visit_convert_to_tides(source, include_sources=planning)
        sv["route_id"] = source.loc[sv.index, "Route"]
        tokens = split_trip_token(source.loc[sv.index, "Trip"])
        invalid = (
            sv[KEY + ["trip_stop_sequence"]].isna().any(axis=1)
            | sv.stop_id.fillna("").eq("")
            | tokens.fillna("").eq("")
        )
        if invalid.any():
            logger.warning("Excluded %d visits with missing keys.", invalid.sum())
            sv = sv.loc[~invalid].copy()
        sv = resolve_overlaps(sv, source, "visits", dest, args, summary)
        actual = sv.actual_arrival_time.notna() | sv.actual_departure_time.notna()
        summary.actual_visit_dates.update(sv.loc[actual, "service_date"].unique())
        if args.gtfs and actual.any():
            summary.count_visits(sv.loc[actual], tokens, links)
        if args.trips_performed:
            matched = pd.MultiIndex.from_frame(sv[MATCH]).isin(pd.MultiIndex.from_frame(tr[MATCH]))
            if not matched.all():
                rejected = sv.loc[~matched].copy()
                logger.warning(
                    "Excluded %d visits without matching runtime records.", len(rejected)
                )
                rejected.insert(0, "source_file", source.loc[rejected.index, "_source_file"])
                append_csv(rejected, dest / "unmatched_visits.csv")
                sv = sv.loc[matched].copy()
            patterns = sv[KEY + ["pattern_id"]].drop_duplicates()
            patterns = patterns.loc[~patterns.duplicated(KEY, keep=False)]
            tr = tr.drop(columns="pattern_id").merge(
                patterns, on=KEY, how="left", validate="one_to_one"
            )[TIDES_COLS]
        if not sv.empty:
            tables["stop_visits"] = sv
            summary.visit_routes.update(sv.route_id)
    if not args.trips_performed and args.gtfs:
        # Visit clocks alone cannot identify scheduled departures.
        pairs = set(zip(sv.service_date, sv.route_id)) if not sv.empty else set()
        for day, signup, plan in schedules:
            summary.plan_visits(day, signup, plan)
            routes = set(plan.route_id)
            summary.scheduled_routes.update(routes)
            for route in routes:
                if (day, route) in pairs:
                    summary.active_pairs += 1
                    pairs.remove((day, route))
        if pairs:
            logger.warning("Retained %d route/date pairs without GTFS service.", len(pairs))
    if not tr.empty:
        summary.runtime_dates.update(tr.service_date.unique())
        if args.planning_times and paired:
            if sv.empty:
                # Keep the paired schema and leave unverified planning clocks blank.
                sv = sv.assign(arrival_time_source="", departure_time_source="")
            tr = apply_planning_times(tr, sv)
        runtime_summary(tr, dest)
        summary.routes.append(coverage(tr, sv, dest))
        tables["trips_performed"] = tr
    return tables


def write_part(
    args: argparse.Namespace, dest: Path, name: str, frame: pd.DataFrame, codec: str | None
) -> None:
    """Write a nonempty TIDES table, excluding the temporary visit route key."""
    if frame.empty:
        raise ValueError(f"Empty output for {name}. Check the selected dates and routes.")
    if name.startswith("stop_visits"):
        frame = frame.drop(columns="route_id")
    if args.csv:
        frame.to_csv(dest / f"{name}.csv", index=False)
    if args.parquet:
        import pyarrow.parquet as pq

        path = dest / f"{name}.parquet"
        frame.to_parquet(path, engine="pyarrow", index=False, compression=codec)
        if pq.read_metadata(path).num_rows != len(frame):
            raise OSError(f"Row count mismatch for {name}")


def write_table(
    args: argparse.Namespace,
    dest: Path,
    table: str,
    frame: pd.DataFrame,
    month: str,
    codec: str | None,
) -> set[str]:
    """Return the service months or original route IDs actually written for this table."""
    if args.output_grouping != "route":
        write_part(args, dest, f"{table}_{month}" if month else table, frame, codec)
        return {month}
    if frame.route_id.isna().any() or frame.route_id.eq("").any():
        raise ValueError(f"Cannot split {table} with missing route IDs.")
    filenames: set[str] = set()
    written = set()
    for route, part in frame.groupby("route_id"):
        # Escape separators and reject case collisions on Windows.
        suffix = quote(str(route), safe="")
        name = f"{table}_route_{suffix}"
        if name.casefold() in filenames:
            raise ValueError(f"Conflicting output filenames for route {route}.")
        filenames.add(name.casefold())
        write_part(args, dest, name, part, codec)
        written.add(str(route))
    return written


def convert(args: argparse.Namespace, dest: Path) -> tuple[str, list[str]]:
    """Stage TIDES and diagnostics separately from the original CLEVER reports."""
    exclusions = RouteExclusions(args.non_revenue_routes) if args.non_revenue_routes else None
    if exclusions:
        logger.info("Non-revenue route rules: %s", ", ".join(args.non_revenue_routes))
        if args.routes:
            args.routes = [r for r in args.routes if not exclusions.matches(r)]
            if not args.routes:
                raise ValueError("All requested routes were excluded by the non-revenue list.")
    if not args.gtfs:
        logger.warning(
            "No GTFS feed supplied. Skipping schedule checks. Scheduled trip IDs will be blank."
        )
    codec = parquet_compression() if args.parquet else None
    monthly = args.output_grouping == "month"
    summary = Audit()
    written: dict[str, set[str]] = defaultdict(set)
    totals: Counter[str] = Counter()
    expected: set[str] = set()
    with TemporaryDirectory(dir=dest) as temp:
        reports = load(
            args.folder,
            dest,
            args.routes,
            args.start,
            args.end,
            split_folders=args.split_folders,
            same_day_clocks=args.same_day_clocks,
            drop_operator=args.drop_operator,
            runtime=args.trips_performed,
            visits=args.stop_visits,
            monthly_dir=Path(temp) if monthly else None,
            exclusions=exclusions,
        )
        observed = set().union(*reports.dates.values())
        first = args.start or min(observed)
        last = args.end or max(observed)
        if not args.start:
            logger.info(
                "Inferred %s through %s. Use --start and --end to include missing outer dates.",
                first,
                last,
            )
        days = set(pd.date_range(first, last).strftime("%Y-%m-%d"))
        for kind, enabled in (("runtime", args.trips_performed), ("visits", args.stop_visits)):
            if not enabled:
                continue
            missing = days - reports.dates.get(kind, set())
            if missing:
                logger.warning(
                    "CLEVER input gaps for %s before schedule checks. No retained rows on "
                    "%d calendar dates (may include days without service): %s",
                    kind,
                    len(missing),
                    date_ranges(missing),
                )
        schedules = (
            active_schedules(
                args.gtfs, days, set(args.routes), args.crosswalk, exclusions, summary.outside_feed
            )
            if args.gtfs
            else ((day, "", pd.DataFrame()) for day in sorted(days))
        )
        paired = args.trips_performed and "visits" in reports.dates
        for month, batch in groupby(schedules, key=lambda row: row[0][:7] if monthly else ""):
            if monthly:
                expected.add(month)
                logger.info("Converting service month %s", month)
            tables = convert_batch(args, dest, reports.read(month), batch, summary, paired)
            for table, frame in tables.items():
                totals[table] += len(frame)
                written[table].update(write_table(args, dest, table, frame, month, codec))
                del frame
            del tables

    excluded_detail = exclusions.report(dest) if exclusions else ""
    untimed = reports.dates.get("visits", set()) - summary.actual_visit_dates
    if untimed:
        logger.warning(
            "CLEVER visits with no usable actual arrivals or departures on: %s",
            date_ranges(untimed),
        )
    if summary.visit_plan:
        visit_reports(summary, args, dest)
    if args.gtfs and args.trips_performed:
        schedule_reports(summary, args, dest)
    if args.diagnostics:
        write_checklist(summary, days, args, dest)
    if args.trips_performed:
        if not summary.routes:
            raise ValueError("No usable runtime trips. Check dated start times and TripID.")
        finish_coverage(summary, args, dest)
    elif args.gtfs and not summary.active_pairs:
        raise ValueError("No visit route/date pairs have active GTFS service.")
    if "visits" in reports.dates and not totals["stop_visits"]:
        raise ValueError("No usable visits. Check trip tokens, vehicles, routes and service dates.")
    if args.output_grouping == "route":
        expected = set(args.routes) | summary.scheduled_routes | set().union(*written.values())
    empty = []
    for table, groups in written.items():
        logger.info("%s: %d output groups.", table, len(groups))
        for key in sorted(expected - groups):
            empty.append(f"{table} for {args.output_grouping} {key}")
    detail = ", ".join(f"{name} {n:,} rows" for name, n in totals.items())
    detail += ". Duplicate source rows removed " + ", ".join(
        f"{kind} {count:,}" for kind, count in sorted(reports.duplicates.items())
    )
    if summary.intervals:
        detail += ". Trips with separate intervals " + ", ".join(
            f"{reason} {n:,}" for reason, n in sorted(summary.intervals.items())
        )
    if summary.quarantined:
        detail += ". Quarantined conflicting keys " + ", ".join(
            f"{label} {n:,}" for label, n in sorted(summary.quarantined.items())
        )
    if summary.flags:
        detail += ". GTFS route-days " + ", ".join(
            f"{flag} {n:,}" for flag, n in sorted(summary.flags.items())
        )
    if summary.visit_flags:
        detail += ". GTFS timepoint route-days " + ", ".join(
            f"{flag} {n:,}" for flag, n in sorted(summary.visit_flags.items())
        )
    if not args.gtfs:
        detail += ". GTFS checks skipped"
    return detail + excluded_detail, empty


def coverage(tr: pd.DataFrame, sv: pd.DataFrame, dest: Path) -> pd.DataFrame:
    """Count distinct trips with at least one visit and retain daily diagnostics."""
    covered = tr.merge(sv[KEY].drop_duplicates().assign(has_visits=True), how="left", on=KEY)
    covered["has_visits"] = covered["has_visits"].eq(True)
    covered["gtfs_matches"] = covered.trip_id_scheduled.fillna("").ne("")
    covered["timepoint_trips_with_gtfs"] = covered.has_visits & covered.gtfs_matches
    daily = covered.groupby(["service_date", "route_id"], as_index=False).agg(
        revenue_records=("route_id", "size"), trips_with_timepoints=("has_visits", "sum")
    )
    append_csv(daily, dest / "coverage_by_date.csv")
    return covered.groupby("route_id").agg(
        revenue_records=("route_id", "size"),
        trips_with_timepoints=("has_visits", "sum"),
        gtfs_matches=("gtfs_matches", "sum"),
        timepoint_trips_with_gtfs=("timepoint_trips_with_gtfs", "sum"),
    )


def flag_coverage(rows: pd.DataFrame, hits: pd.Series, threshold: float) -> None:
    """Apply the threshold before rounding. Only scheduled service can be missing."""
    scheduled = rows.scheduled
    rows["coverage_pct"] = (100 * hits / scheduled.where(scheduled > 0)).round(2)
    rows["schedule_flag"] = "OK"
    rows.loc[100 * hits < threshold * scheduled, "schedule_flag"] = "LOW_COVERAGE"
    rows.loc[hits == 0, "schedule_flag"] = "NO_RECORDS"
    rows.loc[scheduled == 0, "schedule_flag"] = "NOT_SCHEDULED"


def coverage_warnings(
    rows: pd.DataFrame,
    field: str,
    report: str,
    args: argparse.Namespace,
    dest: Path,
    summary: Audit,
) -> None:
    """Flag both aggregate days and individual routes without mixing trips and calls."""
    flag_coverage(rows, rows[field], args.min_coverage)
    by_date = rows.groupby(["service_date", "basis"], as_index=False)[["scheduled", field]].sum()
    by_date = by_date.rename(columns={field: "observed"})
    by_date.insert(1, "report", report)
    by_date["comparison"] = "linked" if args.trips_performed else "volume"
    flag_coverage(by_date, by_date.observed, args.min_coverage)
    append_csv(by_date, dest / "daily_coverage.csv")
    if args.diagnostics:
        record_collection(summary, rows, by_date, report)

    labels = {
        "scheduled_trips": "matched trips",
        "timepoint_calls": "linked timepoint calls" if args.trips_performed else "timepoint events",
        "trips_with_visits": "trips with linked visits"
        if args.trips_performed
        else "trips with visits",
    }
    filename = "schedule_by_date.csv" if report == "runtime" else "timepoints_by_date.csv"
    for basis, days in by_date.groupby("basis"):
        label = labels[str(basis)]
        missing = set(days.loc[days.schedule_flag.eq("NO_RECORDS"), "service_date"])
        low = set(days.loc[days.schedule_flag.eq("LOW_COVERAGE"), "service_date"])
        if missing:
            logger.warning(
                "%s: No %s on %d GTFS service dates across all selected routes: %s",
                report,
                label,
                len(missing),
                date_ranges(missing),
            )
        if low:
            logger.warning(
                "%s: Low coverage for %s (below %g%%) on %d GTFS service dates: %s",
                report,
                label,
                args.min_coverage,
                len(low),
                date_ranges(low),
            )
    for flag, description in [
        ("NO_RECORDS", "0% coverage"),
        ("LOW_COVERAGE", f"positive coverage below {args.min_coverage:g}%"),
    ]:
        gaps = rows.loc[rows.schedule_flag.eq(flag)]
        if gaps.empty:
            continue
        examples = gaps.head(5) if args.diagnostics else gaps
        logger.warning(
            "%s: %d scheduled route-days with %s. %s%s",
            report,
            len(gaps),
            description,
            ", ".join(
                f"{r.service_date} route {r.route_id} ({getattr(r, field)}/{r.scheduled})"
                for r in examples.itertuples()
            ),
            f". See {filename}." if args.diagnostics else "",
        )


def record_collection(
    summary: Audit, rows: pd.DataFrame, by_date: pd.DataFrame, report: str
) -> None:
    """Use pre-match presence for collection and scheduled coverage for review."""
    field = "runtime_records" if report == "runtime" else "input_events"
    daily = {day: group for day, group in by_date.groupby("service_date")}
    for day, routes in rows.loc[rows.scheduled.gt(0)].groupby("service_date"):
        present = routes[field].gt(0)
        missing = sorted(routes.loc[~present, "route_id"])
        unmatched = sorted(routes.loc[present & routes.schedule_flag.eq("NO_RECORDS"), "route_id"])
        totals = daily[day]
        if not present.any():
            status = "MISSING"
        elif missing:
            status = "PARTIAL"
        elif unmatched or not totals.schedule_flag.eq("OK").all():
            status = "REVIEW"
        else:
            status = "OK"
        item = summary.collection[str(day)]
        item["scheduled_routes"] = len(routes)
        item[f"{report}_status"] = status
        item[f"{report}_routes_present"] = int(present.sum())
        item[f"{report}_missing_routes"] = " | ".join(missing)
        item[f"{report}_unmatched_routes"] = " | ".join(unmatched)
        # Trips with visits and individual calls have incompatible denominators.
        if len(totals) == 1:
            item[f"{report}_coverage_pct"] = totals.coverage_pct.iloc[0]
        if report == "visits":
            item["visits_basis"] = totals.basis.iloc[0] if len(totals) == 1 else "mixed"
            item["visits_comparison"] = totals.comparison.iloc[0]


def collection_action(item: dict) -> str:
    """Prioritize obtaining missing inputs, then reviewing coverage or linkage."""
    if item["schedule"] == "OUTSIDE_GTFS":
        return "Check GTFS dates"
    if item["schedule"] == "NOT_SCHEDULED":
        return "No scheduled service"
    obtain, review = [], []
    for report, label in (("runtime", "runtime"), ("visits", "stop events")):
        status = item[f"{report}_status"]
        if status in ("MISSING", "PARTIAL"):
            obtain.append(label)
        if status == "REVIEW" or item.get(f"{report}_unmatched_routes"):
            review.append(label)
    actions = []
    if obtain:
        verb = "Check for" if item["schedule"] == "NO_GTFS" else "Obtain"
        actions.append(f"{verb} " + ("both reports" if len(obtain) == 2 else obtain[0]))
    if review:
        actions.append("Review " + ("both reports" if len(review) == 2 else review[0]))
    if actions:
        return ". ".join(actions)
    return "Input present" if item["schedule"] == "NO_GTFS" else "Accept"


def write_checklist(summary: Audit, days: set[str], args: argparse.Namespace, dest: Path) -> None:
    """Emit one collection decision for each date, even without a usable schedule."""
    columns = [
        "service_date",
        "recommended_action",
        "runtime_status",
        "runtime_coverage_pct",
        "visits_status",
        "visits_coverage_pct",
        "scheduled_routes",
        "runtime_routes_present",
        "visits_routes_present",
        "runtime_missing_routes",
        "visits_missing_routes",
        "runtime_unmatched_routes",
        "visits_unmatched_routes",
        "schedule",
        "visits_basis",
        "visits_comparison",
    ]
    reports = [
        ("runtime", args.trips_performed, summary.runtime_dates),
        ("visits", args.stop_visits, summary.actual_visit_dates),
    ]
    checklist = []
    for day in sorted(days):
        item = summary.collection[day]
        item["service_date"] = day
        if not args.gtfs:
            item["schedule"] = "NO_GTFS"
        elif item.get("scheduled_routes"):
            item["schedule"] = "SCHEDULED"
        elif day in summary.outside_feed:
            item["schedule"] = "OUTSIDE_GTFS"
        else:
            item["schedule"] = "NOT_SCHEDULED"
            item["scheduled_routes"] = 0
        for report, enabled, dates in reports:
            key = f"{report}_status"
            if not enabled:
                item[key] = "DISABLED"
            elif item["schedule"] == "NOT_SCHEDULED":
                item[key] = "NOT_SCHEDULED"
            elif item["schedule"] != "SCHEDULED":
                item[key] = "PRESENT" if day in dates else "MISSING"
        item["recommended_action"] = collection_action(item)
        checklist.append(item)
    with (dest / "data_collection_checklist.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(checklist)
    logger.info(
        "Collection actions by date in data_collection_checklist.csv: %s",
        dict(Counter(row["recommended_action"] for row in checklist)),
    )


def visit_reports(summary: Audit, args: argparse.Namespace, dest: Path) -> None:
    """Report observed stops separately from runtime matches, including missing dates."""
    rows = pd.DataFrame(
        summary.visit_plan, columns=["service_date", "route_id", "signup", "basis", "scheduled"]
    )
    rows["input_events"] = [
        summary.visit_input[r.service_date, r.route_id] for r in rows.itertuples()
    ]
    rows["observed"] = [
        summary.visit_counts[r.service_date, r.route_id, r.basis] for r in rows.itertuples()
    ]
    rows["comparison"] = "linked" if args.trips_performed else "volume"
    if not args.trips_performed:
        logger.info("Visits alone compare event volumes without verifying individual GTFS trips.")
    if rows.basis.eq("trips_with_visits").any():
        logger.info(
            "For routes without explicit GTFS timepoints, comparing trips with at least "
            "one actual visit to scheduled trips."
        )
    coverage_warnings(rows, "observed", "visits", args, dest, summary)
    summary.visit_flags.update(rows.schedule_flag)
    rows.to_csv(dest / "timepoints_by_date.csv", index=False)


def schedule_reports(summary: Audit, args: argparse.Namespace, dest: Path) -> None:
    """Report all scheduled route-days, with compact warnings even on sparse exports."""
    daily = pd.DataFrame(
        summary.daily,
        columns=[
            "service_date",
            "route_id",
            "scheduled",
            "runtime_records",
            "distinct_matched_slots",
            "slots_without_match",
            "signup",
        ],
    )
    daily["basis"] = "scheduled_trips"
    coverage_warnings(daily, "distinct_matched_slots", "runtime", args, dest, summary)
    summary.flags.update(daily.schedule_flag)
    daily.drop(columns="basis").to_csv(dest / "schedule_by_date.csv", index=False)

    # One entry per date and service_id. Count shared dates once after manual grouping.
    services = pd.DataFrame(
        summary.service,
        columns=[
            "service_date",
            "signup",
            "service_id",
            "scheduled",
            "matched",
            "has_data",
        ],
    )
    if services.empty:
        return
    services["service_group"] = services.service_id.map(
        lambda sid: args.service_groups.get(sid, sid)
    )
    services["sample_scheduled"] = services.scheduled.where(services.has_data, 0)
    services["sample_date"] = services.service_date.where(services.has_data)
    report = services.groupby(["signup", "service_group"], as_index=False).agg(
        service_ids=("service_id", lambda ids: " | ".join(sorted(set(ids)))),
        scheduled_days=("service_date", "nunique"),
        days_with_data=("sample_date", "nunique"),
        scheduled=("scheduled", "sum"),
        matched=("matched", "sum"),
        scheduled_on_data_days=("sample_scheduled", "sum"),
    )
    report["coverage_pct"] = (100 * report.matched / report.scheduled).round(2)
    report["coverage_on_data_days_pct"] = (
        100
        * report.matched
        / report.scheduled_on_data_days.where(report.scheduled_on_data_days > 0)
    ).round(2)
    report.to_csv(dest / "coverage_by_service.csv", index=False)


def finish_coverage(summary: Audit, args: argparse.Namespace, dest: Path) -> None:
    """Apply match safeguards once across the whole reporting period."""
    counts = pd.concat(summary.routes).groupby(level=0).sum()
    routes = args.routes or sorted(set(counts.index) | summary.scheduled_routes)
    counts = counts.reindex(list(dict.fromkeys(routes)), fill_value=0)
    for route, row in counts.iterrows():
        if not row.revenue_records:
            logging.warning("No runtime trips for route %s.", route)
        elif route in summary.visit_routes and row.trips_with_timepoints < row.revenue_records:
            logging.info(
                "%s: %d of %d runtime trips have matched timepoints.",
                route,
                row.trips_with_timepoints,
                row.revenue_records,
            )
    counts["scope"] = [
        "OTP + runtime"
        if row.trips_with_timepoints
        else ("Runtime only" if row.revenue_records else "No runtime data")
        for row in counts.itertuples()
    ]
    if not args.gtfs:
        counts.drop(columns=["gtfs_matches", "timepoint_trips_with_gtfs"]).to_csv(
            dest / "route_coverage.csv"
        )
        return
    counts[
        [
            "revenue_records",
            "trips_with_timepoints",
            "scope",
            "gtfs_matches",
            "timepoint_trips_with_gtfs",
        ]
    ].to_csv(dest / "route_coverage.csv")
    checks = pd.concat(summary.checks).groupby(level=0).sum()
    checks.to_csv(dest / "trip_match_summary.csv")
    if counts.gtfs_matches.sum() == 0:
        raise ValueError(
            "Zero GTFS matches. Check trip_match_audit.csv and the feed dates before OTP."
        )
    if summary.visit_routes:
        missing = counts.loc[
            (counts.trips_with_timepoints > 0) & (counts.timepoint_trips_with_gtfs == 0)
        ]
        if not missing.empty:
            raise ValueError(
                f"No GTFS links for timepoints on {list(missing.index)}. See trip_match_audit.csv. "
                "Check route IDs and schedules. Use NON_REVENUE_ROUTES for internal routes."
            )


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


def build_arg_parser() -> argparse.ArgumentParser:
    """Mirror settings on the command line."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "For conflicting GTFS signups, pass --gtfs a CSV with signup,start_date,end_date,gtfs. "
            "Use non-overlapping inclusive YYYY-MM-DD windows and paths relative to the CSV. "
            "Example row: winter,2026-01-01,2026-03-31,feeds/winter.zip"
        ),
        allow_abbrev=False,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--folder", type=Path, default=INPUT_DIR, help="Raw CLEVER CSV folder")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR, help="New run directory")
    feeds = parser.add_mutually_exclusive_group()
    feeds.add_argument(
        "--gtfs",
        nargs="+",
        default=GTFS_PATH,
        help="Folder of GTFS ZIPs, one or more individual feeds, or a dated signup CSV",
    )
    feeds.add_argument(
        "--no-gtfs",
        dest="gtfs",
        action="store_const",
        const=None,
        help="Skip schedule checks even when GTFS_PATH is set",
    )
    parser.add_argument("--crosswalk", type=Path, default=CROSSWALK_PATH, help="Trip lookup CSV")
    parser.add_argument("--routes", nargs="+", default=ROUTES, help="Limit to these route IDs")
    exclusion = parser.add_mutually_exclusive_group()
    exclusion.add_argument(
        "--non-revenue-routes",
        nargs="+",
        default=NON_REVENUE_ROUTES,
        help="Exclude route IDs or prefixes ending in * from CLEVER and GTFS",
    )
    exclusion.add_argument(
        "--non-revenue-routes-file",
        type=Path,
        help="UTF-8 text file with one non-revenue route ID or prefix per line",
    )
    parser.add_argument("--start", default=START_DATE, help="First service date, YYYY-MM-DD")
    parser.add_argument("--end", default=END_DATE, help="Last service date, YYYY-MM-DD")
    parser.add_argument(
        "--conflict-policy",
        choices=("error", "quarantine"),
        default=CONFLICT_POLICY,
        help="Stop on disputed records or save all versions separately and continue",
    )
    grouping = parser.add_mutually_exclusive_group()
    grouping.add_argument(
        "--output-grouping",
        choices=("month", "single", "route"),
        default=OUTPUT_GROUPING,
        help="Write each table by service month, as one file or by route ID",
    )
    for option, value in [
        ("--by-month", "month"),
        ("--no-by-month", "single"),
        ("--by-route", "route"),
    ]:
        grouping.add_argument(
            option,
            dest="output_grouping",
            action="store_const",
            const=value,
            default=argparse.SUPPRESS,
            help=f"Alias for --output-grouping {value}",
        )
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=MIN_COVERAGE_PCT,
        help="Flag days and route-days below this percent of GTFS trips or timepoints",
    )
    parser.add_argument(
        "--service-group",
        action="append",
        metavar="ID=LABEL",
        help="Group GTFS service IDs manually, repeat for each ID. Replaces SERVICE_GROUPS",
    )
    parser.add_argument(
        "--split-folders",
        action=argparse.BooleanOptionalAction,
        default=SPLIT_FOLDERS,
        help="Scan only runtime/ and stop_events/ recursively",
    )
    parser.add_argument(
        "--same-day-clocks",
        action=argparse.BooleanOptionalAction,
        default=SAME_DAY_CLOCKS,
        help="Use Date for visit clocks on same-day service",
    )
    parser.add_argument(
        "--drop-operator",
        action=argparse.BooleanOptionalAction,
        default=DROP_OPERATOR,
        help="Discard driver IDs and leave operator_id blank",
    )
    for option, default, help_text in [
        ("planning-times", PLANNING_TIMES, "Use verified terminal times in paired exports"),
        ("trips-performed", EXPORT_TRIPS_PERFORMED, "Convert runtime reports"),
        ("stop-visits", EXPORT_STOP_VISITS, "Convert stop events"),
        ("csv", EXPORT_CSV, "Write CSV tables"),
        ("parquet", EXPORT_PARQUET, "Write Parquet tables"),
        ("diagnostics", SAVE_DIAGNOSTICS, "Save audits and rejected vehicle rows"),
        ("run-log", SAVE_RUN_LOG, "Write configuration sidecars"),
    ]:
        parser.add_argument(
            "--" + option, default=default, action=argparse.BooleanOptionalAction, help=help_text
        )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Convert one set of raw exports with the same performed keys in both tables."""
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    if not all((args.folder, args.output)):
        logging.error("Set --folder and --output before conversion.")
        return 2
    try:
        if not (args.csv or args.parquet) or not (args.trips_performed or args.stop_visits):
            raise ValueError("Select at least one TIDES table and one format.")
        if args.output_grouping not in ("month", "single", "route"):
            raise ValueError("Set OUTPUT_GROUPING to month, single or route.")
        if args.conflict_policy not in ("error", "quarantine"):
            raise ValueError("Set CONFLICT_POLICY to error or quarantine.")
        if args.conflict_policy == "quarantine" and not args.diagnostics:
            raise ValueError("Quarantine requires diagnostics to save all disputed versions.")
        if not 0 <= args.min_coverage <= 100:
            raise ValueError("Set --min-coverage between 0 and 100 percent.")
        args.service_groups = {}
        labels = args.service_group or [f"{k}={v}" for k, v in SERVICE_GROUPS.items()]
        for entry in labels:
            sid, _, label = entry.partition("=")
            if not sid.strip() or not label.strip() or sid.strip() in args.service_groups:
                raise ValueError("Use a unique service_id=label for each --service-group.")
            args.service_groups[sid.strip()] = label.strip()
        if args.non_revenue_routes_file is None and isinstance(
            args.non_revenue_routes, (Path, str)
        ):
            args.non_revenue_routes_file = Path(args.non_revenue_routes)
        args.non_revenue_routes = non_revenue_rules(
            args.non_revenue_routes_file or args.non_revenue_routes
        )
        args.gtfs = gtfs_input(args.gtfs)
        if args.crosswalk and not args.gtfs:
            raise ValueError("--crosswalk requires --gtfs.")
        if args.start or args.end:
            if (
                not args.start
                or not args.end
                or date.fromisoformat(args.start) > date.fromisoformat(args.end)
            ):
                raise ValueError("Supply both service dates in chronological order.")
        if args.folder.resolve() in (args.output.resolve(), *args.output.resolve().parents):
            raise ValueError("Choose an output folder outside the CLEVER input tree.")
        args.output.mkdir(exist_ok=True, parents=True)
        if any(p.name != "console.log" for p in args.output.iterdir()):
            raise ValueError("Choose a fresh output folder for each conversion.")
    except (OSError, ValueError) as err:
        logging.error("%s", err)
        return 2

    with TemporaryDirectory(dir=args.output.parent) as tmp:
        stage = Path(tmp)
        try:
            detail, empty = convert(args, stage)
            publish_tables = True
            status = int(bool(empty))
            logging.info("%s", detail)
            if empty:
                detail += ". No rows to write for " + ", ".join(empty)
                logging.error("No rows to write for %s. Check dates and routes.", ", ".join(empty))
        except Exception as err:
            publish_tables = False
            detail = str(err)
            logging.error("Conversion failed: %s", detail)
            status = 1
        try:
            if args.diagnostics:
                (stage / "conversion.json").write_text(
                    json.dumps({"detail": detail}, indent=2), encoding="utf-8"
                )
            for file in list(stage.iterdir()):
                table = file.stem.startswith(("stop_visits", "trips_performed"))
                if (table and publish_tables) or (not table and args.diagnostics):
                    file.rename(args.output / file.name)
        except OSError as err:
            logging.error("Cannot save results: %s", err)
            return 1
    if not args.run_log:
        return status
    try:
        source = Path(__file__).resolve() if "__file__" in globals() else None
        log = "\n".join(
            [
                datetime.now().astimezone().isoformat(),
                str(source),
                extract_config_block(source) if source else "Notebook settings",
                json.dumps(vars(args), default=str, indent=2),
                detail,
            ]
        )
        for dest in [*args.output.glob("*.csv"), *args.output.glob("*.parquet")]:
            dest.with_name(dest.stem + "_runlog.txt").write_text(log, encoding="utf-8")
    except (OSError, ValueError) as err:
        logging.error("Could not write conversion details: %s", err)
        if REQUIRE_RUN_LOG:
            return 1
    return status


if __name__ == "__main__":
    if "ipykernel" in sys.modules:
        exit_code = main()
    else:
        raise SystemExit(main())
