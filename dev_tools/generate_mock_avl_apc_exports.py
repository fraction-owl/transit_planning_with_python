"""Generate mock AVL/APC exports for Mock DC Transit.

Writes two workbooks in the layouts of vendor APC exports. The values are rolled up
from the mock TIDES tables (``tests/fixtures/tides/``, written by
``generate_mock_tides.py``), and the schedule side comes from the mock GTFS feed
those tables were drawn from, so each export agrees with both. Like a vendor export,
each covers one day type: the runs of SERVICE_ID's GTFS trips that are ``In service``
in ``trips_performed.csv`` and not Canceled (the observed runs).

The trip-statistics export (``STATISTICS_BY_ROUTE_AND_TRIP.XLSX``, the file
``load_factor_monitor.py`` reads) has one row per surveyed scheduled trip, each value
an average over the dates the trip was observed, in the vendor's 42 columns and order:

- Rows: each GTFS trip of SERVICE_ID with at least one observed run. ``TRIPS_COUNT``
  is the number of runs.
- Trip: ``ROUTE_NAME`` is the GTFS ``route_short_name`` (the key the stops ridership
  joiners match on) and ``ROUTE_NUMBER`` its leading digits. ``DIRECTION_NAME`` is
  the trip headsign in capitals. ``TRIP_NUMBER`` is the number ending the
  ``trip_id``. ``BLOCK`` is the route number times 100 plus the number ending the
  ``block_id``, and ``RUN`` is ``BLOCK`` times 10 plus 1. ``TRIP_START_TIME`` is the
  first scheduled departure, wrapped past midnight.
- Schedule: ``REVENUE_MILES`` is the trip's GTFS ``shape_dist_traveled`` span (feet),
  taken as a distance either way: the mock feed's direction-1 trips run against
  their shape, so their values fall from first stop to last.
  ``SCHEDULED_RUNNING_TIME`` is the first departure to the last arrival, in whole
  minutes, and ``REVENUE_HOURS`` the same in hours.
- Passengers: per run, boardings and alightings summed over the stop visits, the
  highest ``departure_load``, and each scheduled visit's ``departure_load`` times
  the distance to the next scheduled visit (passenger miles). Added stops have no
  scheduled position, so they add no distance. ``ALL_RECORDS_MAX_LOAD`` is the
  highest load over all runs. ``MAX_LOAD_P`` is ``MAX_LOAD`` over BUS_CAPACITY.
- Running time: ``ACTUAL_RUNNING_TIME`` is from ``actual_trip_start`` to
  ``actual_trip_end``, and ``DWELL_TIME`` the visits' dwell summed. Speeds are the
  revenue miles over the scheduled, actual and actual-minus-dwell hours.
- On-time performance: timepoint visits marked Scheduled, scored as in
  ``otp_runtime_from_tides.py``: actual minus scheduled departure (falling back to
  arrival), on time within [EARLY_MIN, LATE_MIN] minutes. ``TP_*`` are visits per
  run, and ``ONTIME`` is on-time visits over all scored visits.
- ``SERVICED`` is the share of visits, Skipped ones left out, with a boarding or
  alighting. ``WHEELCHAIRS``, ``KNEELS`` and ``BICYCLES`` count visits per run with
  a ramp or lift, kneel or bike rack deployed.
- Not modeled: ``SURVEY_DATE``, ``NSF`` and ``VEHICLE_COUNT`` are blank, as in the
  vendor export's trip rows. ``LOAD_DURATION``, ``LOAD_DURATION_ALT`` and
  ``TRAFFIC_PRIORITY`` are 0.

The ridership export (``RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX``, the
file ``data_request_by_stop_processor.py`` reads) has one row per route, direction,
stop and time period, in the vendor's 23 columns and order. Its rows are the Weekday
rows of ``ridership_from_tides.py``'s ``route_direction_stop`` level crossed with its
``time_period`` cut, run with TIME_PERIODS and the mock GTFS feed:

- Visits: the observed runs' stop visits, Skipped ones left out. Each falls in a time
  period by its clock time, the first of TIME_COLUMNS that is filled.
- Averages: ``BOARD_ALL``, ``ALIGHT_ALL`` and ``LOAD_ALL`` (``departure_load``) are sums
  over the row's visits divided by the service dates with any visit, rounded to 2
  places, as ``ridership_from_tides.py`` computes ``avg_daily_boardings``.
  ``WHEELCHAIR_ALL``, ``KNEEL_ALL`` and ``BICYCLE_ALL`` count the visits with a ramp or
  lift, kneel or bike rack deployed, the same way. ``MAX_LOAD_ALL`` is the largest
  part of ``LOAD_ALL`` from one scheduled trip. ``AVG_SERVICED`` is the share of the
  visits with a boarding or alighting.
- Trips: ``TRIPS_ALL`` counts the scheduled trips behind the row (its rows in the
  ``trip_stop`` level), ``TRIPS_GROSS`` the runs (``trips_observed``), and
  ``VEHICLE_SEATS_ALL`` is ``TRIPS_ALL`` times BUS_CAPACITY.
- Route and stop: ``ROUTE_NUMBER``, ``DIRECTION_NAME`` and ``DIRECTION_NAME_ALT`` as
  above; ``ROUTE_NAME`` is the ``route_short_name`` as text, as in the vendor export.
  ``STOP_ID``, ``STOP_DISPLAY`` and ``STOP_KEY`` are the GTFS ``stop_id`` (text, where
  the vendor's are numbers) and ``STOP`` its ``stop_name``. ``SORT_ORDER`` is ten times
  the stop's place on the route-direction's longest trip, and ``TRAVEL_DIRECTION`` the
  compass point (N, E, S or W) nearest the heading from the stop to the next one.
- ``TIME_PERIOD`` names the vendor's periods; ``TIME_PERIOD_SORT`` numbers them.

Workbook bytes are reproducible: document properties and ZIP timestamps are fixed.

Inputs:
    - GTFS_PATH: the mock GTFS feed (.zip, files in one wrapper folder or at the top).
    - TIDES_DIR: a folder holding the mock trips_performed.csv and stop_visits.csv.

Outputs:
    <OUTPUT_DIR>/mock_statistics_by_route_and_trip_dc.xlsx and
    <OUTPUT_DIR>/mock_ridership_by_route_and_stop_dc.xlsx. Copy them to
    tests/fixtures/avl_apc_exports/.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import math
import re
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final, cast

import pandas as pd
from openpyxl import Workbook

# =============================================================================
# CONFIGURATION
# =============================================================================

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent

GTFS_PATH: Final[Path] = REPO_ROOT / "tests" / "fixtures" / "gtfs" / "mock_gtfs_dc.zip"
TIDES_DIR: Final[Path] = REPO_ROOT / "tests" / "fixtures" / "tides"

OUTPUT_DIR: Final[Path] = Path("./fixtures_generated")
OUTPUT_NAME: Final[str] = "mock_statistics_by_route_and_trip_dc.xlsx"
RIDERSHIP_OUTPUT_NAME: Final[str] = "mock_ridership_by_route_and_stop_dc.xlsx"
# The sheet names of the vendor exports these layouts follow.
SHEET_NAME: Final[str] = "Temporary_Query"
RIDERSHIP_SHEET_NAME: Final[str] = "Temporary_Query_Detail"

# GTFS service_id to report. A vendor export covers one day type, so the
# Saturday, Sunday and holiday runs in the TIDES tables are left out.
SERVICE_ID: Final[str] = "weekday"

# Seated capacity behind MAX_LOAD_P and VEHICLE_SEATS_ALL: load_factor_monitor.py's
# BUS_CAPACITY default.
BUS_CAPACITY: Final[int] = 39

# Time periods of the ridership export, in ridership_from_tides.py's TIME_PERIODS form:
# {name: ("HH:MM", "HH:MM")}, start inclusive, end exclusive, an end earlier than the
# start wrapping past midnight. The names are the vendor's; the windows are those of
# planning_settings_example/time_periods.txt. Together they cover the day once.
TIME_PERIODS: Final[dict[str, tuple[str, str]]] = {
    "AM Early": ("04:00", "06:00"),
    "AM Peak": ("06:00", "09:00"),
    "Midday": ("09:00", "15:00"),
    "PM Peak": ("15:00", "18:00"),
    "PM Late": ("18:00", "22:00"),
    "PM Nite": ("22:00", "04:00"),
}

# stop_visits columns tried in order for a visit's clock time: ridership_from_tides.py's
# TIME_COLUMNS default.
TIME_COLUMNS: Final[tuple[str, ...]] = (
    "actual_departure_time",
    "actual_arrival_time",
    "schedule_departure_time",
    "schedule_arrival_time",
)

# On-time window in minutes, inclusive: otp_runtime_from_tides.py's defaults.
EARLY_MIN: Final[float] = -1.0
LATE_MIN: Final[float] = 5.0

# SERIAL_NUMBER of the first row; rows are numbered in order from it.
SERIAL_START: Final[int] = 1_000_001

# Fixed workbook metadata, so regenerating unchanged data gives identical bytes.
FIXED_TIMESTAMP: Final[str] = "2026-04-01T00:00:00Z"
FIXED_ZIP_TIME: Final[tuple[int, int, int, int, int, int]] = (2026, 4, 1, 0, 0, 0)

# =============================================================================
# CONSTANTS
# =============================================================================

COLUMNS: Final[list[str]] = [
    "SERIAL_NUMBER",
    "SURVEY_DATE",
    "ROUTE_NUMBER",
    "ROUTE_NAME",
    "DIRECTION_NAME",
    "DIRECTION_NAME_ALT",
    "TRIP_NUMBER",
    "TRIP_START_TIME",
    "SORTING",
    "BLOCK",
    "RUN",
    "TRIPS",
    "REVENUE_MILES",
    "REVENUE_HOURS",
    "MAX_LOAD",
    "MAX_LOAD_P",
    "ALL_RECORDS_MAX_LOAD",
    "SERVICED",
    "NSF",
    "WHEELCHAIRS",
    "BICYCLES",
    "KNEELS",
    "TRAFFIC_PRIORITY",
    "SCHEDULED_RUNNING_TIME",
    "ACTUAL_RUNNING_TIME",
    "DWELL_TIME",
    "LOAD_DURATION",
    "LOAD_DURATION_ALT",
    "SCHEDULED_SPEED",
    "ACTUAL_SPEED",
    "MOVING_SPEED",
    "VEHICLE_COUNT",
    "PASS_PER_MILE",
    "PASS_PER_HOUR",
    "PASSENGERS_ON",
    "PASSENGERS_OFF",
    "PASSENGER_MILES",
    "TP_ONTIME",
    "TP_EARLY",
    "TP_LATE",
    "ONTIME",
    "TRIPS_COUNT",
]
RIDERSHIP_COLUMNS: Final[list[str]] = [
    "ROUTE_NUMBER",
    "ROUTE_NAME",
    "DIRECTION_NAME",
    "DIRECTION_NAME_ALT",
    "SORT_ORDER",
    "STOP",
    "STOP_ID",
    "STOP_DISPLAY",
    "TRAVEL_DIRECTION",
    "TIME_PERIOD",
    "TIME_PERIOD_SORT",
    "BICYCLE_ALL",
    "WHEELCHAIR_ALL",
    "KNEEL_ALL",
    "BOARD_ALL",
    "ALIGHT_ALL",
    "LOAD_ALL",
    "MAX_LOAD_ALL",
    "VEHICLE_SEATS_ALL",
    "TRIPS_ALL",
    "AVG_SERVICED",
    "STOP_KEY",
    "TRIPS_GROSS",
]
SORTING_LABEL: Final[str] = "Route and Trip"
FEET_PER_MILE: Final[float] = 5280.0
MINUTES_PER_DAY: Final[int] = 24 * 60
# A TIDES timestamp's clock time, read as written (ridership_from_tides.py's pattern).
ISO_CLOCK_RE: Final[str] = r"^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})"
TRUE_VALUES: Final[frozenset[str]] = frozenset({"true", "1", "t", "yes", "y"})

# =============================================================================
# FUNCTIONS
# =============================================================================


def read_gtfs_table(gtfs_zip: Path, name: str) -> pd.DataFrame:
    """Read one GTFS table from a zip, at its top level or in one wrapper folder."""
    with zipfile.ZipFile(gtfs_zip) as archive:
        members = [m for m in archive.namelist() if m == name or m.endswith(f"/{name}")]
        if len(members) != 1:
            raise ValueError(f"{gtfs_zip} holds {len(members)} copies of {name}; expected one.")
        with archive.open(members[0]) as handle:
            return pd.read_csv(handle, dtype=str, keep_default_na=False, encoding="utf-8-sig")


def gtfs_seconds(text: str) -> int:
    """Return seconds after midnight for a GTFS HH:MM:SS time (hours may pass 24)."""
    hours, minutes, seconds = (int(part) for part in text.strip().split(":"))
    return hours * 3600 + minutes * 60 + seconds


def trailing_number(text: str) -> int:
    """Return the number that ends *text*, such as 32 for ``DC_R10_weekday_0032``."""
    match = re.search(r"(\d+)$", text)
    if match is None:
        raise ValueError(f"{text!r} does not end in a number.")
    return int(match.group(1))


def route_number(short_name: str) -> int:
    """Return the leading digits of a route_short_name, such as 50 for ``50H``."""
    match = re.match(r"\d+", short_name)
    if match is None:
        raise ValueError(f"route_short_name {short_name!r} does not start with a number.")
    return int(match.group(0))


def direction_alt(headsign: str) -> str:
    """Return the short direction label: ``North`` for ``Northbound``."""
    if headsign.lower().endswith("bound"):
        return headsign[: -len("bound")]
    return headsign


def is_true(series: pd.Series) -> pd.Series:
    """Return True where a TIDES boolean column reads as true."""
    return series.astype(str).str.strip().str.lower().isin(TRUE_VALUES)


def load_schedule(gtfs_zip: Path, service_id: str) -> pd.DataFrame:
    """Return one row per GTFS trip of *service_id* with its schedule measures.

    Columns: trip_id, route_id, route_short_name, headsign, direction_id, block_id,
    start_s, sched_min and miles.
    """
    routes = read_gtfs_table(gtfs_zip, "routes.txt")[["route_id", "route_short_name"]]
    trips = read_gtfs_table(gtfs_zip, "trips.txt")
    trips = trips.loc[trips["service_id"] == service_id]
    if trips.empty:
        raise ValueError(f"{gtfs_zip} has no trips for service_id {service_id!r}.")
    stop_times = read_gtfs_table(gtfs_zip, "stop_times.txt")
    stop_times = stop_times.loc[stop_times["trip_id"].isin(trips["trip_id"])].assign(
        seq=lambda d: d["stop_sequence"].astype(int),
        dist=lambda d: d["shape_dist_traveled"].astype(float),
    )
    stop_times = stop_times.sort_values(["trip_id", "seq"])
    ends = stop_times.groupby("trip_id").agg(
        first_dep=("departure_time", "first"),
        last_arr=("arrival_time", "last"),
        first_dist=("dist", "first"),
        last_dist=("dist", "last"),
    )
    ends["start_s"] = ends["first_dep"].map(gtfs_seconds)
    ends["sched_min"] = (ends["last_arr"].map(gtfs_seconds) - ends["start_s"]) / 60
    ends["miles"] = (ends["last_dist"] - ends["first_dist"]).abs() / FEET_PER_MILE
    out = trips.merge(routes, on="route_id", how="left").merge(
        ends[["start_s", "sched_min", "miles"]], left_on="trip_id", right_index=True
    )
    return out.rename(columns={"trip_headsign": "headsign"})[
        [
            "trip_id",
            "route_id",
            "route_short_name",
            "headsign",
            "direction_id",
            "block_id",
            "start_s",
            "sched_min",
            "miles",
        ]
    ]


def stop_distances(gtfs_zip: Path, trip_ids: pd.Series) -> pd.DataFrame:
    """Return trip_id, stop_sequence (int) and shape_dist_traveled (feet) for *trip_ids*."""
    stop_times = read_gtfs_table(gtfs_zip, "stop_times.txt")
    stop_times = stop_times.loc[stop_times["trip_id"].isin(set(trip_ids))]
    return pd.DataFrame(
        {
            "trip_id": stop_times["trip_id"],
            "scheduled_stop_sequence": stop_times["stop_sequence"].astype(int),
            "dist_ft": stop_times["shape_dist_traveled"].astype(float),
        }
    )


def observed_runs(tides_dir: Path, trip_ids: pd.Series) -> pd.DataFrame:
    """Return the In service, not Canceled runs of *trip_ids* in trips_performed.csv."""
    runs = pd.read_csv(tides_dir / "trips_performed.csv", dtype=str, keep_default_na=False)
    runs = runs.loc[
        (runs["trip_type"].str.lower() == "in service")
        & (runs["schedule_relationship"].str.lower() != "canceled")
        & runs["trip_id_scheduled"].isin(set(trip_ids))
    ].copy()
    if runs.empty:
        raise ValueError(f"{tides_dir / 'trips_performed.csv'} has no observed runs to report.")
    if runs["trip_id_performed"].duplicated().any():
        raise ValueError("trips_performed.csv repeats a trip_id_performed; runs must be unique.")
    start = pd.to_datetime(runs["actual_trip_start"])
    end = pd.to_datetime(runs["actual_trip_end"])
    runs["actual_min"] = (end - start) / pd.Timedelta(minutes=1)
    return runs[["trip_id_performed", "trip_id_scheduled", "actual_min"]]


def _otp_class(visits: pd.DataFrame) -> pd.Series:
    """Return early / on_time / late for scored visits, '' for the rest."""

    def stamp(first: str, second: str) -> pd.Series:
        primary = pd.to_datetime(visits[first].replace("", None))
        return primary.fillna(pd.to_datetime(visits[second].replace("", None)))

    actual = stamp("actual_departure_time", "actual_arrival_time")
    sched = stamp("schedule_departure_time", "schedule_arrival_time")
    dev = (actual - sched) / pd.Timedelta(minutes=1)
    candidate = is_true(visits["timepoint"]) & (
        visits["schedule_relationship"].str.lower() == "scheduled"
    )
    out = pd.Series("", index=visits.index)
    scored = candidate & dev.notna()
    out[scored & (dev < EARLY_MIN)] = "early"
    out[scored & (dev > LATE_MIN)] = "late"
    out[scored & dev.between(EARLY_MIN, LATE_MIN)] = "on_time"
    return out


def read_visits(tides_dir: Path, runs: pd.DataFrame) -> pd.DataFrame:
    """Return the stop visits of *runs* from stop_visits.csv, Skipped ones included.

    Adds ``trip_id_scheduled``, ``on`` and ``off`` (both doors summed) and the
    ``wheelchair`` (ramp or lift), ``kneel`` and ``bike`` deployment flags. Blank
    numbers read as 0.
    """
    visits = pd.read_csv(tides_dir / "stop_visits.csv", dtype=str, keep_default_na=False)
    visits = visits.loc[visits["trip_id_performed"].isin(set(runs["trip_id_performed"]))].copy()
    visits = visits.merge(runs[["trip_id_performed", "trip_id_scheduled"]], on="trip_id_performed")
    number_cols = [
        "boarding_1",
        "boarding_2",
        "alighting_1",
        "alighting_2",
        "departure_load",
        "dwell",
        "ramp_deployed_time",
        "lift_deployed_time",
        "kneel_deployed_time",
    ]
    for col in number_cols:
        visits[col] = pd.to_numeric(visits[col].replace("", "0"))
    visits["on"] = visits["boarding_1"] + visits["boarding_2"]
    visits["off"] = visits["alighting_1"] + visits["alighting_2"]
    visits["wheelchair"] = (visits["ramp_deployed_time"] > 0) | (visits["lift_deployed_time"] > 0)
    visits["kneel"] = visits["kneel_deployed_time"] > 0
    visits["bike"] = is_true(visits["bike_rack_deployed"])
    return visits


def run_measures(tides_dir: Path, runs: pd.DataFrame, distances: pd.DataFrame) -> pd.DataFrame:
    """Return per-run passenger, dwell, OTP and equipment measures from stop_visits.csv."""
    visits = read_visits(tides_dir, runs)
    visits["otp"] = _otp_class(visits)
    not_skipped = visits["schedule_relationship"].str.lower() != "skipped"
    visits["serviced"] = ((visits["on"] + visits["off"]) > 0).where(not_skipped)

    # Passenger miles: each scheduled visit's departing load over the distance to the
    # next scheduled visit on the same run.
    placed = visits.loc[visits["scheduled_stop_sequence"] != ""].assign(
        scheduled_stop_sequence=lambda d: d["scheduled_stop_sequence"].astype(float).astype(int)
    )
    placed = placed.merge(
        distances,
        left_on=["trip_id_scheduled", "scheduled_stop_sequence"],
        right_on=["trip_id", "scheduled_stop_sequence"],
        how="left",
        validate="many_to_one",
    )
    if placed["dist_ft"].isna().any():
        raise ValueError("A stop visit's scheduled_stop_sequence is not in the GTFS stop_times.")
    placed = placed.sort_values(["trip_id_performed", "scheduled_stop_sequence"])
    next_ft = placed.groupby("trip_id_performed")["dist_ft"].shift(-1)
    segment_ft = (next_ft - placed["dist_ft"]).abs()
    placed["pass_miles"] = placed["departure_load"] * segment_ft.fillna(0) / FEET_PER_MILE

    per_run = visits.groupby("trip_id_performed").agg(
        on=("on", "sum"),
        off=("off", "sum"),
        max_load=("departure_load", "max"),
        dwell_min=("dwell", lambda s: s.sum() / 60),
        tp_on_time=("otp", lambda s: (s == "on_time").sum()),
        tp_early=("otp", lambda s: (s == "early").sum()),
        tp_late=("otp", lambda s: (s == "late").sum()),
        serviced=("serviced", "mean"),
        wheelchairs=("wheelchair", "sum"),
        kneels=("kneel", "sum"),
        bicycles=("bike", "sum"),
    )
    per_run["pass_miles"] = placed.groupby("trip_id_performed")["pass_miles"].sum()
    missing = set(runs["trip_id_performed"]) - set(per_run.index)
    if missing:
        raise ValueError(
            f"{len(missing)} observed run(s) have no stop visits, e.g. {min(missing)}."
        )
    return runs.merge(per_run, left_on="trip_id_performed", right_index=True)


def trip_row(trip: pd.Series, runs: pd.DataFrame) -> dict[str, object]:
    """Return one export row (without SERIAL_NUMBER) for a trip and its observed runs."""
    number = route_number(trip["route_short_name"])
    block = number * 100 + trailing_number(trip["block_id"])
    start_s = int(trip["start_s"])
    miles = float(trip["miles"])
    sched_min = round(float(trip["sched_min"]))
    hours = sched_min / 60
    actual_min = runs["actual_min"].mean()
    dwell_min = runs["dwell_min"].mean()
    max_load = runs["max_load"].mean()
    on = runs["on"].mean()
    scored = runs[["tp_on_time", "tp_early", "tp_late"]].to_numpy().sum()
    short = trip["route_short_name"]
    return {
        "SURVEY_DATE": None,
        "ROUTE_NUMBER": number,
        "ROUTE_NAME": int(short) if short.isdigit() else short,
        "DIRECTION_NAME": trip["headsign"].upper(),
        "DIRECTION_NAME_ALT": direction_alt(trip["headsign"]),
        "TRIP_NUMBER": trailing_number(trip["trip_id"]),
        "TRIP_START_TIME": dt.time(start_s // 3600 % 24, start_s // 60 % 60, start_s % 60),
        "SORTING": SORTING_LABEL,
        "BLOCK": block,
        "RUN": block * 10 + 1,
        "TRIPS": 1,
        "REVENUE_MILES": round(miles, 2),
        "REVENUE_HOURS": round(hours, 2),
        "MAX_LOAD": round(max_load, 2),
        "MAX_LOAD_P": round(max_load / BUS_CAPACITY, 4),
        "ALL_RECORDS_MAX_LOAD": int(runs["max_load"].max()),
        "SERVICED": round(runs["serviced"].mean(), 4),
        "NSF": None,
        "WHEELCHAIRS": round(runs["wheelchairs"].mean(), 2),
        "BICYCLES": round(runs["bicycles"].mean(), 2),
        "KNEELS": round(runs["kneels"].mean(), 2),
        "TRAFFIC_PRIORITY": 0,
        "SCHEDULED_RUNNING_TIME": sched_min,
        "ACTUAL_RUNNING_TIME": round(actual_min, 2),
        "DWELL_TIME": round(dwell_min, 2),
        "LOAD_DURATION": 0,
        "LOAD_DURATION_ALT": 0,
        "SCHEDULED_SPEED": round(miles / hours, 2),
        "ACTUAL_SPEED": round(miles / (actual_min / 60), 2),
        "MOVING_SPEED": round(miles / ((actual_min - dwell_min) / 60), 2),
        "VEHICLE_COUNT": None,
        "PASS_PER_MILE": round(on / miles, 2),
        "PASS_PER_HOUR": round(on / hours, 2),
        "PASSENGERS_ON": round(on, 2),
        "PASSENGERS_OFF": round(runs["off"].mean(), 2),
        "PASSENGER_MILES": round(runs["pass_miles"].mean(), 2),
        "TP_ONTIME": round(runs["tp_on_time"].mean(), 2),
        "TP_EARLY": round(runs["tp_early"].mean(), 2),
        "TP_LATE": round(runs["tp_late"].mean(), 2),
        "ONTIME": round(runs["tp_on_time"].sum() / scored, 4) if scored else None,
        "TRIPS_COUNT": len(runs),
    }


def build_rows(
    gtfs_path: Path = GTFS_PATH, tides_dir: Path = TIDES_DIR, service_id: str = SERVICE_ID
) -> list[dict[str, object]]:
    """Return the export rows, ordered by route, direction and start time."""
    schedule = load_schedule(gtfs_path, service_id)
    runs = observed_runs(tides_dir, schedule["trip_id"])
    runs = run_measures(tides_dir, runs, stop_distances(gtfs_path, runs["trip_id_scheduled"]))
    observed = schedule.loc[schedule["trip_id"].isin(set(runs["trip_id_scheduled"]))].copy()
    observed["route_order"] = observed["route_short_name"].map(route_number)
    observed = observed.sort_values(["route_order", "direction_id", "start_s", "trip_id"])
    rows = []
    for serial, (_, trip) in enumerate(observed.iterrows(), start=SERIAL_START):
        row = trip_row(trip, runs.loc[runs["trip_id_scheduled"] == trip["trip_id"]])
        rows.append({"SERIAL_NUMBER": serial, **row})
    return rows


def hhmm_minutes(text: str) -> int:
    """Return minutes after midnight for an ``HH:MM`` clock time (``24:00`` is 1440)."""
    hours, minutes = (int(part) for part in text.split(":"))
    return hours * 60 + minutes


def build_mock_period_lookup(periods: dict[str, tuple[str, str]] = TIME_PERIODS) -> list[str]:
    """Return the name of the period each minute of the day falls in.

    Raises:
        ValueError: If two periods overlap or the periods leave a minute uncovered.
    """
    lookup = [""] * MINUTES_PER_DAY
    for name, (start_text, end_text) in periods.items():
        start = hhmm_minutes(start_text)
        length = (hhmm_minutes(end_text) - start) % MINUTES_PER_DAY or MINUTES_PER_DAY
        for offset in range(length):
            minute = (start + offset) % MINUTES_PER_DAY
            if lookup[minute]:
                raise ValueError(f"TIME_PERIODS {lookup[minute]!r} and {name!r} overlap.")
            lookup[minute] = name
    if "" in lookup:
        raise ValueError("TIME_PERIODS leave part of the day uncovered.")
    return lookup


# Keep the original generator API for callers that pass a mapping of time ranges.
period_lookup = build_mock_period_lookup


def clock_minutes(visits: pd.DataFrame) -> pd.Series:
    """Return each visit's clock time in minutes after midnight, from TIME_COLUMNS in order.

    Raises:
        ValueError: If a visit has none of TIME_COLUMNS filled.
    """
    minutes = pd.Series(float("nan"), index=visits.index)
    for col in TIME_COLUMNS:
        parts = visits[col].str.extract(ISO_CLOCK_RE).astype(float)
        minutes = minutes.fillna(parts[0] * 60 + parts[1])
    if minutes.isna().any():
        raise ValueError(
            f"{int(minutes.isna().sum())} stop visit(s) have no time in {', '.join(TIME_COLUMNS)}."
        )
    return minutes.astype(int)


def compass_point(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    """Return N, E, S or W: the compass point nearest the heading from point 1 to point 2."""
    east = (lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    heading = math.degrees(math.atan2(east, lat2 - lat1)) % 360
    return "NESW"[int((heading + 45) // 90) % 4]


def pattern_stops(gtfs_zip: Path, schedule: pd.DataFrame) -> pd.DataFrame:
    """Return each route-direction's stops in the order of its longest trip.

    Ties for the longest trip go to the lowest trip_id. Columns: route_id,
    direction_id, stop_id, stop_name, sort_order (ten times the stop's place) and
    travel_direction (:func:`compass_point` toward the next stop; the last stop
    takes the heading from the stop before it).

    Raises:
        ValueError: If that trip serves a stop twice, which would give one
            ridership row two SORT_ORDER values.
    """
    stop_times = read_gtfs_table(gtfs_zip, "stop_times.txt")
    stop_times = stop_times.loc[stop_times["trip_id"].isin(set(schedule["trip_id"]))]
    stop_times = stop_times.assign(seq=stop_times["stop_sequence"].astype(int))
    stop_times = stop_times.sort_values(["trip_id", "seq"])
    trips = schedule.assign(n_stops=schedule["trip_id"].map(stop_times["trip_id"].value_counts()))
    longest = trips.sort_values(["n_stops", "trip_id"], ascending=[False, True]).drop_duplicates(
        ["route_id", "direction_id"]
    )
    stops = read_gtfs_table(gtfs_zip, "stops.txt").set_index("stop_id")
    rows = []
    for trip in longest.itertuples(index=False):
        ids = stop_times.loc[stop_times["trip_id"] == trip.trip_id, "stop_id"].tolist()
        if len(set(ids)) < len(ids):
            raise ValueError(f"GTFS trip {trip.trip_id} serves a stop twice.")
        lat = stops.loc[ids, "stop_lat"].astype(float).tolist()
        lon = stops.loc[ids, "stop_lon"].astype(float).tolist()
        for i, stop_id in enumerate(ids):
            a, b = (i, i + 1) if i + 1 < len(ids) else (i - 1, i)
            rows.append(
                {
                    "route_id": trip.route_id,
                    "direction_id": trip.direction_id,
                    "stop_id": stop_id,
                    "stop_name": stops.loc[stop_id, "stop_name"],
                    "sort_order": (i + 1) * 10,
                    "travel_direction": compass_point(lat[a], lon[a], lat[b], lon[b]),
                }
            )
    return pd.DataFrame(rows)


def build_ridership_rows(
    gtfs_path: Path = GTFS_PATH, tides_dir: Path = TIDES_DIR, service_id: str = SERVICE_ID
) -> list[dict[str, object]]:
    """Return the ridership export rows, ordered by route, direction, stop and period."""
    schedule = load_schedule(gtfs_path, service_id)
    runs = observed_runs(tides_dir, schedule["trip_id"])
    visits = read_visits(tides_dir, runs)
    visits = visits.loc[visits["schedule_relationship"].str.lower() != "skipped"]
    days = visits["service_date"].nunique()
    visits = visits.merge(
        schedule[["trip_id", "route_id", "direction_id"]],
        left_on="trip_id_scheduled",
        right_on="trip_id",
    )
    lookup = build_mock_period_lookup()
    visits["period"] = clock_minutes(visits).map(lambda minute: lookup[minute])
    visits["serviced"] = (visits["on"] + visits["off"]) > 0

    keys = ["route_id", "direction_id", "stop_id", "period"]
    grouped = visits.groupby(keys)
    rows = grouped.agg(
        on=("on", "sum"),
        off=("off", "sum"),
        load=("departure_load", "sum"),
        bicycles=("bike", "sum"),
        wheelchairs=("wheelchair", "sum"),
        kneels=("kneel", "sum"),
        serviced=("serviced", "mean"),
        trips=("trip_id_scheduled", "nunique"),
        runs=("trip_id_performed", "nunique"),
    )
    trip_loads = visits.groupby([*keys, "trip_id_scheduled"])["departure_load"].sum()
    rows["max_trip_load"] = trip_loads.groupby(level=keys).max()
    rows = rows.reset_index()

    stops = pattern_stops(gtfs_path, schedule)
    rows = rows.merge(stops, on=["route_id", "direction_id", "stop_id"], how="left")
    if rows["sort_order"].isna().any():
        off_pattern = rows.loc[rows["sort_order"].isna(), "stop_id"].iloc[0]
        raise ValueError(f"Stop {off_pattern} is not on its route-direction's longest trip.")
    names = schedule.sort_values("trip_id").drop_duplicates(["route_id", "direction_id"])
    rows = rows.merge(
        names[["route_id", "direction_id", "route_short_name", "headsign"]],
        on=["route_id", "direction_id"],
    )
    period_sort = {name: i for i, name in enumerate(TIME_PERIODS, start=1)}
    rows["period_sort"] = rows["period"].map(period_sort)
    rows["route_order"] = rows["route_short_name"].map(route_number)
    rows = rows.sort_values(
        ["route_order", "route_short_name", "direction_id", "sort_order", "period_sort"]
    ).reset_index(drop=True)

    def daily(column: str) -> pd.Series:
        # Rounded as ridership_from_tides.py rounds avg_daily_boardings.
        return (rows[column] / days).round(2)

    export = pd.DataFrame(
        {
            "ROUTE_NUMBER": rows["route_order"],
            "ROUTE_NAME": rows["route_short_name"],
            "DIRECTION_NAME": rows["headsign"].str.upper(),
            "DIRECTION_NAME_ALT": rows["headsign"].map(direction_alt),
            "SORT_ORDER": rows["sort_order"].astype(int),
            "STOP": rows["stop_name"],
            "STOP_ID": rows["stop_id"],
            "STOP_DISPLAY": rows["stop_id"],
            "TRAVEL_DIRECTION": rows["travel_direction"],
            "TIME_PERIOD": rows["period"],
            "TIME_PERIOD_SORT": rows["period_sort"],
            "BICYCLE_ALL": daily("bicycles"),
            "WHEELCHAIR_ALL": daily("wheelchairs"),
            "KNEEL_ALL": daily("kneels"),
            "BOARD_ALL": daily("on"),
            "ALIGHT_ALL": daily("off"),
            "LOAD_ALL": daily("load"),
            "MAX_LOAD_ALL": daily("max_trip_load"),
            "VEHICLE_SEATS_ALL": rows["trips"] * BUS_CAPACITY,
            "TRIPS_ALL": rows["trips"],
            "AVG_SERVICED": rows["serviced"].round(3),
            "STOP_KEY": rows["stop_id"],
            "TRIPS_GROSS": rows["runs"],
        }
    )
    # The column labels are the RIDERSHIP_COLUMNS strings.
    return cast("list[dict[str, object]]", export[RIDERSHIP_COLUMNS].to_dict("records"))


def workbook_bytes(
    rows: list[dict[str, object]],
    columns: Sequence[str] = COLUMNS,
    sheet_name: str = SHEET_NAME,
) -> bytes:
    """Write *rows* to a one-sheet .xlsx with fixed metadata and return its bytes."""
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = sheet_name
    sheet.append(list(columns))
    for row in rows:
        sheet.append([row[column] for column in columns])
    book.properties.creator = "generate_mock_avl_apc_exports.py"
    raw = io.BytesIO()
    book.save(raw)

    # openpyxl stamps the save time into docProps/core.xml and every ZIP entry.
    fixed = io.BytesIO()
    with zipfile.ZipFile(raw) as src, zipfile.ZipFile(fixed, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                text = re.sub(
                    r"(<dcterms:(?:created|modified)[^>]*>)[^<]*(<)",
                    rf"\g<1>{FIXED_TIMESTAMP}\g<2>",
                    data.decode("utf-8"),
                )
                data = text.encode("utf-8")
            out.writestr(zipfile.ZipInfo(info.filename, FIXED_ZIP_TIME), data, zipfile.ZIP_DEFLATED)
    return fixed.getvalue()


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Build the exports and write them to ``OUTPUT_DIR``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    trips_path = OUTPUT_DIR / OUTPUT_NAME
    ridership_path = OUTPUT_DIR / RIDERSHIP_OUTPUT_NAME
    try:
        rows = build_rows()
        ridership_rows = build_ridership_rows()
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        trips_path.write_bytes(workbook_bytes(rows))
        ridership_path.write_bytes(
            workbook_bytes(ridership_rows, RIDERSHIP_COLUMNS, RIDERSHIP_SHEET_NAME)
        )
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        logging.error("%s", exc)
        return 1
    logging.info("Wrote %d trips -> %s", len(rows), trips_path)
    logging.info("Wrote %d route-stop-period rows -> %s", len(ridership_rows), ridership_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
