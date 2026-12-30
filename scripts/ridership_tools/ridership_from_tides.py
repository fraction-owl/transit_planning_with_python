"""Export TIDES ridership and maximum load at every grain in one run.

Reads TIDES ``stop_visits`` (per-door ``boarding_*`` / ``alighting_*`` counts and
``departure_load``) joined to ``trips_performed``, and writes one CSV per grain. A grain
is an aggregation level crossed with a time cut; ``EXPORT_LEVELS`` and
``EXPORT_TIME_CUTS`` switch each one on or off, and all are on by default.

- Levels: system, service_type, route, route_direction, stop, route_stop,
  route_direction_stop, trip, trip_stop.
- Time cuts: all_day, time_period, hour, month, month_time_period.

Every table is split by day type: ``DAY_TYPES`` maps names to weekdays, and holidays
form a day type of their own. A holiday is a date whose GTFS services (``GTFS_PATHS``)
include none of its weekday's regular service, or a date in ``HOLIDAYS``. Averages
divide by the dates with observed data (system-wide per day type and month, or per trip
for the trip levels); each row's ``days_observed`` shows the divisor.

Time periods come from ``TIME_PERIODS``, a ``TIME_PERIODS_FILE`` (see
``planning_settings_example/time_periods.txt``) or ``--time-period`` flags, and must cover the
day exactly once. A visit falls in a period by its clock time and in an hour of the service day.

Inputs
------
- TIDES stop_visits and trips_performed files in CSV or Parquet format (for example from
  ``convert_to_tides_stop_visits.py`` and ``convert_to_tides_trips_performed.py``), or a
  folder of each, combined by ``STOP_VISITS_PATTERN`` / ``TRIPS_PERFORMED_PATTERN``.
- Optional: GTFS feeds covering the TIDES dates, and a time-periods ``.txt`` file.

Outputs
-------
- ``ridership/ridership_by_<level>[_and_<cut>].csv``: average daily and total boardings
  and alightings, with the dates, stop visits and trips observed behind them.
- ``max_load/``: each performed trip's maximum ``departure_load``, peak load point and
  load factor, plus rollups for the system, service_type, route, route_direction and
  trip levels.
- ``date_classification.csv``: each service date's day type and why, its missing and
  duplicate visits, and a flag when its trips do not match the GTFS schedule, many
  were canceled or have no record at all, or its stop visits conflict.
- ``trip_coverage.csv`` (with GTFS): how often each scheduled trip has a TIDES record.
- ``service_cut_inputs/ridership_by_trip_<day type>.csv``: the ``RIDERSHIP_CSV`` input of
  ``service_cut_impact_gpd.py``.
- ``low_ridership_trips.csv``, ``charts/`` and a run log with the CONFIGURATION block.

Limitations
-----------
- Counts are raw APC observations, not expanded to systemwide estimates.
- Canceled and non-revenue trips are dropped. Skipped visits are left out of ridership
  but kept for maximum load. Visits without usable counts follow ``MISSING_COUNTS``
  (by default their whole trip is left out), and exact duplicate visits are dropped.
- A trip that crosses a period or hour boundary counts in both; maximum load places
  each trip by its start time instead.

Typical usage
-------------
Update the paths in CONFIGURATION (or pass ``--stop-visits`` / ``--trips-performed`` /
``--output-dir``) and run from a shell, ArcGIS Pro's Python window, or a Jupyter notebook.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import itertools
import logging
import os
import re
import sys
import warnings
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import (
    IO,
    Any,
    Dict,
    Generator,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

import matplotlib

matplotlib.use("Agg")  # headless-safe; charts are written to disk, never shown
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

STOP_VISITS_PATH: str = r"Path\To\Your\stop_visits.csv"
TRIPS_PERFORMED_PATH: str = r"Path\To\Your\trips_performed.csv"
OUTPUT_DIR: str = r"Path\To\Your\Output_Folder"

# Either input path may be a folder, such as one of monthly files. Its files whose names
# match the pattern below (case ignored; subfolders are not searched) are combined, and
# both paths may name the same folder. Identical files are skipped, and files with
# different columns or shared service dates are reported. The default patterns also
# match .parquet. A folder holding both formats of a table is rejected.
STOP_VISITS_PATTERN: str = "*stop_visits*.csv"
TRIPS_PERFORMED_PATTERN: str = "*trips_performed*.csv"

# GRAINS ----------------------------------------------------------------------
# Aggregation levels. Each level switched on is written once for every time cut
# switched on below, as its own CSV. Set an entry to False to skip that level.
#   system               - all routes pooled
#   service_type         - per route_type_agency (e.g. LOCAL, EXPRESS)
#   route                - per route_id
#   route_direction      - per route_id x direction_id
#   stop                 - per stop_id, all routes pooled
#   route_stop           - per route_id x stop_id, both directions pooled
#   route_direction_stop - per route_id x direction_id x stop_id
#   trip                 - per scheduled trip (trip_id_scheduled, else trip_id_performed)
#   trip_stop            - per scheduled trip x stop_id
# Maximum-load tables use the system, service_type, route, route_direction and
# trip levels.
EXPORT_LEVELS: Mapping[str, bool] = {
    "system": True,
    "service_type": True,
    "route": True,
    "route_direction": True,
    "stop": True,
    "route_stop": True,
    "route_direction_stop": True,
    "trip": True,
    "trip_stop": True,
}

# Time cuts, each crossed with every level switched on above:
#   all_day           - one row per day type
#   time_period       - per TIME_PERIODS window (by clock time)
#   hour              - per hour of the service day (see LATE_NIGHT_CUTOVER_HOUR)
#   month             - per calendar month of service_date
#   month_time_period - per month x time period
EXPORT_TIME_CUTS: Mapping[str, bool] = {
    "all_day": True,
    "time_period": True,
    "hour": True,
    "month": True,
    "month_time_period": True,
}

# Maximum load (largest departure_load on each performed trip) and its rollups.
EXPORT_MAX_LOAD: bool = True
# Seated + standee capacity used to turn a trip's maximum load into a load
# factor. One agency-wide value; for mixed fleets, filter by route.
VEHICLE_CAPACITY: int = 39

# DAY TYPES -------------------------------------------------------------------
# Day types as {name: weekdays} (full names or three-letter abbreviations).
# Every table is split by day type, in this order. A weekday in no entry is
# left out; a weekday in several entries counts in each. To pool every date,
# use {"All days": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}.
DAY_TYPES: Mapping[str, Sequence[str]] = {
    "Weekday": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"),
    "Saturday": ("Saturday",),
    "Sunday": ("Sunday",),
}

# GTFS feeds (folders or .zip files) whose calendars cover the TIDES dates, the
# recommended source of holidays. List a series oldest first; where two feeds
# schedule service on the same date, the later feed is used. A date becomes a
# holiday when none of the services scheduled that day is a regular service for
# its weekday: holiday-only service on Labor Day, or Sunday service on a
# Wednesday Veterans Day. A date that runs its weekday's regular service stays
# in its DAY_TYPES day type even if it is a public holiday. Leave empty to rely
# on HOLIDAYS alone.
GTFS_PATHS: Sequence[str] = ()

# Extra holiday dates as "YYYY-MM-DD", added to any GTFS finds. Use it without
# GTFS, or for days the feed does not mark.
HOLIDAYS: Sequence[str] = ()
# Name of the day type holidays form; they leave the day type of their weekday.
HOLIDAY_DAY_TYPE: str = "Holiday"

# Optional service-date range as "YYYY-MM-DD", both ends inclusive. None = no limit.
START_DATE: Optional[str] = None
END_DATE: Optional[str] = None

# DATA QUALITY ----------------------------------------------------------------
# How stop visits without usable APC counts are treated. A visit's counts are
# missing when its schedule_relationship is "Missing", when every boarding (or
# every alighting) column is blank, or when a count column holds text that is
# not a number. A blank door-2 column beside a filled door-1 column counts as 0
# (single-door counters). Choices:
#   "drop_trip"  - the whole performed trip counts as unobserved: it is left out
#                  of ridership, trip averages and the low-ridership flag, so a
#                  partly counted trip never reads as a low-ridership trip
#   "drop_visit" - only the visits with missing counts are left out
#   "zero"       - missing counts count as 0 (understates ridership)
# Maximum load still uses departure_load wherever it is filled. The date table
# reports the visits and trips with missing counts on each date.
MISSING_COUNTS: str = "drop_trip"

# Exact duplicate stop visits are always removed. Stop visits that share a
# service_date, trip_id_performed and trip_stop_sequence but differ elsewhere
# conflict: the first is kept, and the date is flagged in date_classification.csv.
# Visits with a blank trip_stop_sequence are only checked for exact duplicates.

# DATE CHECKS -----------------------------------------------------------------
# date_classification.csv flags a service date when more than
# MAX_UNSCHEDULED_SHARE of the revenue trips that ran are not scheduled that day
# in GTFS (another schedule ran, or trip IDs do not match the feed), when GTFS
# schedules no service that day, when more than MAX_CANCELED_SHARE of the day's
# revenue trips in trips_performed are Canceled (heavy cuts, e.g. weather), or
# when it has conflicting duplicate stop visits.
# The thresholds are judgment calls; set one to 1.0 to switch its check off.
MAX_UNSCHEDULED_SHARE: float = 0.10
MAX_CANCELED_SHARE: float = 0.20

# SCHEDULE COVERAGE (needs GTFS_PATHS) ------------------------------------------
# GTFS gives the trips that should have run; a scheduled trip with no
# trips_performed row at all (of any status) points to an AVL gap rather than a
# cancellation. Only routes that appear in the TIDES data are checked, so a route
# missing from the export entirely is warned about once instead of flagging
# every date. Every date GTFS schedules from START_DATE to END_DATE (when unset,
# the first and last dates in the TIDES data) is audited, including dates with no
# TIDES records at all; set both to catch outages at either end of the export.
# Missing trips are common in AVL exports, so the defaults only catch large gaps;
# set a share to 1.0 to switch its check off (e.g. for a sampled export that
# covers only some vehicles).
# A date is flagged when more than this share of its scheduled trips has no record.
MAX_UNRECORDED_SHARE: float = 0.50
# trip_coverage.csv flags (and the log warns about) a scheduled trip with no
# record on more than this share of its scheduled dates, catching recurring gaps
# such as the same evening trips missing night after night.
MAX_TRIP_UNRECORDED_SHARE: float = 0.50
# False keeps flagged dates in every table (they are only listed). True leaves
# them out of every table and every days_observed divisor, as NTD does with
# "atypical" days when it computes average-day figures.
EXCLUDE_FLAGGED_DATES: bool = False

# TIME OF DAY -----------------------------------------------------------------
# Time periods as {name: ("HH:MM", "HH:MM")} on the 24-hour clock, start
# inclusive and end exclusive. An end earlier than the start wraps past
# midnight, and "24:00" may be used as an end. Together the periods must cover
# every minute of the day exactly once; the script stops before reading any
# data if there is a gap or an overlap. Output rows follow the order listed.
TIME_PERIODS: Mapping[str, Tuple[str, str]] = {
    "Early AM": ("04:00", "06:00"),
    "AM Peak": ("06:00", "09:00"),
    "Midday": ("09:00", "15:00"),
    "PM Peak": ("15:00", "18:00"),
    "Late PM": ("18:00", "22:00"),
    "Night": ("22:00", "04:00"),
}

# Optional plain-text file of time periods. When set, it replaces TIME_PERIODS.
# One period per line as "NAME = HH:MM - HH:MM"; blank lines and anything after
# "#" are ignored. See planning_settings_example/time_periods.txt. The same
# checks apply. --time-period flags on the command line replace both.
TIME_PERIODS_FILE: Optional[str] = None  # e.g. r"C:\Data\time_periods.txt"

# stop_visits columns tried in order for each visit's time of day; the first
# readable value in each row is used.
TIME_COLUMNS: Sequence[str] = (
    "actual_departure_time",
    "actual_arrival_time",
    "schedule_departure_time",
    "schedule_arrival_time",
)

# Clock hours before this belong to the previous service day and appear as
# hours 24 and up in the hour cut (a 00:30 visit is hour 24). The default 4
# gives the usual 04:00-27:59 service day.
LATE_NIGHT_CUTOVER_HOUR: int = 4

# FILTERS ---------------------------------------------------------------------
# Optional route filters, matched against route_id as text. Empty = keep all. They
# apply before the date checks, so service on other routes cannot flag or drop a date.
ROUTES_TO_INCLUDE: Sequence[str] = ()
ROUTES_TO_EXCLUDE: Sequence[str] = ()

# LOW-RIDERSHIP TRIPS ---------------------------------------------------------
# Trips whose LOW_RIDERSHIP_MEASURE falls below the threshold are written to
# low_ridership_trips.csv and logged. Measures: "pass_per_hour" (average daily
# boardings per hour of trip running time, from the trips_performed start and
# end times) or "boardings" (average daily boardings per trip). Set the
# threshold to 0 to switch the flag off.
LOW_RIDERSHIP_MEASURE: str = "pass_per_hour"
LOW_RIDERSHIP_THRESHOLD: float = 5.0

# OTHER OUTPUTS ---------------------------------------------------------------
# One trip_id / stop_id / avg_daily_boardings CSV per day type, the RIDERSHIP_CSV
# input service_cut_impact_gpd.py expects. Pass the file whose day type matches
# that script's SERVICE_DAY.
EXPORT_SERVICE_CUT_TRIP_TABLES: bool = True

# Bar charts of average daily boardings (and of mean / peak maximum load) by time
# period, hour and month, one PNG per group per day type, for CHART_LEVELS
# (any of system, service_type, route, route_direction). Also one per-trip chart
# per route, direction and day type on the LOW_RIDERSHIP_MEASURE scale.
EXPORT_CHARTS: bool = True
CHART_LEVELS: Sequence[str] = ("system", "route")

LOG_LEVEL: int = logging.INFO

# When True, a failed run-log write aborts the script so an output is never left
# without a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

# =============================================================================
# CONSTANTS
# =============================================================================

# Level -> its key columns as (column, required). A level whose required column
# is missing from the data is skipped with a warning; optional columns (the
# route and direction beside a trip) are carried when present.
LEVELS: Dict[str, Tuple[Tuple[str, bool], ...]] = {
    "system": (),
    "service_type": (("route_type_agency", True),),
    "route": (("route_id", True),),
    "route_direction": (("route_id", True), ("direction_id", True)),
    "stop": (("stop_id", True),),
    "route_stop": (("route_id", True), ("stop_id", True)),
    "route_direction_stop": (("route_id", True), ("direction_id", True), ("stop_id", True)),
    "trip": (("route_id", False), ("direction_id", False), ("trip_id", True)),
    "trip_stop": (
        ("route_id", False),
        ("direction_id", False),
        ("trip_id", True),
        ("stop_id", True),
    ),
}

# Levels averaged over the dates each trip was observed rather than system-wide.
TRIP_LEVELS: frozenset[str] = frozenset({"trip", "trip_stop"})

# Levels whose time-period tables list every period for every group, with zeros
# where nothing was observed. Stop and trip groups are not filled: a stop or trip
# with no service in a period has no row rather than a misleading zero.
ZERO_FILL_LEVELS: frozenset[str] = frozenset({"system", "service_type", "route", "route_direction"})

# Levels that apply to maximum load (a per-trip measure has no stop level).
MAX_LOAD_LEVELS: Tuple[str, ...] = ("system", "service_type", "route", "route_direction", "trip")

# Levels that can be charted (one chart per group).
CHARTABLE_LEVELS: Tuple[str, ...] = ("system", "service_type", "route", "route_direction")

# Time cut -> the time columns it adds to each level's keys.
TIME_CUTS: Dict[str, Tuple[str, ...]] = {
    "all_day": (),
    "time_period": ("time_period",),
    "hour": ("hour",),
    "month": ("month",),
    "month_time_period": ("month", "time_period"),
}

# Time cuts drawn as charts, with one bar per period, hour or month.
CHART_CUTS: Tuple[str, ...] = ("time_period", "hour", "month")

# LOW_RIDERSHIP_MEASURE value -> the per-trip column it tests.
LOW_RIDERSHIP_MEASURES: Dict[str, str] = {
    "pass_per_hour": "pass_per_hour",
    "boardings": "avg_daily_boardings",
}

WEEKDAY_NAMES: Tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

MINUTES_PER_DAY: int = 24 * 60
BLANK_LABEL: str = "(blank)"
UNCLASSIFIED: str = "UNCLASSIFIED"

# Per-door APC count columns summed into total boardings / alightings.
BOARDING_COLUMNS: Tuple[str, ...] = ("boarding_1", "boarding_2")
ALIGHTING_COLUMNS: Tuple[str, ...] = ("alighting_1", "alighting_2")

# trips_performed columns carried onto each stop visit (where present).
TRIP_ATTRIBUTE_COLUMNS: Tuple[str, ...] = (
    "route_id",
    "direction_id",
    "route_type_agency",
    "trip_id_scheduled",
    "schedule_trip_start",
    "schedule_trip_end",
    "actual_trip_start",
    "actual_trip_end",
)

# Columns used as group keys; blanks in them are reported as BLANK_LABEL.
GROUP_KEY_COLUMNS: Tuple[str, ...] = (
    "route_id",
    "direction_id",
    "route_type_agency",
    "stop_id",
    "trip_id",
)

RIDERSHIP_SUBDIR: str = "ridership"
MAX_LOAD_SUBDIR: str = "max_load"
SERVICE_CUT_SUBDIR: str = "service_cut_inputs"
CHARTS_SUBDIR: str = "charts"
MAX_LOAD_BY_TRIP_FILENAME: str = "max_load_by_performed_trip.csv"
LOW_RIDERSHIP_FILENAME: str = "low_ridership_trips.csv"
DATE_CLASSIFICATION_FILENAME: str = "date_classification.csv"
TRIP_COVERAGE_FILENAME: str = "trip_coverage.csv"
RUN_LOG_FILENAME: str = "ridership_from_tides_runlog.txt"
RUN_LOG_TITLE: str = "RIDERSHIP FROM TIDES RUN LOG"

# The CONFIGURATION placeholders, kept here so an edited path is never mistaken
# for one (comparing against the settings themselves rejects every edited path).
PLACEHOLDER_PATHS: frozenset[str] = frozenset(
    {
        r"Path\To\Your\stop_visits.csv",
        r"Path\To\Your\trips_performed.csv",
        r"Path\To\Your\Output_Folder",
    }
)

# date_classification.csv columns, plus the two internal ones dropped before writing.
CLASSIFICATION_COLUMNS: Tuple[str, ...] = (
    "service_date",
    "weekday",
    "day_type",
    "day_type_source",
    "gtfs_feed",
    "gtfs_services",
    "gtfs_service_labels",
    "revenue_trips",
    "canceled_trips",
    "trips_run",
    "trips_checked_against_gtfs",
    "trips_not_scheduled",
    "trips_not_in_gtfs",
    "trips_scheduled",
    "trips_without_record",
    "share_without_record",
    "visits_missing_counts",
    "trips_missing_counts",
    "duplicate_visits_dropped",
    "conflicting_visits_dropped",
    "flagged",
    "flag_reason",
    "_stamp",
    "_day_types",
)

# Raised when no stop visit joins an in-service trip.
NO_MATCH_MESSAGE: str = (
    "No stop visits matched an in-service trip in trips_performed; check that the two "
    "files cover the same service dates and trip_id_performed values."
)

# MISSING_COUNTS choices.
MISSING_COUNTS_CHOICES: Tuple[str, ...] = ("drop_trip", "drop_visit", "zero")

# Columns that identify one stop visit (the trip_stop_sequence is optional in
# some exports; without it only exact duplicates are removed).
VISIT_KEY: Tuple[str, ...] = ("service_date", "trip_id_performed", "trip_stop_sequence")

# A GTFS service is a regular service for a weekday when it runs on at least
# this share of that weekday's dates between its first and last service date.
REGULAR_WEEKDAY_SHARE: float = 0.5

# Chart styling: series hues and neutral ink from the repo's chart palette.
_SERIES_COLORS: Tuple[str, ...] = ("#2a78d6", "#e08b2c")
_INK_COLOR: str = "#52514e"
_GRID_COLOR: str = "#e3e2de"
# Status red for below-threshold trips and the threshold line; never the only
# encoding (the dashed line and the legend carry the same meaning).
_FLAG_COLOR: str = "#d03b3b"

# =============================================================================
# ERRORS & SETTINGS
# =============================================================================


class TimePeriodError(ValueError):
    """Raised when the time periods are malformed or do not cover the day exactly once."""


class SettingsError(ValueError):
    """Raised when a setting (day types, dates, grain flags, measure) is unusable."""


class InputDataError(ValueError):
    """Raised when the TIDES tables cannot support the requested exports."""


class PeriodSpec(NamedTuple):
    """A time period as written, before its times are checked."""

    name: str
    start: str
    end: str
    where: str  # where it was written, for error messages


class TimePeriod(NamedTuple):
    """A checked time period in minutes since midnight.

    ``start`` runs 0-1439 and ``end`` runs 1-1440. A period whose ``end`` is not
    after its ``start`` wraps past midnight.
    """

    name: str
    start: int
    end: int

    @property
    def minutes(self) -> int:
        """Length of the period in minutes."""
        if self.end > self.start:
            return self.end - self.start
        return self.end + MINUTES_PER_DAY - self.start

    @property
    def span(self) -> str:
        """The period's window as ``HH:MM-HH:MM``."""
        return f"{_clock(self.start)}-{_clock(self.end)}"


class RunSettings(NamedTuple):
    """Resolved settings for one run.

    ``None`` for ``levels``, ``time_cuts`` or ``day_types`` means "take them from
    the CONFIGURATION block" (``EXPORT_LEVELS``, ``EXPORT_TIME_CUTS``, ``DAY_TYPES``).
    """

    stop_visits_path: Path
    trips_performed_path: Path
    output_dir: Path
    periods: Sequence[TimePeriod]
    periods_source: str = "TIME_PERIODS in the CONFIGURATION block"
    levels: Optional[Sequence[str]] = None
    time_cuts: Optional[Sequence[str]] = None
    export_max_load: bool = EXPORT_MAX_LOAD
    vehicle_capacity: int = VEHICLE_CAPACITY
    day_types: Optional[Mapping[str, Sequence[str]]] = None
    gtfs_paths: Sequence[str] = GTFS_PATHS
    holidays: Sequence[dt.date] = ()
    holiday_day_type: str = HOLIDAY_DAY_TYPE
    start_date: Optional[dt.date] = None
    end_date: Optional[dt.date] = None
    time_columns: Sequence[str] = TIME_COLUMNS
    cutover_hour: int = LATE_NIGHT_CUTOVER_HOUR
    routes_to_include: Sequence[str] = ROUTES_TO_INCLUDE
    routes_to_exclude: Sequence[str] = ROUTES_TO_EXCLUDE
    max_unscheduled_share: float = MAX_UNSCHEDULED_SHARE
    max_canceled_share: float = MAX_CANCELED_SHARE
    max_unrecorded_share: float = MAX_UNRECORDED_SHARE
    max_trip_unrecorded_share: float = MAX_TRIP_UNRECORDED_SHARE
    exclude_flagged_dates: bool = EXCLUDE_FLAGGED_DATES
    missing_counts: str = MISSING_COUNTS
    low_ridership_measure: str = LOW_RIDERSHIP_MEASURE
    low_ridership_threshold: float = LOW_RIDERSHIP_THRESHOLD
    export_service_cut_tables: bool = EXPORT_SERVICE_CUT_TRIP_TABLES
    export_charts: bool = EXPORT_CHARTS
    chart_levels: Sequence[str] = CHART_LEVELS
    require_run_log: bool = REQUIRE_RUN_LOG


class RunResult(NamedTuple):
    """Tables built by one run (each also written to disk)."""

    ridership: Dict[Tuple[str, str], pd.DataFrame]
    max_load: Dict[Tuple[str, str], pd.DataFrame]
    max_load_by_trip: pd.DataFrame
    trip_rows: pd.DataFrame
    service_cut_tables: Dict[str, pd.DataFrame]
    date_classification: pd.DataFrame
    trip_coverage: pd.DataFrame
    files: List[Path]


# =============================================================================
# CANONICAL HELPERS (copied verbatim from utils/ — see CONTRIBUTING.md)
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


def minutes_to_hhmm(minutes: Optional[float], missing: str = "") -> str:
    """Convert minutes past midnight to a zero-padded ``HH:MM`` string.

    GTFS service days may exceed 24 hours, so values of 1440 minutes or more
    format with hours >= 24 (e.g. ``1590`` -> ``"26:30"``).

    Args:
        minutes: Minutes since midnight (may be fractional; rounded to the
            nearest minute). ``None`` and NaN yield ``missing``.
        missing: String returned for missing values, e.g. ``""`` or a
            sentinel such as ``"–"``.

    Returns:
        Zero-padded ``HH:MM`` string, or ``missing`` when *minutes* is
        ``None``/NaN.
    """
    if minutes is None or pd.isna(minutes):
        return missing
    hours, mins = divmod(int(round(minutes)), 60)
    return f"{hours:02d}:{mins:02d}"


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


def load_gtfs_data(
    gtfs_path: str,
    files: Optional[Sequence[str]] = None,
    dtype: str | type[str] | Mapping[str, Any] = str,
    logger: Optional[logging.Logger] = None,
) -> dict[str, pd.DataFrame]:
    """Load one or more GTFS text files into memory.

    Args:
        gtfs_path: Absolute or relative path to the folder containing the
            GTFS feed, or to a ``.zip`` archive of it — the form GTFS
            producers and most open-data portals distribute feeds in. Zip
            members may sit at the archive root or nested one level inside
            a single wrapper folder; both layouts are handled.
        files: Explicit sequence of file names to load. If ``None``,
            the standard 13 GTFS text files are attempted.
        dtype: Value forwarded to :pyfunc:`pandas.read_csv(dtype=…)` to
            control column dtypes. Supply a mapping for per-column dtypes.
        logger: Logger for progress messages. Defaults to this module's
            logger (``logging.getLogger(__name__)``) rather than the root
            logger, so callers keep control of handler configuration.

    Returns:
        Mapping of file stem → :class:`pandas.DataFrame`; for example,
        ``data["trips"]`` holds the parsed *trips.txt* table.

    Raises:
        OSError: Path missing, one of *files* not present in the feed, or
            an OS-level failure while reading a file.
        ValueError: *gtfs_path* is neither a directory nor a valid ``.zip``
            file, a requested file matches more than one location inside
            the zip, a file is empty, or the CSV parser fails.

    Notes:
        All columns default to ``str`` to avoid pandas’ type-inference
        pitfalls (e.g. leading zeros in IDs).
    """
    log = logger if logger is not None else logging.getLogger(__name__)

    if not os.path.exists(gtfs_path):
        raise OSError(f"The path '{gtfs_path}' does not exist.")

    if files is None:
        files = (
            "agency.txt",
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
            "calendar.txt",
            "calendar_dates.txt",
            "fare_attributes.txt",
            "fare_rules.txt",
            "feed_info.txt",
            "frequencies.txt",
            "shapes.txt",
            "transfers.txt",
        )

    is_zip = os.path.isfile(gtfs_path) and gtfs_path.lower().endswith(".zip")
    if not is_zip and not os.path.isdir(gtfs_path):
        raise ValueError(f"'{gtfs_path}' is neither a directory nor a .zip file.")

    archive: zipfile.ZipFile | None = None
    members_by_name: dict[str, list[str]] = {}
    if is_zip:
        try:
            archive = zipfile.ZipFile(gtfs_path)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"'{gtfs_path}' is not a valid zip archive.") from exc
        for name in archive.namelist():
            members_by_name.setdefault(os.path.basename(name), []).append(name)

    try:
        missing: list[str] = []
        ambiguous: list[str] = []
        resolved: dict[str, str] = {}
        for file_name in files:
            if archive is None:
                if not os.path.exists(os.path.join(gtfs_path, file_name)):
                    missing.append(file_name)
                continue
            candidates = members_by_name.get(file_name, [])
            if not candidates:
                missing.append(file_name)
            elif len(candidates) > 1:
                ambiguous.append(file_name)
            else:
                resolved[file_name] = candidates[0]

        if ambiguous:
            raise ValueError(
                f"Ambiguous GTFS files in '{gtfs_path}' (found in multiple "
                f"locations): {', '.join(ambiguous)}"
            )
        if missing:
            raise OSError(f"Missing GTFS files in '{gtfs_path}': {', '.join(missing)}")

        data: dict[str, pd.DataFrame] = {}
        for file_name in files:
            key = file_name.replace(".txt", "")
            try:
                if archive is None:
                    df = pd.read_csv(
                        os.path.join(gtfs_path, file_name), dtype=dtype, low_memory=False
                    )
                else:
                    with archive.open(resolved[file_name]) as handle:
                        df = pd.read_csv(handle, dtype=dtype, low_memory=False)
                data[key] = df
                log.info("Loaded %s (%d records).", file_name, len(df))

            except pd.errors.EmptyDataError as exc:
                raise ValueError(f"File '{file_name}' in '{gtfs_path}' is empty.") from exc

            except pd.errors.ParserError as exc:
                raise ValueError(f"Parser error in '{file_name}' in '{gtfs_path}': {exc}") from exc

        return data
    finally:
        if archive is not None:
            archive.close()


@contextmanager
def open_gtfs_file(
    gtfs_path: str | os.PathLike[str], file_name: str
) -> Generator[IO[bytes], None, None]:
    """Open one GTFS text file from a feed folder or a ``.zip`` of the feed.

    The counterpart of :func:`load_gtfs_data` for scripts that read a file with
    their own options (``pandas.read_csv`` with ``usecols`` or
    ``keep_default_na=False``, or the :mod:`csv` module), so they accept a
    zipped feed without extracting it. Zip members are found the way
    :func:`load_gtfs_data` finds them: at the archive root or inside a single
    wrapper folder.

    Args:
        gtfs_path: Folder containing the GTFS feed, or a ``.zip`` archive of it.
        file_name: GTFS file to open, e.g. ``"stops.txt"``.

    Yields:
        A binary file handle. ``pandas.read_csv`` reads it directly; wrap it in
        :class:`io.TextIOWrapper` for the :mod:`csv` module.

    Raises:
        FileNotFoundError: *gtfs_path* does not exist, or the feed has no
            *file_name*.
        ValueError: *gtfs_path* is neither a directory nor a valid ``.zip``
            file, or *file_name* is found in more than one place in the zip.
    """
    path = os.fspath(gtfs_path)
    if os.path.isdir(path):
        file_path = os.path.join(path, file_name)
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"Missing GTFS file in '{path}': {file_name}")
        with open(file_path, "rb") as handle:
            yield handle
        return

    if not os.path.exists(path):
        raise FileNotFoundError(f"The path '{path}' does not exist.")
    if not (os.path.isfile(path) and path.lower().endswith(".zip")):
        raise ValueError(f"'{path}' is neither a directory nor a .zip file.")
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"'{path}' is not a valid zip archive.") from exc
    with archive:
        matches = [name for name in archive.namelist() if os.path.basename(name) == file_name]
        if not matches:
            raise FileNotFoundError(f"Missing GTFS file in '{path}': {file_name}")
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous GTFS file in '{path}' (found in multiple locations): {file_name}"
            )
        with archive.open(matches[0]) as handle:
            yield handle


def expand_service_active_dates(
    calendar_df: Optional[pd.DataFrame],
    calendar_dates_df: Optional[pd.DataFrame] = None,
    max_days_per_service: int = 1830,
    today: Optional[dt.date] = None,
) -> dict[str, set[dt.date]]:
    """Expand each service_id into its real set of active calendar dates.

    Builds the base date set from each ``calendar.txt`` row (day-of-week
    pattern × ``start_date``–``end_date`` range), then applies
    ``calendar_dates.txt`` exceptions (``exception_type`` 1 adds a date,
    2 removes it). Handles calendar_dates-only feeds (*calendar_df* empty or
    ``None``), redundant additions, and fully negated base patterns — the
    returned sets reflect only the dates a service truly operates.

    Rows with unparseable or reversed dates are skipped with a warning.
    A date range longer than *max_days_per_service* (a common placeholder
    pattern, e.g. 2000–2099) is clamped to a window of that length centred
    on *today* and logged, so expansion stays fast and downstream per-year
    statistics stay meaningful. A range lying entirely outside that window
    is skipped with an explicit warning rather than silently expanding to
    nothing.

    Args:
        calendar_df: Parsed ``calendar.txt``, or ``None`` if the feed has
            none. Expected columns: ``service_id``, the seven day-of-week
            flags, ``start_date``, ``end_date``.
        calendar_dates_df: Parsed ``calendar_dates.txt`` or ``None``.
            Expected columns: ``service_id``, ``date``, ``exception_type``.
        max_days_per_service: Longest date range expanded per service before
            clamping kicks in. The default (1830 ≈ 5 years) is far beyond
            any real service span but well short of placeholder ranges.
        today: Anchor date for clamping oversized ranges. Defaults to the
            current date; pass a fixed date for deterministic tests.

    Returns:
        Mapping of ``service_id`` (as ``str``) to the set of dates the
        service operates. Services whose dates never parse map to an empty
        set rather than being dropped, so callers can report them.

    Raises:
        ValueError: If *calendar_df* is provided but lacks ``service_id``,
            ``start_date``, or ``end_date`` columns.
    """
    day_cols = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    anchor = dt.date.today() if today is None else today
    active: dict[str, set[dt.date]] = {}

    if calendar_df is not None and not calendar_df.empty:
        required = {"service_id", "start_date", "end_date"}
        missing = required - set(calendar_df.columns)
        if missing:
            raise ValueError(f"calendar.txt is missing required column(s): {sorted(missing)}")
        for _, row in calendar_df.iterrows():
            sid = str(row["service_id"]).strip()
            try:
                start = dt.datetime.strptime(str(row["start_date"]).strip(), "%Y%m%d").date()
                end = dt.datetime.strptime(str(row["end_date"]).strip(), "%Y%m%d").date()
            except ValueError:
                logging.warning("Service %s: unparseable start/end date — skipping row.", sid)
                active.setdefault(sid, set())
                continue
            if end < start:
                logging.warning(
                    "Service %s: end_date %s precedes start_date %s — skipping row.",
                    sid,
                    end,
                    start,
                )
                active.setdefault(sid, set())
                continue
            if (end - start).days + 1 > max_days_per_service:
                half = max_days_per_service // 2
                clamped_start = max(start, anchor - dt.timedelta(days=half))
                clamped_end = min(end, anchor + dt.timedelta(days=half))
                if clamped_end < clamped_start:
                    logging.warning(
                        "Service %s: date range %s–%s lies entirely outside the expansion "
                        "window %s–%s around %s — skipping row.",
                        sid,
                        start,
                        end,
                        anchor - dt.timedelta(days=half),
                        anchor + dt.timedelta(days=half),
                        anchor,
                    )
                    active.setdefault(sid, set())
                    continue
                logging.warning(
                    "Service %s: date range %s–%s looks like a placeholder; "
                    "clamping expansion to %s–%s.",
                    sid,
                    start,
                    end,
                    clamped_start,
                    clamped_end,
                )
                start, end = clamped_start, clamped_end
            pattern = [str(row.get(c, "0")).strip() == "1" for c in day_cols]
            dates = active.setdefault(sid, set())
            d = start
            while d <= end:
                if pattern[d.weekday()]:
                    dates.add(d)
                d += dt.timedelta(days=1)

    if calendar_dates_df is not None and not calendar_dates_df.empty:
        bad_rows = 0
        for _, row in calendar_dates_df.iterrows():
            sid = str(row["service_id"]).strip()
            try:
                d = dt.datetime.strptime(str(row["date"]).strip(), "%Y%m%d").date()
            except ValueError:
                bad_rows += 1
                continue
            etype = str(row.get("exception_type", "")).strip()
            dates = active.setdefault(sid, set())
            if etype == "1":
                dates.add(d)
            elif etype == "2":
                dates.discard(d)
            else:
                bad_rows += 1
        if bad_rows:
            logging.warning(
                "calendar_dates.txt: skipped %d row(s) with unparseable date/exception_type.",
                bad_rows,
            )

    return active


def classify_service_ids(
    active_dates: Mapping[str, set[dt.date]],
    holiday_max_days_per_year: float = 25.0,
    dow_share: float = 0.80,
    holidays: Optional[set[dt.date]] = None,
) -> dict[str, set[str]]:
    """Classify each service_id by its real active-date pattern.

    A service operating at or below *holiday_max_days_per_year* is labelled
    ``Holiday`` — this catches holiday-only services regardless of what
    their day-of-week columns claim (scheduling-software exports often stamp
    a weekday pattern on a service that really runs five days a year).
    Otherwise, day-of-week shares of the active dates determine the labels.

    The annual rate alone cannot tell a holiday service from any other rarely
    used one (a one-day special event, a single-date exception). Pass
    *holidays* to check: a low-rate service with none of its active dates in
    that set is labelled ``Special`` instead of ``Holiday``.

    Args:
        active_dates: Output of :func:`expand_service_active_dates`.
        holiday_max_days_per_year: Services active at or below this annual
            rate are labelled ``Holiday`` (or ``Special``; see *holidays*).
        dow_share: Minimum fraction of active dates on a day-of-week bucket
            (Mon–Fri, Saturday, Sunday) to earn that bucket's label.
        holidays: Optional set of holiday dates, e.g. from
            ``federal_holidays_observed``. When given, a low-rate service
            earns ``Holiday`` only if at least one of its active dates is in
            this set, and ``Special`` otherwise. When ``None`` (the
            default), every low-rate service is labelled ``Holiday``.

    Returns:
        Mapping of ``service_id`` to a set of labels drawn from
        ``{"Weekday", "Saturday", "Sunday", "Holiday", "Special"}``
        (``Special`` only when *holidays* is given). A service with no
        active dates maps to an empty set.
    """
    result: dict[str, set[str]] = {}
    for sid, dates in active_dates.items():
        if not dates:
            result[sid] = set()
            logging.info("Service %s: empty (0 active dates).", sid)
            continue
        span_days = (max(dates) - min(dates)).days + 1
        per_year = len(dates) / max(span_days / 365.25, 0.1)
        labels: set[str] = set()
        if per_year <= holiday_max_days_per_year:
            if holidays is None or not dates.isdisjoint(holidays):
                labels.add("Holiday")
            else:
                labels.add("Special")
        else:
            n = len(dates)
            wd = sum(1 for d in dates if d.weekday() < 5)
            sat = sum(1 for d in dates if d.weekday() == 5)
            sun = sum(1 for d in dates if d.weekday() == 6)
            if wd / n >= dow_share:
                labels.add("Weekday")
            if sat / n >= dow_share:
                labels.add("Saturday")
            if sun / n >= dow_share:
                labels.add("Sunday")
            if not labels:
                if wd > 0:
                    labels.add("Weekday")
                if sat > 0:
                    labels.add("Saturday")
                if sun > 0:
                    labels.add("Sunday")
        result[sid] = labels
        logging.info(
            "Service %s -> %s (%d dates, %.1f/yr).",
            sid,
            sorted(labels),
            len(dates),
            per_year,
        )
    return result


# =============================================================================
# TIME PERIODS
# =============================================================================

_CLOCK_RE = re.compile(r"(\d{1,2}):(\d{2})")
_SPEC_RE = re.compile(r"(?P<name>[^=]*?)\s*=\s*(?P<start>[^\s\-–]+)\s*[-–]\s*(?P<end>[^\s\-–]+)")


def _clock(minutes: int) -> str:
    """Format minutes since midnight as ``HH:MM`` (1440 becomes ``24:00``)."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_clock(text: str, *, is_end: bool) -> int:
    """Return minutes since midnight for a 24-hour ``HH:MM`` string.

    Args:
        text: The time as written.
        is_end: Whether this is a period's end time (only an end may be
            ``24:00``).

    Returns:
        Minutes since midnight, 0-1440.

    Raises:
        ValueError: With a short reason if the time is malformed or out of range.
    """
    match = _CLOCK_RE.fullmatch(text.strip())
    if match is None:
        raise ValueError(f"{text.strip()!r} is not a 24-hour HH:MM time")
    hours, minutes = int(match.group(1)), int(match.group(2))
    if minutes > 59 or hours > 24 or (hours == 24 and minutes > 0):
        raise ValueError(f"{text.strip()!r} is outside 00:00-24:00")
    if hours == 24 and not is_end:
        raise ValueError("a period cannot start at 24:00 (use 00:00)")
    return hours * 60 + minutes


def minute_mask(period: TimePeriod) -> np.ndarray:
    """Return a 1440-long boolean array that is True for the minutes in *period*."""
    mask = np.zeros(MINUTES_PER_DAY, dtype=bool)
    if period.end > period.start:
        mask[period.start : period.end] = True
    else:
        mask[period.start :] = True
        mask[: period.end] = True
    return mask


def _runs(mask: np.ndarray) -> List[Tuple[int, int]]:
    """Return the ``(start, end)`` minute ranges where *mask* is True.

    The day is treated as a circle, so a run that crosses midnight comes back as
    one range whose end is earlier than its start.
    """
    if mask.all():
        return [(0, MINUTES_PER_DAY)]
    edges = np.diff(np.concatenate(([0], mask.astype(int), [0])))
    runs = list(zip(np.flatnonzero(edges == 1).tolist(), np.flatnonzero(edges == -1).tolist()))
    if len(runs) > 1 and runs[0][0] == 0 and runs[-1][1] == MINUTES_PER_DAY:
        runs = [(runs[-1][0], runs[0][1]), *runs[1:-1]]
    return runs


def find_coverage_problems(periods: Sequence[TimePeriod]) -> List[str]:
    """Describe every gap and overlap in *periods* across the 24-hour clock.

    Args:
        periods: Time periods whose individual times are already valid.

    Returns:
        One message per uncovered range and per overlapping pair of periods;
        empty when the periods cover every minute exactly once.
    """
    masks = [minute_mask(p) for p in periods]
    covered = np.zeros(MINUTES_PER_DAY, dtype=int)
    for mask in masks:
        covered += mask
    problems = [f"no period covers {_clock(s)}-{_clock(e)}" for s, e in _runs(covered == 0)]
    for (first, first_mask), (second, second_mask) in itertools.combinations(
        zip(periods, masks), 2
    ):
        for s, e in _runs(first_mask & second_mask):
            problems.append(
                f"{first.name!r} ({first.span}) and {second.name!r} ({second.span}) "
                f"overlap at {_clock(s)}-{_clock(e)}"
            )
    return problems


def _problem_report(header: str, problems: Sequence[str]) -> str:
    """Join *problems* under *header* as an indented bullet list."""
    return "\n".join([header, *(f"  - {p}" for p in problems)])


def build_time_periods(specs: Sequence[PeriodSpec], source: str) -> List[TimePeriod]:
    """Check *specs* and return them as time periods that cover the day exactly once.

    Every problem found is reported together: blank or repeated names
    (case-insensitive), malformed or out-of-range times, zero-length periods,
    and then, once every period reads cleanly, each gap and overlap.

    Args:
        specs: The time periods as written.
        source: Where they came from, for the error message.

    Returns:
        The periods in the order given.

    Raises:
        TimePeriodError: If any check fails.
    """
    if not specs:
        raise TimePeriodError(f"No time periods were given ({source}).")
    problems: List[str] = []
    periods: List[TimePeriod] = []
    seen: Dict[str, str] = {}
    for spec in specs:
        name = spec.name.strip()
        if not name:
            problems.append(f"{spec.where}: the period name is blank")
            continue
        if name.casefold() in seen:
            problems.append(
                f"{spec.where}: the name {name!r} is already used ({seen[name.casefold()]})"
            )
            continue
        seen[name.casefold()] = spec.where
        try:
            start = _parse_clock(spec.start, is_end=False)
            end = _parse_clock(spec.end, is_end=True)
        except ValueError as exc:
            problems.append(f"{spec.where}: period {name!r}: {exc}")
            continue
        if start == end:
            problems.append(
                f"{spec.where}: period {name!r} starts and ends at {spec.start.strip()}; "
                "to cover the whole day use 00:00 - 24:00"
            )
            continue
        periods.append(TimePeriod(name, start, end or MINUTES_PER_DAY))
    if not problems:
        problems = find_coverage_problems(periods)
    if problems:
        raise TimePeriodError(
            _problem_report(f"The time periods from {source} are not usable:", problems)
            + "\nTime periods must use 24-hour HH:MM times and, together, cover every "
            "minute of the day exactly once. Fix them and run again."
        )
    return periods


def specs_from_mapping(mapping: Mapping[str, Sequence[str]]) -> List[PeriodSpec]:
    """Read the inline ``TIME_PERIODS`` mapping into period specs.

    Args:
        mapping: ``{name: (start, end)}`` as in the CONFIGURATION block.

    Returns:
        One spec per entry, in mapping order.

    Raises:
        TimePeriodError: If an entry is not a ``(start, end)`` pair.
    """
    specs: List[PeriodSpec] = []
    for name, window in mapping.items():
        where = f"TIME_PERIODS[{name!r}]"
        if not isinstance(window, (tuple, list)) or len(window) != 2:
            raise TimePeriodError(
                f'{where} must be a (start, end) pair such as ("06:00", "09:00"), not {window!r}.'
            )
        specs.append(PeriodSpec(str(name), str(window[0]), str(window[1]), where))
    return specs


def parse_period_spec(text: str, where: str) -> PeriodSpec:
    """Parse one ``NAME = HH:MM - HH:MM`` line or ``NAME=HH:MM-HH:MM`` flag.

    Args:
        text: The period as written.
        where: Where it was written, for error messages.

    Returns:
        The unchecked period spec.

    Raises:
        TimePeriodError: If *text* is not in that form.
    """
    match = _SPEC_RE.fullmatch(text.strip())
    if match is None:
        raise TimePeriodError(f"{where}: expected NAME = HH:MM - HH:MM, got {text.strip()!r}")
    return PeriodSpec(match["name"], match["start"], match["end"], where)


def load_time_periods_file(path: Path) -> List[PeriodSpec]:
    """Read a time-periods text file (one ``NAME = HH:MM - HH:MM`` per line).

    Blank lines and anything after ``#`` are ignored.

    Args:
        path: The text file.

    Returns:
        One spec per period line, in file order.

    Raises:
        TimePeriodError: If the file cannot be read, a line is not in that
            form, or the file lists no periods.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise TimePeriodError(f"Could not read the time-periods file '{path}': {exc}") from exc
    specs: List[PeriodSpec] = []
    problems: List[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            specs.append(parse_period_spec(line, f"line {number}"))
        except TimePeriodError as exc:
            problems.append(str(exc))
    if problems:
        raise TimePeriodError(
            _problem_report(f"Could not read the time-periods file '{path}':", problems)
        )
    if not specs:
        raise TimePeriodError(f"The time-periods file '{path}' lists no periods.")
    return specs


def resolve_time_periods(
    cli_periods: Optional[Sequence[str]],
    periods_file: Optional[str],
    inline: Mapping[str, Sequence[str]],
) -> Tuple[List[TimePeriod], str]:
    """Pick the time periods to use and check them.

    Precedence: ``--time-period`` flags, then the time-periods file, then the
    inline ``TIME_PERIODS`` mapping.

    Args:
        cli_periods: ``NAME=HH:MM-HH:MM`` strings from the command line, if any.
        periods_file: Path to a time-periods text file, if any.
        inline: The ``TIME_PERIODS`` mapping.

    Returns:
        The checked periods and a description of where they came from.

    Raises:
        TimePeriodError: If the chosen periods fail any check.
    """
    if cli_periods:
        if periods_file:
            logging.info("Using --time-period flags; ignoring time-periods file %s.", periods_file)
        source = "the --time-period flags"
        specs = [parse_period_spec(v, f"--time-period {v!r}") for v in cli_periods]
    elif periods_file:
        path = Path(periods_file).expanduser()
        source = f"time-periods file '{path}'"
        specs = load_time_periods_file(path)
    else:
        source = "TIME_PERIODS in the CONFIGURATION block"
        specs = specs_from_mapping(inline)
    return build_time_periods(specs, source), source


def format_period(period: TimePeriod) -> str:
    """Format *period* as a time-periods file line (``NAME = HH:MM - HH:MM``)."""
    return f"{period.name} = {_clock(period.start)} - {_clock(period.end)}"


def period_lookup(periods: Sequence[TimePeriod]) -> np.ndarray:
    """Return a 1440-long array giving the period name for each minute of the day."""
    lookup = np.full(MINUTES_PER_DAY, None, dtype=object)
    for period in periods:
        lookup[minute_mask(period)] = period.name
    return lookup


# =============================================================================
# OTHER SETTINGS
# =============================================================================


def resolve_flags(flags: Mapping[str, bool], known: Sequence[str], setting: str) -> List[str]:
    """Return the names switched on in a ``{name: bool}`` flag mapping, in *known* order.

    Args:
        flags: The flag mapping (an entry left out counts as off).
        known: Every valid name, in output order.
        setting: The setting's name, for error messages.

    Returns:
        The names whose flag is True.

    Raises:
        SettingsError: If the mapping names an unknown entry or switches everything off.
    """
    unknown = [str(k) for k in flags if k not in known]
    if unknown:
        raise SettingsError(
            f"{setting} has unknown entries: {', '.join(unknown)}. Known: {', '.join(known)}."
        )
    chosen = [name for name in known if flags.get(name, False)]
    if not chosen:
        raise SettingsError(f"{setting} switches every entry off; nothing would be exported.")
    return chosen


def check_names(values: Sequence[str], known: Sequence[str], setting: str) -> List[str]:
    """Check a list of names against *known* and return it in *known* order.

    Args:
        values: The names given.
        known: Every valid name, in output order.
        setting: The setting's name, for error messages.

    Returns:
        The given names, de-duplicated and in *known* order.

    Raises:
        SettingsError: If a name is unknown or the list is empty.
    """
    unknown = [str(v) for v in values if v not in known]
    if unknown:
        raise SettingsError(
            f"{setting} has unknown entries: {', '.join(unknown)}. Known: {', '.join(known)}."
        )
    chosen = [name for name in known if name in set(values)]
    if not chosen:
        raise SettingsError(f"{setting} is empty; nothing would be exported.")
    return chosen


def build_day_types(
    mapping: Mapping[str, Sequence[str]], holiday_day_type: str = HOLIDAY_DAY_TYPE
) -> Dict[str, Tuple[int, ...]]:
    """Check ``DAY_TYPES`` and return each day type's weekday numbers (Monday = 0).

    Args:
        mapping: ``{name: weekdays}``; weekdays are full English names or their
            three-letter abbreviations, in any case. A single name may be given
            as a plain string.
        holiday_day_type: The holiday day type's name, which no entry may reuse.

    Returns:
        ``{name: weekday numbers}`` in the order given.

    Raises:
        SettingsError: Listing every problem found (blank or repeated names, an
            unknown weekday, an entry with no weekdays, or an empty mapping).
    """
    problems: List[str] = []
    out: Dict[str, Tuple[int, ...]] = {}
    lookup: Dict[str, int] = {}
    for number, day in enumerate(WEEKDAY_NAMES):
        lookup[day.casefold()] = number
        lookup[day[:3].casefold()] = number
    for raw_name, days in mapping.items():
        name = str(raw_name).strip()
        where = f"DAY_TYPES[{raw_name!r}]"
        if not name:
            problems.append(f"{where}: the day type name is blank")
            continue
        taken = {n.casefold() for n in out} | {holiday_day_type.strip().casefold()}
        if name.casefold() in taken:
            problems.append(f"{where}: the name {name!r} is already used")
            continue
        entries = [days] if isinstance(days, str) else list(days)
        numbers: List[int] = []
        for entry in entries:
            key = str(entry).strip().casefold()
            if key not in lookup:
                problems.append(f"{where}: {entry!r} is not a weekday name")
                continue
            numbers.append(lookup[key])
        if not entries:
            problems.append(f"{where} lists no weekdays")
        out[name] = tuple(sorted(set(numbers)))
    if not mapping:
        problems.append("DAY_TYPES is empty")
    if problems:
        raise SettingsError(_problem_report("DAY_TYPES is not usable:", problems))
    return out


def parse_iso_dates(values: Iterable[str], setting: str) -> List[dt.date]:
    """Parse ``YYYY-MM-DD`` strings, reporting every unreadable one together.

    Args:
        values: The dates as written.
        setting: The setting's name, for error messages.

    Returns:
        The parsed dates, sorted and de-duplicated.

    Raises:
        SettingsError: If any value is not a ``YYYY-MM-DD`` date.
    """
    dates: set[dt.date] = set()
    problems: List[str] = []
    for value in values:
        text = str(value).strip()
        try:
            dates.add(dt.date.fromisoformat(text))
        except ValueError:
            problems.append(f"{text!r} is not a YYYY-MM-DD date")
    if problems:
        raise SettingsError(_problem_report(f"{setting} is not usable:", problems))
    return sorted(dates)


def parse_optional_date(value: Optional[str], setting: str) -> Optional[dt.date]:
    """Parse one optional ``YYYY-MM-DD`` setting (``None`` or blank stays ``None``).

    Args:
        value: The date as written, or ``None``.
        setting: The setting's name, for error messages.

    Returns:
        The date, or ``None``.

    Raises:
        SettingsError: If the value is not a ``YYYY-MM-DD`` date.
    """
    if value is None or not str(value).strip():
        return None
    return parse_iso_dates([str(value)], setting)[0]


# =============================================================================
# LOADING & JOINING
# =============================================================================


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


def load_tides_csv(path: Path, table: str, keep_text: bool = False) -> pd.DataFrame:
    """Read TIDES CSV or Parquet with every column as text.

    Args:
        path: The CSV or Parquet file.
        table: The table's name, for error messages.
        keep_text: Treat only empty fields as blank, keeping placeholder text
            such as ``n/a`` or ``NULL`` (which pandas would otherwise blank), so
            a count column holding it reads as a missing count, not a blank door.

    Returns:
        The table, all columns as strings.

    Raises:
        InputDataError: If the file is empty or cannot be read.
    """
    if path.suffix.casefold() == ".parquet":
        try:
            return _parquet_frame(path, keep_text)
        except ValueError as exc:
            raise InputDataError(f"Could not read {table}: {exc}") from exc
    try:
        if keep_text:
            return pd.read_csv(
                path, dtype=str, low_memory=False, keep_default_na=False, na_values=[""]
            )
        return pd.read_csv(path, dtype=str, low_memory=False)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeError) as exc:
        raise InputDataError(f"Could not read {table} from '{path}': {exc}") from exc


def tides_input_files(path: Path, pattern: str, table: str) -> List[Path]:
    """Return the files to read for one table: *path* itself, or its folder's matches.

    Args:
        path: A CSV or Parquet file, or a folder of them.
        pattern: ``fnmatch`` filename pattern for a folder, compared without regard
            to case; subfolders are not searched.
        table: The table's name, for messages.

    Returns:
        The files in name order, compared without the extension.

    Raises:
        InputDataError: If a folder holds no matching file.
    """
    if not path.is_dir():
        return [path]
    wanted = pattern.casefold()
    patterns = {wanted}
    if wanted in {"*stop_visits*.csv", "*trips_performed*.csv"}:
        patterns.add(wanted[:-4] + ".parquet")
    files = sorted(
        (
            p
            for p in path.iterdir()
            if p.is_file() and any(fnmatch.fnmatch(p.name.casefold(), item) for item in patterns)
        ),
        # By stem first, so "x.csv" comes before a re-download "x (1).csv".
        key=lambda p: (p.stem.casefold(), p.name.casefold()),
    )
    formats = {p.suffix.casefold() for p in files}
    if {".csv", ".parquet"} <= formats:
        raise InputDataError(
            f"Both CSV and Parquet match {table} in {path}. Select a single file, "
            "a separate folder or an explicit format-specific pattern."
        )
    if not files:
        raise InputDataError(f"No {table} file in '{path}' matches '{pattern}'.")
    return files


def _file_digest(path: Path) -> str:
    """Return the SHA-256 of a file's bytes, read in 1 MB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_tides_table(
    path: Path, table: str, pattern: str, keep_text: bool = False
) -> Tuple[pd.DataFrame, List[Path]]:
    """Read one TIDES table from CSV or Parquet, optionally combining matching files.

    Files are read in name order. A file with the same bytes as an earlier one is
    skipped. Files whose columns differ from the first file's, or that share service
    dates, are reported: their repeated rows meet the row-level checks
    (:func:`dedupe_stop_visits`, :func:`join_trips`), which keep the first copy.

    Args:
        path: A CSV or Parquet file, or a folder of them.
        table: The table's name, for messages.
        pattern: Filename pattern for a folder (see :func:`tides_input_files`).
        keep_text: Passed to :func:`load_tides_csv`.

    Returns:
        The combined table, all columns as text, and the files read.

    Raises:
        InputDataError: If no file matches or a file cannot be read.
    """
    files = tides_input_files(path, pattern, table)

    # Only files of equal size can be identical, so only those are hashed.
    sizes = [p.stat().st_size for p in files]
    first_with: Dict[str, Path] = {}
    kept: List[Path] = []
    copies: List[str] = []
    for file, size in zip(files, sizes):
        if sizes.count(size) > 1:
            digest = _file_digest(file)
            if digest in first_with:
                copies.append(f"{file.name} = {first_with[digest].name}")
                continue
            first_with[digest] = file
        kept.append(file)
    if copies:
        logging.warning(
            "Skipped %d %s file(s) identical to an earlier one: %s.",
            len(copies),
            table,
            "; ".join(copies),
        )

    frames: List[pd.DataFrame] = []
    dates: Dict[Path, set[dt.date]] = {}
    for file in kept:
        frame = load_tides_csv(file, table, keep_text)
        # Concatenating first would fill absent keys with nulls, which pandas can join.
        _require_columns(frame, ["service_date", "trip_id_performed"], str(file), "the join needs")
        if len(kept) == 1:
            return frame, kept
        frames.append(frame)
        unique = pd.Series(frame["service_date"].dropna().unique())
        dates[file] = set(_parse_dates(unique).dropna().dt.date)
        logging.info("Read %d %s row(s) from %s.", len(frame), table, file.name)

    for file, frame in zip(kept[1:], frames[1:]):
        missing = [c for c in frames[0].columns if c not in frame.columns]
        extra = [c for c in frame.columns if c not in frames[0].columns]
        if missing or extra:
            logging.warning(
                "%s columns differ from %s (missing: %s; extra: %s); a missing column "
                "reads as blank for that file's rows.",
                file.name,
                kept[0].name,
                ", ".join(missing) or "none",
                ", ".join(extra) or "none",
            )

    overlaps: List[str] = []
    for (file_a, dates_a), (file_b, dates_b) in itertools.combinations(dates.items(), 2):
        shared = dates_a & dates_b
        if shared:
            overlaps.append(
                f"{file_a.name} & {file_b.name} ({len(shared)} date(s), "
                f"{min(shared).isoformat()} to {max(shared).isoformat()})"
            )
    if overlaps:
        logging.warning(
            "%d pair(s) of %s files share service dates: %s%s. Rows repeated exactly are "
            "dropped; where copies differ, the earlier file's row is kept.",
            len(overlaps),
            table,
            "; ".join(overlaps[:5]),
            "; ..." if len(overlaps) > 5 else "",
        )
    combined = pd.concat(frames, ignore_index=True, sort=False)
    logging.info("Combined %d %s file(s): %d row(s).", len(kept), table, len(combined))
    return combined, kept


def _input_text(path: Path, files: Sequence[Path]) -> str:
    """Describe an input for the run log: the file, or the folder and the files read."""
    if list(files) == [path]:
        return str(path)
    return f"{path} ({len(files)} file(s): {', '.join(p.name for p in files)})"


def _require_columns(df: pd.DataFrame, columns: Sequence[str], table: str, why: str) -> None:
    """Raise :class:`InputDataError` naming any of *columns* missing from *df*."""
    missing = [c for c in columns if c not in df.columns]
    if missing:
        raise InputDataError(f"{table} has no {', '.join(missing)} column(s), which {why}.")


def _parse_dates(values: pd.Series) -> pd.Series:
    """Parse a service_date column to midnight timestamps (NaT where unreadable)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        # Pandas 2 otherwise applies the first month's format to every export.
        fmt = "mixed" if _PANDAS_MAJOR >= 2 else None
        return pd.to_datetime(values, format=fmt, errors="coerce").dt.normalize()


def _casefolded(values: pd.Series, blank: str) -> pd.Series:
    """Return *values* stripped and casefolded, with blanks replaced by *blank*."""
    text = values.fillna("").astype(str).str.strip()
    return text.where(text != "", blank).str.casefold()


def join_trips(
    stop_visits: pd.DataFrame, trips_performed: pd.DataFrame, require_rows: bool = True
) -> pd.DataFrame:
    """Attach trip attributes to each stop visit and keep revenue service only.

    The join keys are ``service_date`` and ``trip_id_performed`` (TIDES makes
    the trip ID unique only within a service date); dates are compared parsed,
    since the two exports may format them differently. Trips marked Canceled or
    with a ``trip_type`` other than In service are dropped (compared without
    regard to case). Visits with no same-day trip are counted in a warning.
    Skipped visits are kept here; :func:`drop_skipped` removes them for ridership.

    Args:
        stop_visits: The TIDES ``stop_visits`` table.
        trips_performed: The TIDES ``trips_performed`` table.
        require_rows: Raise when no visit survives (False returns an empty table,
            so a caller can still report on the trips).

    Returns:
        Stop visits with the :data:`TRIP_ATTRIBUTE_COLUMNS` present in
        ``trips_performed`` joined on, and ``service_date`` parsed.

    Raises:
        InputDataError: If a join key is missing, or no visit survives and
            *require_rows* is True.
    """
    keys = ["service_date", "trip_id_performed"]
    _require_columns(stop_visits, keys, "stop_visits", "the join to trips_performed needs")
    _require_columns(trips_performed, keys, "trips_performed", "the join to stop_visits needs")

    visits = stop_visits.assign(service_date=_parse_dates(stop_visits["service_date"]))
    trips = trips_performed.assign(service_date=_parse_dates(trips_performed["service_date"]))
    bad_dates = visits["service_date"].isna()
    if bad_dates.any():
        logging.warning(
            "%d stop visit(s) have an unreadable service_date; they are left out.",
            int(bad_dates.sum()),
        )
        visits = visits.loc[~bad_dates]
    trips = trips.loc[trips["service_date"].notna()]
    duplicated = trips.duplicated(keys)
    if duplicated.any():
        logging.warning(
            "trips_performed repeats %d service_date + trip_id_performed pair(s); "
            "the first row of each is used.",
            int(duplicated.sum()),
        )
        trips = trips.loc[~duplicated]

    trip_index = pd.MultiIndex.from_frame(trips[keys])
    unmatched = ~pd.MultiIndex.from_frame(visits[keys]).isin(trip_index)
    if unmatched.any():
        logging.warning(
            "%d stop visit(s) have no trips_performed row with the same service_date and "
            "trip_id_performed; they are left out.",
            int(unmatched.sum()),
        )

    revenue = pd.Series(True, index=trips.index)
    if "schedule_relationship" in trips.columns:
        status = _casefolded(trips["schedule_relationship"], "scheduled")
        revenue &= ~status.isin(["canceled", "cancelled"])
    if "trip_type" in trips.columns:
        revenue &= _casefolded(trips["trip_type"], "in service") == "in service"
    kept_index = pd.MultiIndex.from_frame(trips.loc[revenue, keys])
    on_dropped = ~unmatched & ~pd.MultiIndex.from_frame(visits[keys]).isin(kept_index)
    if on_dropped.any():
        logging.info(
            "Left out %d stop visit(s) on canceled or non-revenue trips.", int(on_dropped.sum())
        )

    attr_cols = [c for c in TRIP_ATTRIBUTE_COLUMNS if c in trips.columns]
    joined = visits.drop(columns=attr_cols, errors="ignore").merge(
        trips.loc[revenue, [*keys, *attr_cols]], on=keys, how="inner"
    )
    if joined.empty and require_rows:
        raise InputDataError(NO_MATCH_MESSAGE)
    return joined.reset_index(drop=True)


def drop_skipped(df: pd.DataFrame) -> pd.DataFrame:
    """Leave out stop visits marked Skipped (the bus passed without serving the stop).

    Args:
        df: Joined stop visits.

    Returns:
        The visits that were served (Added visits are kept).
    """
    if "schedule_relationship" not in df.columns:
        return df
    skipped = _casefolded(df["schedule_relationship"], "scheduled") == "skipped"
    if skipped.any():
        logging.info("Left out %d Skipped stop visit(s) from ridership.", int(skipped.sum()))
    return df.loc[~skipped]


def add_ridership(df: pd.DataFrame) -> pd.DataFrame:
    """Add ``boardings``, ``alightings`` and ``_missing_counts`` columns.

    Both doors are summed, and a blank door counts 0 when another door holds a
    count. A visit's counts are missing (``_missing_counts`` True) when its
    ``schedule_relationship`` is Missing, when every boarding (or every
    alighting) column is blank, or when any count column holds text that is not
    a number; :func:`apply_missing_counts` decides what happens to those visits.

    Args:
        df: Stop visits carrying the per-door APC count columns.

    Returns:
        A copy of *df* with float ``boardings`` and ``alightings`` (missing
        counts as 0) and a boolean ``_missing_counts``.

    Raises:
        InputDataError: If no boarding count column is present.
    """
    boarding_cols = [c for c in BOARDING_COLUMNS if c in df.columns]
    if not boarding_cols:
        raise InputDataError(
            f"stop_visits has none of {', '.join(BOARDING_COLUMNS)}, so there are no "
            "boardings to count."
        )
    alighting_cols = [c for c in ALIGHTING_COLUMNS if c in df.columns]
    if not alighting_cols:
        logging.warning(
            "stop_visits has none of %s; alightings are reported as 0.",
            ", ".join(ALIGHTING_COLUMNS),
        )
    out = df.copy()
    missing = pd.Series(False, index=out.index)
    if "schedule_relationship" in out.columns:
        missing |= _casefolded(out["schedule_relationship"], "scheduled") == "missing"
    for target, cols in (("boardings", boarding_cols), ("alightings", alighting_cols)):
        total = pd.Series(0.0, index=out.index)
        all_blank = pd.Series(bool(cols), index=out.index)
        for col in cols:
            text = out[col].astype("string").str.strip()
            blank = (text.isna() | (text == "")).fillna(True).astype(bool)
            numbers = pd.to_numeric(text.where(~blank), errors="coerce").astype("float64")
            missing |= ~blank & numbers.isna()  # text that is not a number
            all_blank &= blank
            total += numbers.fillna(0.0)
        missing |= all_blank
        out[target] = total
    out["_missing_counts"] = missing.to_numpy(dtype=bool)
    return out


def apply_missing_counts(df: pd.DataFrame, policy: str = MISSING_COUNTS) -> pd.DataFrame:
    """Treat visits with missing counts as ``MISSING_COUNTS`` says.

    Args:
        df: Output of :func:`add_ridership`.
        policy: ``"drop_trip"`` leaves out every visit of a performed trip that
            has any missing visit; ``"drop_visit"`` leaves out only the missing
            visits; ``"zero"`` keeps them with 0 counts.

    Returns:
        The visits kept.
    """
    missing = df["_missing_counts"]
    if not missing.any():
        return df
    trips = df.loc[missing, ["service_date", "trip_id_performed"]].drop_duplicates()
    if policy == "zero":
        logging.warning(
            "%d stop visit(s) on %d trip(s) have missing counts; they count as 0 "
            "(MISSING_COUNTS = 'zero').",
            int(missing.sum()),
            len(trips),
        )
        out = df.copy()
        out.loc[missing, ["boardings", "alightings"]] = 0.0
        return out
    if policy == "drop_visit":
        logging.warning(
            "Left out %d stop visit(s) with missing counts (MISSING_COUNTS = 'drop_visit').",
            int(missing.sum()),
        )
        return df.loc[~missing]
    keys = pd.MultiIndex.from_frame(df[["service_date", "trip_id_performed"]])
    drop = keys.isin(pd.MultiIndex.from_frame(trips))
    logging.warning(
        "Left out %d trip(s) (%d stop visits) with missing counts as unobserved "
        "(MISSING_COUNTS = 'drop_trip').",
        len(trips),
        int(drop.sum()),
    )
    return df.loc[~drop]


def missing_count_stats(visits: pd.DataFrame) -> pd.DataFrame:
    """Count the visits and performed trips with missing counts on each date.

    Args:
        visits: Output of :func:`add_ridership`.

    Returns:
        ``visits_missing_counts`` and ``trips_missing_counts`` per service date.
    """
    missing = visits.loc[visits["_missing_counts"]]
    return pd.DataFrame(
        {
            "visits_missing_counts": missing.groupby("service_date").size(),
            "trips_missing_counts": missing.groupby("service_date")["trip_id_performed"].nunique(),
        }
    )


def dedupe_stop_visits(stop_visits: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Remove exact duplicate stop visits and the later copies of conflicting ones.

    Visits conflict when they share ``service_date`` (compared parsed),
    ``trip_id_performed`` and ``trip_stop_sequence`` but differ elsewhere; the
    first is kept. Only visits whose three key values are all filled are
    compared: a blank ``trip_stop_sequence`` says nothing about which stop a
    visit is, so such visits (and every visit, when the column is absent) are
    only checked for exact duplicates.

    Args:
        stop_visits: The TIDES ``stop_visits`` table as read.

    Returns:
        The de-duplicated table, and ``duplicate_visits_dropped`` /
        ``conflicting_visits_dropped`` per service date (midnight timestamps).
    """
    exact = stop_visits.duplicated(keep="first")
    out = stop_visits.loc[~exact]
    conflict = pd.Series(False, index=out.index)
    if all(col in out.columns for col in VISIT_KEY):
        keyed = out[list(VISIT_KEY)].assign(service_date=_parse_dates(out["service_date"]))
        text = keyed.drop(columns="service_date").astype("string")
        filled = keyed["service_date"].notna()
        for col in text.columns:
            filled &= (text[col].str.strip() != "").fillna(False).astype(bool)
        conflict.loc[filled] = keyed.loc[filled].duplicated(keep="first")
        if (~filled).any():
            logging.info(
                "%d stop visit(s) have a blank %s and are only checked for exact duplicates.",
                int((~filled).sum()),
                " / ".join(VISIT_KEY),
            )
    if exact.any():
        logging.warning("Removed %d exact duplicate stop visit(s).", int(exact.sum()))
    if conflict.any():
        logging.warning(
            "%d stop visit(s) repeat a service_date + trip_id_performed + trip_stop_sequence "
            "with different values; the first of each is kept and the dates are flagged.",
            int(conflict.sum()),
        )
    dates = _parse_dates(stop_visits["service_date"])
    stats = pd.DataFrame(
        {
            "duplicate_visits_dropped": exact.groupby(dates).sum(),
            "conflicting_visits_dropped": conflict.reindex(stop_visits.index, fill_value=False)
            .groupby(dates)
            .sum(),
        }
    ).astype(int)
    return out.loc[~conflict], stats


def add_trip_key(df: pd.DataFrame) -> pd.DataFrame:
    """Add ``trip_id``: the scheduled (GTFS) trip, else the performed trip ID.

    Args:
        df: Joined stop visits.

    Returns:
        A copy of *df* with a text ``trip_id`` column.
    """
    out = df.copy()
    performed = out["trip_id_performed"].fillna("").astype(str).str.strip()
    if "trip_id_scheduled" in out.columns:
        scheduled = out["trip_id_scheduled"].fillna("").astype(str).str.strip()
        out["trip_id"] = scheduled.where(scheduled != "", performed)
    else:
        out["trip_id"] = performed
    return out


def filter_dates(
    df: pd.DataFrame,
    start: Optional[dt.date],
    end: Optional[dt.date],
    require_rows: bool = True,
) -> pd.DataFrame:
    """Keep service dates from *start* to *end* (inclusive; ``None`` = no limit).

    Args:
        df: Rows with a parsed ``service_date``.
        start: First date kept, or ``None``.
        end: Last date kept, or ``None``.
        require_rows: Raise when no row is in range (False returns an empty table).

    Returns:
        The rows in range.

    Raises:
        InputDataError: If no rows are in range and *require_rows* is True.
    """
    if start is None and end is None:
        return df
    keep = pd.Series(True, index=df.index)
    if start is not None:
        keep &= df["service_date"] >= pd.Timestamp(start)
    if end is not None:
        keep &= df["service_date"] <= pd.Timestamp(end)
    if (~keep).any():
        logging.info("Left out %d stop visit(s) outside the date range.", int((~keep).sum()))
    out = df.loc[keep]
    if out.empty and require_rows:
        raise InputDataError(out_of_range_message(start, end))
    return out


def out_of_range_message(start: Optional[dt.date], end: Optional[dt.date]) -> str:
    """Explain that no stop visit falls in the requested date range."""
    return (
        f"No stop visits fall between {start or 'the first date'} and "
        f"{end or 'the last date'}; check START_DATE / END_DATE."
    )


# =============================================================================
# DAY TYPES
# =============================================================================


class GtfsFeed(NamedTuple):
    """The parts of one GTFS feed the day-type logic needs."""

    name: str
    services_by_date: Dict[dt.date, frozenset[str]]  # date -> service_ids scheduled
    service_labels: Dict[str, frozenset[str]]  # service_id -> Weekday/Saturday/Sunday/Holiday
    trip_services: Dict[str, str]  # trip_id -> service_id
    regular_weekdays: Dict[str, frozenset[int]]  # service_id -> weekdays it regularly runs
    trip_routes: Dict[str, str]  # trip_id -> route_id
    trip_directions: Dict[str, str]  # trip_id -> direction_id ("" when absent)
    trip_starts: Dict[str, float]  # trip_id -> first scheduled departure, minutes (GTFS clock)


_GTFS_TIME_RE = r"^\s*(\d{1,3}):([0-5]\d)(?::[0-5]\d)?\s*$"


def gtfs_trip_starts(path: str) -> Dict[str, float]:
    """Return each trip's first scheduled departure from ``stop_times.txt``.

    Only the trip ID and time columns are read. Times keep the GTFS clock, so a
    trip leaving at 25:10 is 1510 minutes.

    Args:
        path: A GTFS folder or ``.zip``.

    Returns:
        ``{trip_id: minutes}``; empty when the feed has no usable ``stop_times.txt``.
    """
    try:
        with open_gtfs_file(path, "stop_times.txt") as handle:
            header = pd.read_csv(handle, nrows=0).columns
        wanted = [c for c in ("trip_id", "departure_time", "arrival_time") if c in header]
        with open_gtfs_file(path, "stop_times.txt") as handle:
            times = pd.read_csv(handle, usecols=wanted, dtype=str)
    except (OSError, ValueError, pd.errors.EmptyDataError) as exc:
        logging.info(
            "GTFS feed %s: no usable stop_times.txt (%s); trip start times are blank.", path, exc
        )
        return {}
    if "trip_id" not in times.columns:
        return {}
    minutes = pd.Series(np.nan, index=times.index, dtype="float64")
    for col in ("departure_time", "arrival_time"):
        if col not in times.columns:
            continue
        parts = times[col].astype("string").str.extract(_GTFS_TIME_RE)
        clock = pd.to_numeric(parts[0], errors="coerce") * 60 + pd.to_numeric(
            parts[1], errors="coerce"
        )
        minutes = minutes.fillna(clock.astype("float64"))
    first = minutes.groupby(times["trip_id"].astype(str).str.strip()).min()
    return {str(trip): float(value) for trip, value in first.items() if pd.notna(value)}


def regular_weekdays(
    dates: Iterable[dt.date],
    is_holiday_only: bool = False,
    min_share: float = REGULAR_WEEKDAY_SHARE,
) -> frozenset[int]:
    """Return the weekdays (Monday = 0) a service regularly runs on.

    A weekday is regular when the service runs on at least *min_share* of that
    weekday's dates between its first and last service date, so a Monday-to-
    Saturday service is regular on Saturdays too, while Sunday service added on
    one holiday Wednesday is not regular on Wednesdays. A holiday-only service
    (labeled Holiday by ``classify_service_ids``) is never regular.

    Args:
        dates: The service's active dates.
        is_holiday_only: Whether the service is holiday-only.
        min_share: Share of a weekday's dates the service must run on.

    Returns:
        The regular weekdays.
    """
    days = sorted(set(dates))
    if is_holiday_only or not days:
        return frozenset()
    possible = [0] * 7
    span = (days[-1] - days[0]).days + 1
    for offset in range(span):
        possible[(days[0] + dt.timedelta(days=offset)).weekday()] += 1
    ran = [0] * 7
    for day in days:
        ran[day.weekday()] += 1
    return frozenset(w for w in range(7) if possible[w] and ran[w] / possible[w] >= min_share)


def load_gtfs_feed(path: str) -> GtfsFeed:
    """Read one feed's calendar and trips, and label each service by its active dates.

    Services are labeled Weekday, Saturday, Sunday or Holiday from the dates they
    actually run (``classify_service_ids``), not from their names.

    Args:
        path: A GTFS folder or ``.zip``.

    Returns:
        The feed's scheduled services per date, service labels and trip services.

    Raises:
        InputDataError: If the feed cannot be read, or has neither
            ``calendar.txt`` nor ``calendar_dates.txt``.
    """
    try:
        trips = load_gtfs_data(path, files=["trips.txt"])["trips"]
    except (OSError, ValueError) as exc:
        raise InputDataError(f"Could not read trips.txt from GTFS feed '{path}': {exc}") from exc
    tables: Dict[str, Optional[pd.DataFrame]] = {}
    for name in ("calendar", "calendar_dates"):
        try:
            tables[name] = load_gtfs_data(path, files=[f"{name}.txt"])[name]
        except OSError:
            tables[name] = None  # either calendar file may be absent
        except ValueError as exc:
            if "is empty" not in str(exc):
                raise InputDataError(f"GTFS feed '{path}': {exc}") from exc
            tables[name] = None
    if tables["calendar"] is None and tables["calendar_dates"] is None:
        raise InputDataError(
            f"GTFS feed '{path}' has neither calendar.txt nor calendar_dates.txt, so its "
            "service dates are unknown."
        )
    logging.disable(logging.INFO)  # the calendar helpers log one line per service
    try:
        active = expand_service_active_dates(tables["calendar"], tables["calendar_dates"])
        labels = classify_service_ids(active)
    except ValueError as exc:
        raise InputDataError(f"GTFS feed '{path}': {exc}") from exc
    finally:
        logging.disable(logging.NOTSET)
    by_date: Dict[dt.date, set[str]] = {}
    for service_id, dates in active.items():
        for day in dates:
            by_date.setdefault(day, set()).add(service_id)
    trip_ids = trips["trip_id"].fillna("").astype(str).str.strip()

    def trip_column(column: str) -> Dict[str, str]:
        """Map trip_id to one trips.txt column ("" when the column is absent)."""
        if column not in trips.columns:
            return dict.fromkeys(trip_ids, "")
        return dict(zip(trip_ids, trips[column].fillna("").astype(str).str.strip()))

    trip_services = trip_column("service_id")
    logging.info(
        "GTFS feed %s: %d service(s), %d trip(s), service on %d date(s).",
        Path(path).name,
        len(active),
        len(trip_services),
        len(by_date),
    )
    return GtfsFeed(
        Path(path).name,
        {day: frozenset(sids) for day, sids in by_date.items()},
        {sid: frozenset(labs) for sid, labs in labels.items()},
        trip_services,
        {
            sid: regular_weekdays(dates, "Holiday" in labels.get(sid, ()))
            for sid, dates in active.items()
        },
        trip_column("route_id"),
        trip_column("direction_id"),
        gtfs_trip_starts(path),
    )


def trip_date_stats(trips_performed: pd.DataFrame) -> pd.DataFrame:
    """Count each date's revenue trips and canceled trips, and list the scheduled trips run.

    Args:
        trips_performed: The TIDES ``trips_performed`` table (all rows).

    Returns:
        One row per service date (midnight timestamp index) with
        ``revenue_trips``, ``canceled_trips``, ``trips_run`` and ``ran_trip_ids``
        (the non-blank ``trip_id_scheduled`` of the revenue trips that ran).
    """
    trips = trips_performed.assign(service_date=_parse_dates(trips_performed["service_date"]))
    trips = trips.loc[trips["service_date"].notna()].drop_duplicates(
        ["service_date", "trip_id_performed"]
    )
    revenue = pd.Series(True, index=trips.index)
    if "trip_type" in trips.columns:
        revenue = _casefolded(trips["trip_type"], "in service") == "in service"
    canceled = pd.Series(False, index=trips.index)
    if "schedule_relationship" in trips.columns:
        status = _casefolded(trips["schedule_relationship"], "scheduled")
        canceled = status.isin(["canceled", "cancelled"])
    if "trip_id_scheduled" in trips.columns:
        scheduled = trips["trip_id_scheduled"].fillna("").astype(str).str.strip()
    else:
        scheduled = pd.Series("", index=trips.index)
    work = pd.DataFrame(
        {
            "service_date": trips["service_date"],
            "canceled": canceled,
            "scheduled": scheduled,
        }
    ).loc[revenue]
    ran = work.loc[~work["canceled"] & (work["scheduled"] != "")]
    stats = work.groupby("service_date").agg(
        revenue_trips=("canceled", "size"), canceled_trips=("canceled", "sum")
    )
    stats["canceled_trips"] = stats["canceled_trips"].astype(int)
    stats["trips_run"] = stats["revenue_trips"] - stats["canceled_trips"]
    ids = ran.groupby("service_date")["scheduled"].agg(list)
    stats["ran_trip_ids"] = [ids.get(stamp, []) for stamp in stats.index]
    return stats


def governing_feed(feeds: Sequence[GtfsFeed], day: dt.date) -> Optional[GtfsFeed]:
    """Return the last feed that schedules any service on *day* (later feeds win)."""
    chosen: Optional[GtfsFeed] = None
    for feed in feeds:
        if feed.services_by_date.get(day):
            chosen = feed
    return chosen


def trip_records_by_date(
    trips_performed: pd.DataFrame,
) -> Dict[pd.Timestamp, Tuple[frozenset[str], frozenset[str]]]:
    """Return, per service date, the scheduled trip IDs with any row and those canceled.

    Args:
        trips_performed: The TIDES ``trips_performed`` table (all rows).

    Returns:
        ``{date: (recorded trip_id_scheduled values, canceled ones)}``.
    """
    if "trip_id_scheduled" not in trips_performed.columns:
        return {}
    work = pd.DataFrame(
        {
            "service_date": _parse_dates(trips_performed["service_date"]),
            "trip": trips_performed["trip_id_scheduled"].fillna("").astype(str).str.strip(),
            "canceled": (
                _casefolded(trips_performed["schedule_relationship"], "scheduled").isin(
                    ["canceled", "cancelled"]
                )
                if "schedule_relationship" in trips_performed.columns
                else False
            ),
        }
    )
    work = work.loc[work["service_date"].notna() & (work["trip"] != "")]
    records: Dict[pd.Timestamp, Tuple[frozenset[str], frozenset[str]]] = {}
    for stamp, sub in work.groupby("service_date"):
        records[pd.Timestamp(str(stamp))] = (
            frozenset(sub["trip"]),
            frozenset(sub.loc[sub["canceled"], "trip"]),
        )
    return records


def schedule_coverage(
    dates: Iterable[pd.Timestamp],
    feeds: Sequence[GtfsFeed],
    records: Mapping[pd.Timestamp, Tuple[frozenset[str], frozenset[str]]],
) -> pd.DataFrame:
    """List every GTFS trip scheduled on each date and whether TIDES recorded it.

    Each date uses its governing feed (:func:`governing_feed`). A trip counts as
    recorded when ``trips_performed`` has a row with that ``trip_id_scheduled``
    on that date, whatever its status; a Canceled row is recorded (its outcome is
    known) and also counted as canceled.

    Args:
        dates: Service dates to check (midnight timestamps).
        feeds: Loaded GTFS feeds, oldest first.
        records: Output of :func:`trip_records_by_date`.

    Returns:
        One row per date and scheduled trip: ``service_date``, ``trip_id``,
        ``route_id``, ``direction_id``, ``start_minutes`` (GTFS clock, NaN when
        unknown), ``recorded`` and ``canceled``.
    """
    columns = [
        "service_date",
        "trip_id",
        "route_id",
        "direction_id",
        "start_minutes",
        "recorded",
        "canceled",
    ]
    # Keyed by object identity: feeds in a series often share a file name.
    trips_by_service: Dict[int, Dict[str, List[str]]] = {}
    for feed in feeds:
        by_service: Dict[str, List[str]] = {}
        for trip_id, service_id in feed.trip_services.items():
            by_service.setdefault(service_id, []).append(trip_id)
        trips_by_service[id(feed)] = by_service
    frames: List[pd.DataFrame] = []
    for stamp in sorted({pd.Timestamp(d) for d in dates}):
        feed = governing_feed(feeds, stamp.date())
        if feed is None:
            continue
        trip_ids = [
            trip_id
            for service_id in sorted(feed.services_by_date[stamp.date()])
            for trip_id in trips_by_service[id(feed)].get(service_id, [])
        ]
        if not trip_ids:
            continue
        recorded, canceled = records.get(stamp, (frozenset(), frozenset()))
        frames.append(
            pd.DataFrame(
                {
                    "service_date": stamp,
                    "trip_id": trip_ids,
                    "route_id": [feed.trip_routes.get(t, "") for t in trip_ids],
                    "direction_id": [feed.trip_directions.get(t, "") for t in trip_ids],
                    "start_minutes": [feed.trip_starts.get(t, np.nan) for t in trip_ids],
                    "recorded": [t in recorded for t in trip_ids],
                    "canceled": [t in canceled for t in trip_ids],
                }
            )
        )
    if not frames:
        return pd.DataFrame(columns=columns)
    return pd.concat(frames, ignore_index=True)[columns]


def coverage_by_date(schedule: pd.DataFrame) -> pd.DataFrame:
    """Count each date's scheduled trips and those with no TIDES record.

    Args:
        schedule: Output of :func:`schedule_coverage`.

    Returns:
        ``trips_scheduled`` and ``trips_without_record`` per service date.
    """
    if schedule.empty:
        return pd.DataFrame(columns=["trips_scheduled", "trips_without_record"])
    grouped = schedule.groupby("service_date")
    return pd.DataFrame(
        {
            "trips_scheduled": grouped.size(),
            "trips_without_record": grouped["recorded"].agg(lambda r: int((~r).sum())),
        }
    )


def build_trip_coverage(
    schedule: pd.DataFrame,
    classification: pd.DataFrame,
    periods: Sequence[TimePeriod],
    day_order: Sequence[str],
    max_trip_unrecorded_share: float = MAX_TRIP_UNRECORDED_SHARE,
) -> pd.DataFrame:
    """Summarize, per scheduled trip and day type, how often TIDES recorded it.

    Args:
        schedule: Output of :func:`schedule_coverage`.
        classification: Output of :func:`classify_service_dates` (its
            ``_stamp`` and ``_day_types`` give each date's day types).
        periods: The checked time periods (to place each trip by its start).
        day_order: Output order of the day types.
        max_trip_unrecorded_share: Trips with no record on more than this share
            of their scheduled dates are flagged.

    Returns:
        One row per day type and trip with ``days_scheduled``,
        ``days_recorded``, ``days_canceled``, ``days_without_record``,
        ``share_without_record`` and ``flagged``.
    """
    columns = [
        "day_type",
        "route_id",
        "direction_id",
        "trip_id",
        "start_time",
        "time_period",
        "days_scheduled",
        "days_recorded",
        "days_canceled",
        "days_without_record",
        "share_without_record",
        "flagged",
    ]
    dates = classification[["_stamp", "_day_types"]].explode("_day_types").dropna()
    dates = dates.rename(columns={"_stamp": "service_date", "_day_types": "day_type"})
    work = schedule.merge(dates, on="service_date", how="inner")
    if work.empty:
        return pd.DataFrame(columns=columns)
    keys = ["day_type", "route_id", "direction_id", "trip_id"]
    out = work.groupby(keys, as_index=False).agg(
        start_minutes=("start_minutes", "min"),
        days_scheduled=("service_date", "nunique"),
        days_recorded=("recorded", "sum"),
        days_canceled=("canceled", "sum"),
    )
    out["days_recorded"] = out["days_recorded"].astype(int)
    out["days_canceled"] = out["days_canceled"].astype(int)
    out["days_without_record"] = out["days_scheduled"] - out["days_recorded"]
    out["share_without_record"] = (out["days_without_record"] / out["days_scheduled"]).round(3)
    out["flagged"] = out["days_without_record"] / out["days_scheduled"] > max_trip_unrecorded_share
    out["start_time"] = out["start_minutes"].map(minutes_to_hhmm)
    lookup = period_lookup(periods)
    known = out["start_minutes"].notna()
    labels = pd.Series("", index=out.index, dtype="object")
    labels.loc[known] = lookup[(out.loc[known, "start_minutes"] % MINUTES_PER_DAY).astype(int)]
    out["time_period"] = labels
    out = _sort_table(
        out, ["day_type", "route_id", "direction_id", "start_minutes", "trip_id"], day_order
    )
    return out[columns]


def classify_service_dates(
    dates: Iterable[pd.Timestamp],
    day_types: Mapping[str, Sequence[int]],
    holidays: Iterable[dt.date] = (),
    holiday_day_type: str = HOLIDAY_DAY_TYPE,
    feeds: Sequence[GtfsFeed] = (),
    trip_stats: Optional[pd.DataFrame] = None,
    max_unscheduled_share: float = MAX_UNSCHEDULED_SHARE,
    max_canceled_share: float = MAX_CANCELED_SHARE,
    visit_stats: Optional[pd.DataFrame] = None,
    coverage_stats: Optional[pd.DataFrame] = None,
    max_unrecorded_share: float = MAX_UNRECORDED_SHARE,
) -> pd.DataFrame:
    """Give each service date its day type(s), the reason, and any data-quality flag.

    A date is a holiday when it is in *holidays*, or when GTFS schedules service
    that day but none of it regularly runs on that weekday (a Wednesday with only
    Sunday or holiday-only service; see :func:`regular_weekdays`). Any other date
    gets every ``DAY_TYPES`` entry listing its weekday. With several feeds, the
    last one scheduling service on a date governs it.

    A date is flagged when GTFS schedules no service that day, when more than
    *max_unscheduled_share* of the scheduled trip IDs that ran are not scheduled
    that day in the governing feed, when more than *max_canceled_share* of its
    revenue trips were canceled, when more than *max_unrecorded_share* of the GTFS
    trips scheduled that day have no ``trips_performed`` row at all, or when it has
    conflicting duplicate stop visits.

    Args:
        dates: Service dates (midnight timestamps).
        day_types: Output of :func:`build_day_types`.
        holidays: Holiday dates given by hand.
        holiday_day_type: Name of the holiday day type.
        feeds: Loaded GTFS feeds, oldest first.
        trip_stats: Output of :func:`trip_date_stats`, or ``None``.
        max_unscheduled_share: Flag threshold for trips run but not scheduled.
        max_canceled_share: Flag threshold for canceled revenue trips.
        visit_stats: Per-date stop-visit counts (``duplicate_visits_dropped``,
            ``conflicting_visits_dropped``, ``visits_missing_counts``,
            ``trips_missing_counts``), or ``None``.
        coverage_stats: Output of :func:`coverage_by_date`, or ``None``.
        max_unrecorded_share: Flag threshold for scheduled trips with no record.

    Returns:
        One row per date, in date order, with the published columns (see
        ``date_classification.csv``) plus ``_stamp`` and ``_day_types`` for
        building the date table.
    """
    manual = set(holidays)
    stats: Dict[Any, Dict[Any, Any]] = {} if trip_stats is None else trip_stats.to_dict("index")
    visit_counts: Dict[Any, Dict[Any, Any]] = (
        {} if visit_stats is None else visit_stats.to_dict("index")
    )
    coverage: Dict[Any, Dict[Any, Any]] = (
        {} if coverage_stats is None else coverage_stats.to_dict("index")
    )
    rows: List[Dict[str, Any]] = []
    for stamp in sorted({pd.Timestamp(d) for d in dates}):
        day = stamp.date()
        weekday = WEEKDAY_NAMES[day.weekday()]
        governing = governing_feed(feeds, day)
        services = sorted(governing.services_by_date[day]) if governing else []
        labels = sorted(
            set().union(*(governing.service_labels.get(s, frozenset()) for s in services))
            if governing
            else set()
        )
        regular = governing is not None and any(
            day.weekday() in governing.regular_weekdays.get(s, frozenset()) for s in services
        )
        if day in manual:
            types, source = [holiday_day_type], "HOLIDAYS"
        elif services and not regular:
            types, source = [holiday_day_type], f"GTFS: no service that regularly runs {weekday}s"
        else:
            types = [name for name, numbers in day_types.items() if day.weekday() in numbers]
            source = "DAY_TYPES" if types else "DAY_TYPES (weekday in no day type)"

        reasons: List[str] = []
        if feeds and not services:
            reasons.append("GTFS schedules no service on this date")
        revenue = canceled = run = checked = not_scheduled = not_in_gtfs = 0
        stat = stats.get(stamp)
        if stat is not None:
            revenue, canceled = int(stat["revenue_trips"]), int(stat["canceled_trips"])
            run = int(stat["trips_run"])
            if revenue and canceled / revenue > max_canceled_share:
                reasons.append(f"{canceled / revenue:.0%} of revenue trips canceled")
            ids = list(stat["ran_trip_ids"])
            if governing is not None and ids:
                checked = len(ids)
                active = governing.services_by_date[day]
                not_in_gtfs = sum(1 for t in ids if t not in governing.trip_services)
                not_scheduled = sum(
                    1
                    for t in ids
                    if t in governing.trip_services and governing.trip_services[t] not in active
                )
                share = (not_in_gtfs + not_scheduled) / checked
                if share > max_unscheduled_share:
                    reasons.append(
                        f"{share:.0%} of trips run are not scheduled on this date in GTFS "
                        f"({not_in_gtfs} not in trips.txt)"
                    )
        scheduled = int(coverage.get(stamp, {}).get("trips_scheduled", 0) or 0)
        unrecorded = int(coverage.get(stamp, {}).get("trips_without_record", 0) or 0)
        unrecorded_share = unrecorded / scheduled if scheduled else 0.0
        if scheduled and unrecorded_share > max_unrecorded_share:
            reasons.append(
                f"{unrecorded_share:.0%} of scheduled trips have no TIDES record "
                f"({unrecorded} of {scheduled})"
            )
        counts = {
            col: int(visit_counts.get(stamp, {}).get(col, 0) or 0)
            for col in (
                "visits_missing_counts",
                "trips_missing_counts",
                "duplicate_visits_dropped",
                "conflicting_visits_dropped",
            )
        }
        if counts["conflicting_visits_dropped"]:
            reasons.append(
                f"{counts['conflicting_visits_dropped']} conflicting duplicate stop visit(s) "
                "(the first of each kept)"
            )
        rows.append(
            {
                "service_date": day.isoformat(),
                "weekday": weekday,
                "day_type": " / ".join(types),
                "day_type_source": source,
                "gtfs_feed": governing.name if governing else "",
                "gtfs_services": ";".join(services),
                "gtfs_service_labels": ";".join(labels),
                "revenue_trips": revenue,
                "canceled_trips": canceled,
                "trips_run": run,
                "trips_checked_against_gtfs": checked,
                "trips_not_scheduled": not_scheduled,
                "trips_not_in_gtfs": not_in_gtfs,
                "trips_scheduled": scheduled,
                "trips_without_record": unrecorded,
                "share_without_record": round(unrecorded_share, 3),
                **counts,
                "flagged": bool(reasons),
                "flag_reason": "; ".join(reasons),
                "_stamp": stamp,
                "_day_types": types,
            }
        )
    return pd.DataFrame(rows, columns=CLASSIFICATION_COLUMNS)


def date_table_from_classification(
    classification: pd.DataFrame, exclude_flagged: bool = False
) -> pd.DataFrame:
    """Expand the classification into one row per date and day type.

    Dates in no day type drop out; flagged dates drop out too when
    *exclude_flagged* is True.

    Args:
        classification: Output of :func:`classify_service_dates`.
        exclude_flagged: Whether to leave flagged dates out.

    Returns:
        ``service_date`` (midnight timestamp) and ``day_type`` columns.
    """
    rows = [
        (stamp, day_type)
        for stamp, types, flagged in zip(
            classification["_stamp"], classification["_day_types"], classification["flagged"]
        )
        if not (exclude_flagged and flagged)
        for day_type in types
    ]
    return pd.DataFrame(rows, columns=["service_date", "day_type"])


def log_date_classification(classification: pd.DataFrame, holiday_day_type: str) -> None:
    """Log the holidays found, the flagged dates, and dates in no day type."""
    holidays = classification.loc[classification["_day_types"].map(lambda t: holiday_day_type in t)]
    for _, row in holidays.iterrows():
        logging.info(
            "%s (%s) is in the %s day type: %s.",
            row["service_date"],
            row["weekday"],
            holiday_day_type,
            row["day_type_source"],
        )
    flagged = classification.loc[classification["flagged"]]
    if not flagged.empty:
        listed = [f"{d} ({why})" for d, why in zip(flagged["service_date"], flagged["flag_reason"])]
        logging.warning(
            "%d service date(s) are flagged in %s: %s",
            len(flagged),
            DATE_CLASSIFICATION_FILENAME,
            "; ".join(listed[:10]) + ("; ..." if len(listed) > 10 else ""),
        )
    untyped = classification.loc[classification["day_type"] == "", "service_date"].tolist()
    if untyped:
        logging.info(
            "%d service date(s) fall on a weekday in no day type and are left out: %s",
            len(untyped),
            ", ".join(untyped[:10]) + (" ..." if len(untyped) > 10 else ""),
        )


def day_type_order(
    day_types: Mapping[str, Sequence[int]], holiday_day_type: str = HOLIDAY_DAY_TYPE
) -> List[str]:
    """Return the output order of day types: ``DAY_TYPES`` order, then the holiday type."""
    return [*day_types, holiday_day_type]


def add_day_type(df: pd.DataFrame, date_table: pd.DataFrame) -> pd.DataFrame:
    """Join each row to its date's day type(s); rows on dates in no day type drop out.

    Args:
        df: Rows with a parsed ``service_date``.
        date_table: Output of :func:`build_date_table`.

    Returns:
        *df* with a ``day_type`` column (a row appears once per day type of its date).
    """
    return df.merge(date_table, on="service_date", how="inner")


# =============================================================================
# TIME OF DAY
# =============================================================================

# Clock time inside an ISO 8601 timestamp (2026-01-05T21:03:14-05:00 -> 21:03).
_ISO_CLOCK_RE = r"^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})"
# Date and hour of an ISO 8601 timestamp, for the service-day hour.
_ISO_DATE_HOUR_RE = r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):\d{2}"
# Time-only value, hours possibly past 23 as in GTFS (25:10:00 -> 01:10).
_TIME_ONLY_RE = r"^(\d{1,2}):([0-5]\d)(?::[0-5]\d(?:\.\d+)?)?$"


def minute_of_day(values: pd.Series) -> pd.Series:
    """Return each value's clock time as minutes since midnight (0-1439).

    ISO 8601 timestamps are read as written, ignoring any UTC offset, so a
    daylight-saving change within the data does not shift them. Time-only
    values may run past 24:00 (GTFS style) and wrap to the next day's clock.
    Anything else is handed to :func:`pandas.to_datetime`.

    Args:
        values: Timestamps or times as text.

    Returns:
        Float minutes since midnight, NaN where the value is blank or unreadable.
    """
    text = values.astype("string").str.strip()
    text = text.mask(text == "", pd.NA)
    minutes = pd.Series(np.nan, index=values.index, dtype="float64")

    iso = text.str.extract(_ISO_CLOCK_RE)
    hours = pd.to_numeric(iso[0], errors="coerce")
    mins = pd.to_numeric(iso[1], errors="coerce")
    valid = (hours < 24) & (mins < 60)
    minutes = minutes.mask(valid, hours * 60 + mins)

    rest = minutes.isna() & text.notna()
    if rest.any():
        parts = text[rest].str.extract(_TIME_ONLY_RE)
        clock = pd.to_numeric(parts[0], errors="coerce") * 60 + pd.to_numeric(
            parts[1], errors="coerce"
        )
        minutes.loc[rest] = (clock % MINUTES_PER_DAY).to_numpy(dtype="float64")

    rest = minutes.isna() & text.notna()
    if rest.any():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                stamp = pd.to_datetime(text[rest], errors="coerce")
            except (ValueError, TypeError):
                stamp = None
        if stamp is not None and pd.api.types.is_datetime64_any_dtype(stamp):
            parsed = stamp.dt.hour * 60 + stamp.dt.minute
            minutes.loc[rest] = parsed.to_numpy(dtype="float64", na_value=np.nan)
    return minutes


def _to_service_hour(clock: pd.Series, offset: pd.Series, cutover_hour: int) -> pd.Series:
    """Move clock hours onto the service-day clock.

    A stamp dated the day after its service date gains 24 hours (00:30 -> 24).
    Otherwise an hour before *cutover_hour* gains 24 too, for vendors that stamp
    small-hours events with the operating day's date.

    Args:
        clock: Clock hours 0-23.
        offset: Days between each stamp's date and its service date (NaN unknown).
        cutover_hour: First hour of the service day.

    Returns:
        Service-day hours.
    """
    next_day = offset == 1
    early = clock < cutover_hour
    return clock.where(~(next_day | early), clock + 24)


def service_day_hour(values: pd.Series, service_dates: pd.Series, cutover_hour: int) -> pd.Series:
    """Return each value's hour on the service-day clock (cutover to cutover + 23).

    ISO 8601 timestamps keep the date and hour as written and are compared with
    the service date (a stamp on the next calendar day lands at hour 24 or later).
    Time-only values past 23:59 keep their GTFS hour; earlier ones before the
    cutover move to the 24+ end. Anything else is handed to
    :func:`pandas.to_datetime`.

    Args:
        values: Timestamps or times as text.
        service_dates: Each row's service date.
        cutover_hour: First hour of the service day (``LATE_NIGHT_CUTOVER_HOUR``).

    Returns:
        Float service-day hours, NaN where the value is blank or unreadable.
    """
    text = values.astype("string").str.strip()
    text = text.mask(text == "", pd.NA)
    days = pd.to_datetime(service_dates, errors="coerce").dt.normalize()
    hours = pd.Series(np.nan, index=values.index, dtype="float64")

    iso = text.str.extract(_ISO_DATE_HOUR_RE)
    stamp_day = pd.to_datetime(iso[0], format="%Y-%m-%d", errors="coerce")
    clock = pd.to_numeric(iso[1], errors="coerce")
    offset = (stamp_day - days).dt.days
    valid = clock.notna() & stamp_day.notna() & (clock < 24)
    hours = hours.mask(valid, _to_service_hour(clock, offset, cutover_hour))

    rest = hours.isna() & text.notna()
    if rest.any():
        parts = text[rest].str.extract(_TIME_ONLY_RE)
        hour = pd.to_numeric(parts[0], errors="coerce")
        hour = hour.where(hour >= 24, hour.where(hour >= cutover_hour, hour + 24))
        hours.loc[rest] = hour.to_numpy(dtype="float64")

    rest = hours.isna() & text.notna()
    if rest.any():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                stamp = pd.to_datetime(text[rest], errors="coerce")
            except (ValueError, TypeError):
                stamp = None
        if stamp is not None and pd.api.types.is_datetime64_any_dtype(stamp):
            if stamp.dt.tz is not None:
                stamp = stamp.dt.tz_localize(None)
            later = (stamp.dt.normalize() - days[rest]).dt.days
            shifted = _to_service_hour(stamp.dt.hour.astype("float64"), later, cutover_hour)
            hours.loc[rest] = shifted.to_numpy(dtype="float64", na_value=np.nan)
    return hours


def _first_present(df: pd.DataFrame, columns: Sequence[str]) -> pd.Series:
    """Return the first non-blank value per row across *columns* (NA where none)."""
    out = pd.Series(pd.NA, index=df.index, dtype="object")
    for col in columns:
        if col not in df.columns:
            continue
        text = df[col].astype("string").str.strip()
        filled = text.notna() & (text != "").fillna(False)
        out = out.where(out.notna() | ~filled, text.astype(object))
    return out


def add_time_period(
    df: pd.DataFrame,
    periods: Sequence[TimePeriod],
    time_columns: Sequence[str] = TIME_COLUMNS,
    required: bool = True,
) -> pd.DataFrame:
    """Add a ``time_period`` column from each visit's clock time.

    The first readable value among *time_columns* gives the time of day. Visits
    with no readable time keep a blank ``time_period``: they still count in the
    tables that need no time of day (all day, month) and are left out of the
    time-period and hour tables. The value used is kept in ``_time_text`` (and
    its clock minute in ``_minute``) for :func:`add_service_hour`.

    Args:
        df: Stop visits.
        periods: Checked time periods covering the whole day.
        time_columns: Columns to try, in order.
        required: Whether a time of day is needed (a time-period or hour table
            is being built). When False, missing *time_columns* are not an error.

    Returns:
        A copy of *df* with ``time_period`` (None where no time is readable),
        ``_minute`` (NaN there) and ``_time_text``.

    Raises:
        InputDataError: If *required* and none of *time_columns* is present.
    """
    out = df.copy()
    present = [c for c in time_columns if c in df.columns]
    if not present:
        if required:
            raise InputDataError(
                f"stop_visits has none of the TIME_COLUMNS ({', '.join(time_columns)}), so "
                "visits cannot be placed in a time period."
            )
        out["_minute"] = np.nan
        out["_time_text"] = pd.NA
        out["time_period"] = None
        return out
    sample = df[present[0]].dropna().head(1000).astype(str).str.strip()
    if not sample.empty and sample.str.contains(r"(?:Z|[+-]00:?00)$").mean() > 0.5:
        logging.warning(
            "%s looks like UTC time. Time periods use the clock time as written, so "
            "convert the timestamps to local time first if they are UTC.",
            present[0],
        )

    minutes = pd.Series(np.nan, index=df.index, dtype="float64")
    chosen = pd.Series(pd.NA, index=df.index, dtype="object")
    for col in present:
        need = minutes.isna()
        if not need.any():
            break
        found = minute_of_day(df.loc[need, col])
        hit = found.index[found.notna()]
        minutes.loc[hit] = found.loc[hit]
        chosen.loc[hit] = df.loc[hit, col]
    missing = minutes.isna()
    if missing.any() and required:
        logging.warning(
            "%d stop visit(s) have no readable time in %s; they count in the all-day and "
            "month tables but are left out of the time-period and hour tables.",
            int(missing.sum()),
            ", ".join(present),
        )
    out["_minute"] = minutes
    out["_time_text"] = chosen
    lookup = period_lookup(periods)
    labels = pd.Series(None, index=df.index, dtype="object")
    labels.loc[~missing] = lookup[minutes.loc[~missing].to_numpy(dtype=int)]
    out["time_period"] = labels
    return out


def add_service_hour(df: pd.DataFrame, cutover_hour: int = LATE_NIGHT_CUTOVER_HOUR) -> pd.DataFrame:
    """Add ``hour``, each visit's hour of the service day (NaN where no time is readable).

    Args:
        df: Output of :func:`add_time_period` (needs ``_time_text``, ``_minute``
            and a parsed ``service_date``).
        cutover_hour: First hour of the service day.

    Returns:
        A copy of *df* with a float ``hour`` column.
    """
    out = df.copy()
    hours = service_day_hour(out["_time_text"], out["service_date"], cutover_hour)
    clock = (out["_minute"] // 60).astype("float64")
    fallback = clock.where(clock >= cutover_hour, clock + 24)
    out["hour"] = hours.fillna(fallback)
    return out


def add_month(df: pd.DataFrame) -> pd.DataFrame:
    """Add a ``month`` column in ``YYYY-MM`` form derived from ``service_date``.

    Args:
        df: Rows with a parsed ``service_date`` column.

    Returns:
        Copy of ``df`` with a string ``month`` column.
    """
    out = df.copy()
    out["month"] = out["service_date"].dt.strftime("%Y-%m")
    return out


# =============================================================================
# FILTERING
# =============================================================================


def filter_routes(
    df: pd.DataFrame,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    warn: bool = True,
) -> pd.DataFrame:
    """Keep or drop routes by ``route_id`` (compared as stripped text).

    Filter entries that match no route in the data are named in a warning.

    Args:
        df: Rows with ``route_id``.
        include: Route IDs to keep; empty keeps all.
        exclude: Route IDs to drop.
        warn: Whether to warn about filter entries that match no route.

    Returns:
        The filtered rows.

    Raises:
        InputDataError: If no rows remain.
    """
    if not include and not exclude:
        return df
    route = df["route_id"].fillna("").astype(str).str.strip()
    known = set(route)
    wanted = {str(r).strip() for r in include}
    unwanted = {str(r).strip() for r in exclude}
    if warn:
        for label, values in (("ROUTES_TO_INCLUDE", wanted), ("ROUTES_TO_EXCLUDE", unwanted)):
            absent = sorted(values - known)
            if absent:
                logging.warning("%s entries match no route_id: %s", label, ", ".join(absent))
    keep = pd.Series(True, index=df.index)
    if wanted:
        keep &= route.isin(wanted)
    if unwanted:
        keep &= ~route.isin(unwanted)
    out = df.loc[keep]
    if out.empty:
        raise InputDataError(
            "No stop visits are left after the route filters; check ROUTES_TO_INCLUDE / "
            "ROUTES_TO_EXCLUDE."
        )
    return out


def scope_routes(
    stop_visits: pd.DataFrame,
    trips_performed: pd.DataFrame,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Keep the trips on the routes analyzed and drop the stop visits of the other trips.

    Runs before any date statistic, so cancellations, duplicates or missing records on a
    route outside the filters cannot flag or exclude a service date. A visit whose trip is
    absent from ``trips_performed`` has no known route; it is kept, so :func:`join_trips`
    still reports it.

    Args:
        stop_visits: The TIDES ``stop_visits`` table as read.
        trips_performed: The TIDES ``trips_performed`` table as read.
        include: Route IDs to keep; empty keeps all.
        exclude: Route IDs to drop.

    Returns:
        ``(stop_visits, trips_performed)`` limited to the routes analyzed.

    Raises:
        InputDataError: If no trip is left on the routes analyzed.
    """
    if not include and not exclude:
        return stop_visits, trips_performed
    route = trips_performed["route_id"].fillna("").astype(str).str.strip()
    keep = ~route.isin({str(r).strip() for r in exclude})
    if include:
        keep &= route.isin({str(r).strip() for r in include})
    if not keep.any():
        raise InputDataError(
            "No trips_performed rows are left after the route filters; check "
            "ROUTES_TO_INCLUDE / ROUTES_TO_EXCLUDE."
        )
    keys = ["service_date", "trip_id_performed"]
    if not keep.all() and all(c in stop_visits.columns for c in keys):
        trip_keys = trips_performed[keys].assign(
            service_date=_parse_dates(trips_performed["service_date"])
        )
        visit_keys = pd.MultiIndex.from_frame(
            stop_visits[keys].assign(service_date=_parse_dates(stop_visits["service_date"]))
        )
        other = visit_keys.isin(pd.MultiIndex.from_frame(trip_keys.loc[~keep]))
        other &= ~visit_keys.isin(pd.MultiIndex.from_frame(trip_keys.loc[keep]))
        stop_visits = stop_visits.loc[~other]
    return stop_visits, trips_performed.loc[keep]


def label_blank_groups(
    df: pd.DataFrame, group_cols: Sequence[str], warn: bool = True
) -> pd.DataFrame:
    """Replace blank grouping values with ``"(blank)"`` so they form their own group.

    Args:
        df: Rows to label.
        group_cols: The grouping columns (any not in *df* are ignored).
        warn: Whether to warn about the blanks found.

    Returns:
        A copy of *df* with the grouping columns as stripped text.
    """
    out = df.copy()
    for col in group_cols:
        if col not in out.columns:
            continue
        text = out[col].fillna("").astype(str).str.strip()
        blank = text == ""
        if blank.any() and warn:
            logging.warning(
                "%d row(s) have a blank %s; they are reported as %s.",
                int(blank.sum()),
                col,
                BLANK_LABEL,
            )
        out[col] = text.where(~blank, BLANK_LABEL)
    return out


# =============================================================================
# RIDERSHIP AGGREGATION
# =============================================================================


def level_columns(level: str, columns: Iterable[str]) -> Optional[List[str]]:
    """Return *level*'s key columns found in *columns*, or ``None`` if a required one is missing.

    Args:
        level: A key of :data:`LEVELS`.
        columns: The columns available.

    Returns:
        The key columns, in order, or ``None``.
    """
    available = set(columns)
    cols: List[str] = []
    for col, required in LEVELS[level]:
        if col in available:
            cols.append(col)
        elif required:
            return None
    return cols


def missing_level_columns(level: str, columns: Iterable[str]) -> List[str]:
    """Return the required key columns of *level* that are not in *columns*."""
    available = set(columns)
    return [col for col, required in LEVELS[level] if required and col not in available]


def add_performed_trip_key(df: pd.DataFrame) -> pd.DataFrame:
    """Add ``_trip``, one value per performed trip (service date + trip_id_performed)."""
    trip = df["service_date"].astype(str) + "|" + df["trip_id_performed"].astype(str)
    return df.assign(_trip=trip)


def observed_dates(df: pd.DataFrame, keys: Sequence[str]) -> pd.DataFrame:
    """Count the distinct service dates per group.

    Args:
        df: Rows with ``service_date`` and the *keys* columns.
        keys: Grouping columns.

    Returns:
        One row per group with a ``days_observed`` column.
    """
    counts = df.groupby(list(keys), sort=False, dropna=False)["service_date"].nunique()
    return counts.rename("days_observed").reset_index()


def _sort_table(
    table: pd.DataFrame,
    sort_cols: Sequence[str],
    day_order: Sequence[str],
    periods: Sequence[TimePeriod] = (),
) -> pd.DataFrame:
    """Sort *table* by *sort_cols*, with day types and time periods in configured order."""
    work = table.copy()
    order_cols: List[str] = []
    helpers: List[str] = []
    period_rank = {p.name: i for i, p in enumerate(periods)}
    for col in sort_cols:
        if col == "day_type":
            rank = {d: i for i, d in enumerate(day_order)}
            work["_day_rank"] = work["day_type"].map(rank).fillna(len(rank))
            order_cols.append("_day_rank")
            helpers.append("_day_rank")
        elif col == "time_period" and period_rank:
            work["_period_rank"] = work["time_period"].map(period_rank).fillna(len(period_rank))
            order_cols.append("_period_rank")
            helpers.append("_period_rank")
        else:
            order_cols.append(col)
    work = work.sort_values(order_cols, kind="stable")
    return work.drop(columns=helpers).reset_index(drop=True)


def _cut_keys(cut: str) -> Tuple[List[str], List[str]]:
    """Split a time cut's columns into date-level keys and time-of-day keys.

    Args:
        cut: A key of :data:`TIME_CUTS`.

    Returns:
        ``(date keys, time keys)``: ``["day_type"]`` plus ``"month"`` when the cut
        has one, and ``[]``, ``["time_period"]`` or ``["hour"]``.
    """
    temporal = TIME_CUTS[cut]
    date_keys = ["day_type", *[t for t in temporal if t == "month"]]
    time_keys = [t for t in temporal if t != "month"]
    return date_keys, time_keys


def summarize_ridership(
    df: pd.DataFrame,
    level: str,
    cut: str,
    periods: Sequence[TimePeriod],
    system_days: pd.DataFrame,
    day_order: Sequence[str],
) -> pd.DataFrame:
    """Aggregate stop visits to one ridership table (one level crossed with one time cut).

    Averages divide each group's totals by ``days_observed``: the service dates
    of its day type (and month) with any observed visit system-wide, or, for the
    trip levels, the dates that trip was observed.

    Args:
        df: Prepared stop visits (``day_type``, ``month``, ``time_period``,
            ``hour``, ``boardings``, ``alightings`` and the level's key columns).
        level: A key of :data:`LEVELS`; its required columns must be present.
        cut: A key of :data:`TIME_CUTS`.
        periods: The checked time periods (their order sets the row order).
        system_days: ``days_observed`` per day type (and month, for month cuts).
        day_order: Output order of the day types.

    Returns:
        The table: date keys, level keys, time keys, then the measures.
    """
    level_cols = level_columns(level, df.columns) or []
    date_keys, time_keys = _cut_keys(cut)
    keys = [*date_keys, *level_cols, *time_keys]
    base = df if "_trip" in df.columns else add_performed_trip_key(df)
    work = base
    if time_keys:
        # Visits with no readable time count only in the tables without a time of day.
        work = base.loc[base[time_keys[0]].notna()]
        if time_keys == ["hour"]:
            work = work.assign(hour=work["hour"].astype(int))
    agg = (
        work.groupby(keys, sort=False, dropna=False)
        .agg(
            total_boardings=("boardings", "sum"),
            total_alightings=("alightings", "sum"),
            stop_visits=("boardings", "size"),
            trips_observed=("_trip", "nunique"),
        )
        .reset_index()
    )
    if time_keys == ["time_period"] and level in ZERO_FILL_LEVELS:
        names = pd.DataFrame({"time_period": [p.name for p in periods]})
        grid = work[[*date_keys, *level_cols]].drop_duplicates().merge(names, how="cross")
        agg = grid.merge(agg, on=keys, how="left")
        for col in ("total_boardings", "total_alightings", "stop_visits", "trips_observed"):
            agg[col] = agg[col].fillna(0)

    if level in TRIP_LEVELS:
        trip_keys = [*date_keys, *[c for c in level_cols if c != "stop_id"]]
        agg = agg.merge(observed_dates(base, trip_keys), on=trip_keys, how="left")
    else:
        agg = agg.merge(system_days, on=date_keys, how="left")
    agg["stop_visits"] = agg["stop_visits"].astype(int)
    agg["trips_observed"] = agg["trips_observed"].astype(int)
    agg["days_observed"] = agg["days_observed"].fillna(0).astype(int)

    days = agg["days_observed"].where(agg["days_observed"] > 0)
    daily_boardings = agg["total_boardings"] / days
    agg["avg_daily_boardings"] = daily_boardings.round(2)
    agg["avg_daily_alightings"] = (agg["total_alightings"] / days).round(2)
    trips = agg["trips_observed"].where(agg["trips_observed"] > 0)
    agg["avg_boardings_per_trip"] = (agg["total_boardings"] / trips).round(2)

    time_cols = list(time_keys)
    measures = ["days_observed", "avg_daily_boardings", "avg_daily_alightings"]
    if time_keys == ["time_period"]:
        by_name = {p.name: p for p in periods}
        agg["period_start"] = agg["time_period"].map(lambda n: _clock(by_name[n].start))
        agg["period_end"] = agg["time_period"].map(lambda n: _clock(by_name[n].end))
        hours = agg["time_period"].map(lambda n: by_name[n].minutes / 60)
        agg["period_hours"] = hours.round(2)
        agg["avg_daily_boardings_per_period_hour"] = (daily_boardings / hours).round(2)
        time_cols = ["time_period", "period_start", "period_end", "period_hours"]
        measures.append("avg_daily_boardings_per_period_hour")
    elif time_keys == ["hour"]:
        agg["hour"] = agg["hour"].astype(int)
        agg["hour_label"] = agg["hour"].map(lambda h: minutes_to_hhmm(h * 60))
        time_cols = ["hour", "hour_label"]
    measures += [
        "total_boardings",
        "total_alightings",
        "stop_visits",
        "trips_observed",
        "avg_boardings_per_trip",
    ]
    agg["total_boardings"] = agg["total_boardings"].round(2)
    agg["total_alightings"] = agg["total_alightings"].round(2)
    table = _sort_table(agg, keys, day_order, periods)
    return table[[*date_keys, *level_cols, *time_cols, *measures]]


def build_service_cut_tables(visits: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """Build the per-day-type trip tables ``service_cut_impact_gpd.py`` reads.

    Each trip's boardings at each stop are averaged over the dates that trip
    was observed in the day type.

    Args:
        visits: Prepared stop visits (``day_type``, ``trip_id``, ``boardings``,
            and ``stop_id`` when present).

    Returns:
        ``{day_type: frame}`` with columns ``trip_id``, ``stop_id``,
        ``avg_daily_boardings``.
    """
    work = visits.assign(_stop=visits["stop_id"] if "stop_id" in visits.columns else "")
    tables: Dict[str, pd.DataFrame] = {}
    for day_type, sub in work.groupby("day_type", sort=False):
        trip_dates = sub.groupby("trip_id")["service_date"].nunique()
        table = sub.groupby(["trip_id", "_stop"])["boardings"].sum().reset_index()
        table["avg_daily_boardings"] = (
            table["boardings"] / table["trip_id"].map(trip_dates)
        ).round(2)
        table = table.rename(columns={"_stop": "stop_id"})
        tables[str(day_type)] = table[["trip_id", "stop_id", "avg_daily_boardings"]]
    return tables


# =============================================================================
# MAXIMUM LOAD
# =============================================================================


def compute_trip_max_load(stop_visits: pd.DataFrame) -> pd.DataFrame:
    """Reduce stop visits to one maximum-load record per performed trip.

    A performed trip is a (``service_date``, ``trip_id_performed``) pair, since
    the ID alone may repeat every day. For each one the row carrying the largest
    ``departure_load`` is kept, yielding the trip's maximum load and the stop
    where it occurs (the peak load point); ties go to the earliest stop. Trips
    with no usable load reading are dropped.

    Args:
        stop_visits: Stop visits with ``service_date``, ``trip_id_performed`` and
            ``departure_load`` (text or numeric), plus ``stop_id`` and
            ``trip_stop_sequence`` when available.

    Returns:
        DataFrame with one row per trip and columns ``trip_id_performed``,
        ``service_date``, ``max_load``, ``peak_stop_id``, and
        ``peak_stop_sequence``.
    """
    columns = [
        "trip_id_performed",
        "service_date",
        "max_load",
        "peak_stop_id",
        "peak_stop_sequence",
    ]
    if "departure_load" not in stop_visits.columns:
        return pd.DataFrame(columns=columns)
    loads = pd.to_numeric(stop_visits["departure_load"], errors="coerce")
    usable = stop_visits.assign(departure_load=loads).loc[loads.notna()].copy()
    if usable.empty:
        return pd.DataFrame(columns=columns)

    # Sort so idxmax breaks ties on the earliest stop in the sequence.
    trip_keys = ["service_date", "trip_id_performed"]
    sort_cols = list(trip_keys)
    if "trip_stop_sequence" in usable.columns:
        usable["trip_stop_sequence"] = pd.to_numeric(usable["trip_stop_sequence"], errors="coerce")
        sort_cols.append("trip_stop_sequence")
    usable = usable.sort_values(sort_cols, kind="stable")

    peak_idx = usable.groupby(trip_keys, dropna=False)["departure_load"].idxmax()
    peak = usable.loc[peak_idx]

    out = pd.DataFrame(
        {
            "trip_id_performed": peak["trip_id_performed"].to_numpy(),
            "service_date": peak["service_date"].to_numpy(),
            "max_load": peak["departure_load"].to_numpy(),
            "peak_stop_id": peak["stop_id"].to_numpy() if "stop_id" in peak.columns else np.nan,
            "peak_stop_sequence": peak["trip_stop_sequence"].to_numpy()
            if "trip_stop_sequence" in peak.columns
            else np.nan,
        }
    )
    return out.reset_index(drop=True)


def build_trip_max_load(
    joined: pd.DataFrame,
    periods: Sequence[TimePeriod],
    vehicle_capacity: int,
    cutover_hour: int = LATE_NIGHT_CUTOVER_HOUR,
) -> pd.DataFrame:
    """Build the per-performed-trip maximum-load table with its trip attributes.

    Each trip is placed in a time period and an hour by its start time
    (``schedule_trip_start``, else ``actual_trip_start``); trips with neither
    are labeled ``UNCLASSIFIED`` and have no hour.

    Args:
        joined: Joined stop visits (output of :func:`join_trips` and
            :func:`add_trip_key`), Skipped visits included.
        periods: The checked time periods.
        vehicle_capacity: Capacity used for the load factor.
        cutover_hour: First hour of the service day.

    Returns:
        One row per performed trip with ``max_load``, the peak load point, trip
        attributes, ``time_period``, ``hour``, ``month`` and ``load_factor``.
    """
    per_trip = compute_trip_max_load(joined)
    if per_trip.empty:
        return per_trip
    keys = ["service_date", "trip_id_performed"]
    attrs = [
        c
        for c in (
            "route_id",
            "direction_id",
            "route_type_agency",
            "trip_id",
            "schedule_trip_start",
            "actual_trip_start",
        )
        if c in joined.columns
    ]
    first = joined.drop_duplicates(keys)[[*keys, *attrs]]
    out = per_trip.assign(service_date=pd.to_datetime(per_trip["service_date"])).merge(
        first, on=keys, how="left"
    )
    start_text = _first_present(out, ("schedule_trip_start", "actual_trip_start"))
    minutes = minute_of_day(start_text)
    lookup = period_lookup(periods)
    labels = pd.Series(UNCLASSIFIED, index=out.index, dtype="object")
    known = minutes.notna()
    labels.loc[known] = lookup[minutes.loc[known].to_numpy(dtype=int)]
    out["time_period"] = labels
    out["hour"] = service_day_hour(start_text, out["service_date"], cutover_hour)
    out["month"] = out["service_date"].dt.strftime("%Y-%m")
    out["max_load"] = pd.to_numeric(out["max_load"], errors="coerce")
    if vehicle_capacity > 0:
        out["load_factor"] = (out["max_load"] / vehicle_capacity).round(4)
    else:
        out["load_factor"] = np.nan
    return out


def _p85(series: pd.Series) -> float:
    """Return the 85th percentile of *series* (NaN for an empty series)."""
    arr = series.to_numpy(dtype=float)
    if arr.size == 0:
        return float("nan")
    return float(np.percentile(arr, 85))


def summarize_max_load(
    per_trip: pd.DataFrame,
    level: str,
    cut: str,
    vehicle_capacity: int,
    day_order: Sequence[str],
    periods: Sequence[TimePeriod],
) -> pd.DataFrame:
    """Aggregate per-trip maxima to summary statistics (one level by one time cut).

    Max-load statistics do not compose across grains, so every table is computed
    from the per-trip rows. Trips with no start time are left out of the hour cut.

    Args:
        per_trip: Output of :func:`build_trip_max_load` with ``day_type`` added.
        level: A key of :data:`MAX_LOAD_LEVELS`; its required columns must be present.
        cut: A key of :data:`TIME_CUTS`.
        vehicle_capacity: Capacity used to flag over-capacity trips.
        day_order: Output order of the day types.
        periods: The checked time periods (their order sets the row order).

    Returns:
        The table: keys, then ``trips``, ``mean_max_load``, ``median_max_load``,
        ``p85_max_load``, ``peak_max_load``, ``mean_load_factor`` and
        ``pct_trips_over_capacity``.
    """
    level_cols = level_columns(level, per_trip.columns) or []
    date_keys, time_keys = _cut_keys(cut)
    keys = [*date_keys, *level_cols, *time_keys]
    work = per_trip
    if time_keys == ["hour"]:
        work = work.loc[work["hour"].notna()].assign(hour=lambda d: d["hour"].astype(int))
    work = work.assign(_over=(work["max_load"] > vehicle_capacity).astype(float))
    agg = (
        work.groupby(keys, sort=False, dropna=False)
        .agg(
            trips=("max_load", "size"),
            mean_max_load=("max_load", "mean"),
            median_max_load=("max_load", "median"),
            p85_max_load=("max_load", _p85),
            peak_max_load=("max_load", "max"),
            mean_load_factor=("load_factor", "mean"),
            pct_trips_over_capacity=("_over", "mean"),
        )
        .reset_index()
    )
    agg["mean_max_load"] = agg["mean_max_load"].round(2)
    agg["median_max_load"] = agg["median_max_load"].round(2)
    agg["p85_max_load"] = agg["p85_max_load"].round(2)
    agg["mean_load_factor"] = agg["mean_load_factor"].round(4)
    agg["pct_trips_over_capacity"] = (agg["pct_trips_over_capacity"] * 100.0).round(1)
    time_cols = list(time_keys)
    if time_keys == ["hour"]:
        agg["hour_label"] = agg["hour"].map(lambda h: minutes_to_hhmm(h * 60))
        time_cols = ["hour", "hour_label"]
    table = _sort_table(agg, keys, day_order, periods)
    measures = [
        "trips",
        "mean_max_load",
        "median_max_load",
        "p85_max_load",
        "peak_max_load",
        "mean_load_factor",
        "pct_trips_over_capacity",
    ]
    return table[[*date_keys, *level_cols, *time_cols, *measures]]


def build_max_load_by_trip_export(
    per_trip: pd.DataFrame, day_order: Sequence[str], periods: Sequence[TimePeriod]
) -> pd.DataFrame:
    """Order the per-trip maximum-load rows for ``max_load_by_performed_trip.csv``.

    Args:
        per_trip: Per-trip rows with ``day_type`` added.
        day_order: Output order of the day types.
        periods: The checked time periods.

    Returns:
        A column-ordered, sorted copy.
    """
    cols = [
        "service_date",
        "day_type",
        "month",
        "time_period",
        "route_id",
        "direction_id",
        "route_type_agency",
        "trip_id",
        "trip_id_performed",
        "schedule_trip_start",
        "peak_stop_id",
        "peak_stop_sequence",
        "max_load",
        "load_factor",
    ]
    out = per_trip[[c for c in cols if c in per_trip.columns]].copy()
    out["service_date"] = pd.to_datetime(out["service_date"]).dt.strftime("%Y-%m-%d")
    sort_cols = [
        c
        for c in ("day_type", "route_id", "direction_id", "schedule_trip_start", "service_date")
        if c in out.columns
    ]
    return _sort_table(out, sort_cols, day_order, periods)


# =============================================================================
# LOW-RIDERSHIP TRIPS
# =============================================================================


# pandas 2 infers one format from the first value and turns values written
# another way (e.g. without fractional seconds) into NaT unless ISO 8601 or mixed
# formats are asked for; pandas 1 (older ArcGIS Pro) parses value by value and
# has neither option.
_PANDAS_MAJOR: int = int(pd.__version__.split(".", 1)[0])


def parse_utc_timestamps(values: pd.Series) -> pd.Series:
    """Parse timestamps to UTC, whichever ISO 8601 forms they mix.

    Values with and without fractional seconds, a ``Z`` or a numeric UTC offset
    all parse, whatever order they come in; values without an offset are taken
    as UTC. Anything that is not ISO 8601 is handed to pandas' mixed-format
    parser.

    Args:
        values: Timestamps as text.

    Returns:
        UTC datetimes, NaT where the value is blank or unreadable.
    """
    text = values.astype("string").str.strip()
    text = text.mask(text == "", pd.NA)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if _PANDAS_MAJOR < 2:
            return pd.to_datetime(text.astype(object), errors="coerce", utc=True)
        stamps = pd.to_datetime(text, errors="coerce", utc=True, format="ISO8601")
        rest = stamps.isna() & text.notna()
        if rest.any():
            try:
                others = pd.to_datetime(text[rest], errors="coerce", utc=True, format="mixed")
            except (ValueError, TypeError):
                others = None
            if others is not None:
                stamps.loc[rest] = others
    return stamps


def _trip_duration_hours(performed: pd.DataFrame) -> pd.Series:
    """Per-row trip duration in hours from trips_performed start/end times.

    Prefers ``actual_trip_start``/``actual_trip_end`` and falls back to
    ``schedule_trip_start``/``schedule_trip_end`` per row. Rows where neither
    pair parses to a positive duration come back NaN.
    """
    duration = pd.Series(float("nan"), index=performed.index)
    for start_col, end_col in (
        ("actual_trip_start", "actual_trip_end"),
        ("schedule_trip_start", "schedule_trip_end"),
    ):
        if start_col not in performed.columns or end_col not in performed.columns:
            continue
        start = parse_utc_timestamps(performed[start_col])
        end = parse_utc_timestamps(performed[end_col])
        hours = (end - start).dt.total_seconds() / 3600.0
        duration = duration.fillna(hours.where(hours > 0))
    return duration


def build_trip_rows(
    visits: pd.DataFrame, cutover_hour: int = LATE_NIGHT_CUTOVER_HOUR
) -> pd.DataFrame:
    """Summarize each scheduled trip per day type for the low-ridership flag.

    Args:
        visits: Prepared stop visits (``day_type``, ``trip_id``, ``boardings``,
            ``hour``, ``_minute`` and the trips_performed time columns).
        cutover_hour: First hour of the service day.

    Returns:
        One row per day type and trip: ``route_id``, ``direction_id``,
        ``trip_id``, ``start_time`` (service-day clock), ``hour``,
        ``avg_daily_boardings`` (averaged over the dates the trip was observed),
        ``pass_per_hour`` (boardings per hour of running time, both summed over
        the performed trips with a running time),
        ``days_observed`` and ``start_minutes``.
    """
    columns = [
        "day_type",
        "route_id",
        "direction_id",
        "trip_id",
        "start_time",
        "hour",
        "avg_daily_boardings",
        "pass_per_hour",
        "days_observed",
        "start_minutes",
    ]
    if visits.empty:
        return pd.DataFrame(columns=columns)
    work = visits.copy()
    for col in ("route_id", "direction_id"):
        if col not in work.columns:
            work[col] = ""
    work["_duration"] = _trip_duration_hours(work)
    start_text = _first_present(work, ("schedule_trip_start", "actual_trip_start"))
    start_hour = service_day_hour(start_text, work["service_date"], cutover_hour)
    start_minute = minute_of_day(start_text)
    start = start_hour * 60 + start_minute % 60
    work["_start"] = start.fillna(work["hour"] * 60 + work["_minute"] % 60)

    runs = work.groupby(["day_type", "service_date", "trip_id_performed"], sort=False).agg(
        trip_id=("trip_id", "first"),
        route_id=("route_id", "first"),
        direction_id=("direction_id", "first"),
        boardings=("boardings", "sum"),
        start=("_start", "min"),
        duration=("_duration", "first"),
    )
    runs = runs.reset_index()
    # Boardings per running hour divide boardings by hours over the same performed
    # trips (TIDES allows several performed trips per scheduled trip and date).
    timed = runs["duration"] > 0
    runs["timed_boardings"] = runs["boardings"].where(timed, 0.0)
    runs["timed_hours"] = runs["duration"].where(timed, 0.0)
    rows = runs.groupby(["day_type", "trip_id"], sort=False, as_index=False).agg(
        route_id=("route_id", "first"),
        direction_id=("direction_id", "first"),
        start_minutes=("start", "min"),
        boardings=("boardings", "sum"),
        days_observed=("service_date", "nunique"),
        timed_boardings=("timed_boardings", "sum"),
        timed_hours=("timed_hours", "sum"),
    )
    rows["avg_daily_boardings"] = rows["boardings"] / rows["days_observed"]
    rows["pass_per_hour"] = rows["timed_boardings"] / rows["timed_hours"].where(
        rows["timed_hours"] > 0
    )
    rows["hour"] = (rows["start_minutes"] // 60).astype("Int64")
    rows["start_time"] = rows["start_minutes"].map(minutes_to_hhmm)
    return rows[columns]


def flag_low_ridership(
    trip_rows: pd.DataFrame,
    measure: str,
    threshold: float,
    out_path: Path,
    day_order: Sequence[str],
) -> int:
    """Log and export trips whose *measure* falls below *threshold*.

    Flagged trips are written to *out_path* sorted by day type, route and start
    time, and a warning is logged per day type so low performers surface in the
    console and run log even when nobody opens the CSV. When no trip qualifies
    the file is still written, with its header only, so a previous run's results
    never linger; when the flag is off, a previous file is removed.

    Args:
        trip_rows: Output of :func:`build_trip_rows`.
        measure: A key of :data:`LOW_RIDERSHIP_MEASURES`. Trips with no value
            (no running time in trips_performed) are skipped with a warning.
        threshold: Trips with *measure* strictly below this are flagged; values
            <= 0 switch the flag off.
        out_path: Destination CSV (written whenever the flag is on).
        day_order: Output order of the day types.

    Returns:
        Number of trips flagged.
    """
    if threshold <= 0:
        if out_path.exists():
            out_path.unlink()
            logging.info("Low-ridership flag is off; removed the previous %s.", out_path.name)
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = [c for c in trip_rows.columns if c != "start_minutes"]
    if trip_rows.empty:
        pd.DataFrame(columns=header).to_csv(out_path, index=False)
        return 0
    column = LOW_RIDERSHIP_MEASURES[measure]
    values = trip_rows[column]
    missing = int(values.isna().sum())
    if missing:
        logging.warning(
            "%d trip(s) have no %s value (no running time in trips_performed) and were "
            "not checked for the low-ridership flag.",
            missing,
            measure,
        )
    flagged = trip_rows.loc[values < threshold].copy()
    if flagged.empty:
        logging.info(
            "No trips below %.1f %s (%d trips checked).",
            threshold,
            measure,
            len(trip_rows) - missing,
        )
        pd.DataFrame(columns=header).to_csv(out_path, index=False)
        return 0
    flagged = _sort_table(
        flagged, ["day_type", "route_id", "direction_id", "start_minutes"], day_order
    )
    flagged["avg_daily_boardings"] = flagged["avg_daily_boardings"].round(2)
    flagged["pass_per_hour"] = flagged["pass_per_hour"].round(2)
    flagged = flagged.drop(columns="start_minutes")
    flagged.to_csv(out_path, index=False)
    for day_type in [d for d in day_order if d in set(flagged["day_type"])]:
        sub = flagged.loc[flagged["day_type"] == day_type]
        logging.warning(
            "%s: %d of %d trip(s) below %.1f %s, on %d route(s).",
            day_type,
            len(sub),
            int((trip_rows["day_type"] == day_type).sum()),
            threshold,
            measure,
            sub["route_id"].nunique(),
        )
    logging.info("Wrote: %s (%d rows)", out_path, len(flagged))
    return len(flagged)


# =============================================================================
# CHARTS
# =============================================================================


def _sanitize_token(name: object) -> str:
    """Reduce a label to a filesystem-safe token."""
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name).strip()).strip("_")
    return token or "unnamed"


def _style_axes(ax: plt.Axes, title: str, ylabel: str) -> None:
    """Apply the shared chart styling (light grid, no top/right spines)."""
    ax.tick_params(axis="y", labelsize=8, colors=_INK_COLOR)
    ax.set_ylabel(ylabel, fontsize=9, color=_INK_COLOR)
    ax.set_title(title, fontsize=10, color="#0b0b0b", loc="left")
    ax.grid(axis="y", color=_GRID_COLOR, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(_GRID_COLOR)


def draw_bar_chart(
    labels: Sequence[str],
    series: Sequence[Tuple[str, Sequence[float]]],
    title: str,
    ylabel: str,
    out_path: Path,
) -> None:
    """Draw one bar chart PNG with one or two series side by side.

    Args:
        labels: Category labels along the x axis.
        series: ``(name, values)`` pairs, one value per label; a legend is drawn
            when there is more than one.
        title: Chart title.
        ylabel: Y-axis label.
        out_path: PNG destination.
    """
    fig, ax = plt.subplots(figsize=(8.0, 3.2))
    x = np.arange(len(labels))
    width = 0.72 / max(len(series), 1)
    for i, (name, values) in enumerate(series):
        offset = (i - (len(series) - 1) / 2) * width
        color = _SERIES_COLORS[i % len(_SERIES_COLORS)]
        ax.bar(x + offset, list(values), width, color=color, label=name)
    ax.set_xticks(list(x))
    ax.set_xticklabels(list(labels), rotation=45, ha="right", fontsize=7, color=_INK_COLOR)
    _style_axes(ax, title, ylabel)
    if len(series) > 1:
        # Above the plot, beside the title, so the legend never covers a bar.
        ax.legend(
            fontsize=7,
            frameon=False,
            loc="lower right",
            bbox_to_anchor=(1.0, 1.0),
            ncol=len(series),
        )
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def _group_label(level: str, values: Sequence[object]) -> Tuple[str, str]:
    """Return a chart title fragment and filename token for one group of *level*."""
    parts = [str(v) for v in values]
    if level == "system":
        return "All routes", "system"
    if level == "service_type":
        return f"{parts[0]} service", parts[0]
    if level == "route":
        return f"Route {parts[0]}", parts[0]
    return f"Route {parts[0]} direction {parts[1]}", f"{parts[0]}_dir{parts[1]}"


def export_summary_charts(
    tables: Mapping[Tuple[str, str], pd.DataFrame],
    chart_levels: Sequence[str],
    series_columns: Sequence[Tuple[str, str]],
    ylabel: str,
    out_dir: Path,
    periods: Sequence[TimePeriod],
    fill_missing: float = 0.0,
) -> int:
    """Draw one chart per group and day type for each chartable table.

    Charts cover the levels in *chart_levels* crossed with the time period, hour
    and month cuts (whichever were exported). Hours run continuously across a
    table's range so charts of one table line up.

    Args:
        tables: ``{(level, cut): table}``.
        chart_levels: Levels to chart.
        series_columns: ``(legend name, column)`` pairs to draw.
        ylabel: Y-axis label.
        out_dir: Folder for this family of charts.
        periods: The checked time periods (x order for time-period charts).
        fill_missing: Value drawn for a period, hour or month with no row.

    Returns:
        Number of PNGs written.
    """
    written = 0
    for (level, cut), table in tables.items():
        if level not in chart_levels or cut not in CHART_CUTS or table.empty:
            continue
        x_field = TIME_CUTS[cut][0]
        if x_field == "time_period":
            categories: List[object] = [p.name for p in periods]
            labels = [str(c) for c in categories]
        elif x_field == "hour":
            categories = list(range(int(table["hour"].min()), int(table["hour"].max()) + 1))
            labels = [minutes_to_hhmm(int(h) * 60) for h in categories]
        else:
            categories = sorted(table[x_field].dropna().unique().tolist())
            labels = [str(c) for c in categories]
        level_cols = level_columns(level, table.columns) or []
        folder = out_dir / f"{level}_by_{cut}"
        folder.mkdir(parents=True, exist_ok=True)
        for keys, sub in table.groupby(["day_type", *level_cols], sort=False):
            key_tuple = keys if isinstance(keys, tuple) else (keys,)
            day_type, group_values = key_tuple[0], key_tuple[1:]
            label, token = _group_label(level, group_values)
            series = [
                (
                    name,
                    sub.groupby(x_field)[column]
                    .sum()
                    .reindex(categories)
                    .fillna(fill_missing)
                    .to_numpy(dtype=float)
                    .tolist(),
                )
                for name, column in series_columns
            ]
            out_path = folder / f"{_sanitize_token(token)}_{_sanitize_token(day_type)}.png"
            title = f"{label} — {day_type}, by {x_field.replace('_', ' ')}"
            draw_bar_chart(labels, series, title, ylabel, out_path)
            written += 1
    return written


def draw_trip_chart(
    sub: pd.DataFrame,
    title: str,
    column: str,
    ylabel: str,
    threshold: float,
    out_path: Path,
    y_max: Optional[float],
) -> None:
    """Draw one per-trip bar chart PNG for a single route, direction and day type.

    One bar per trip in start-time order. When *threshold* is positive it is
    drawn as a dashed line and bars below it are highlighted, so the flag is
    carried by both position and color; a legend names both.

    Args:
        sub: Per-trip rows, already sorted by start time, with a ``_label`` column.
        title: Chart title.
        column: Per-trip column to plot.
        ylabel: Y-axis label.
        threshold: Low-ridership threshold; <= 0 draws no line or highlight.
        out_path: PNG destination.
        y_max: Shared y-axis limit (None lets matplotlib autoscale).
    """
    values = sub[column].astype(float).tolist()
    colors = [_FLAG_COLOR if threshold > 0 and v < threshold else _SERIES_COLORS[0] for v in values]

    fig, ax = plt.subplots(figsize=(8.0, 3.2))
    ax.bar(range(len(values)), values, color=colors, width=0.72)
    # Floor the axis width so a route with few trips keeps bars proportioned.
    ax.set_xlim(-0.5, max(len(values), 12) - 0.5)
    step = max(1, len(values) // 24)  # keep x labels legible on busy routes
    ticks = list(range(0, len(values), step))
    ax.set_xticks(ticks)
    ax.set_xticklabels(
        [sub["_label"].iloc[i] for i in ticks],
        rotation=45,
        ha="right",
        fontsize=7,
        color=_INK_COLOR,
    )
    _style_axes(ax, title, ylabel)
    if y_max is not None and y_max > 0:
        ax.set_ylim(0, y_max)
    if threshold > 0:
        ax.axhline(
            threshold,
            linestyle="--",
            linewidth=1.2,
            color=_FLAG_COLOR,
            label=f"threshold ({threshold:g})",
        )
        if any(c == _FLAG_COLOR for c in colors):
            ax.bar(0, 0, color=_FLAG_COLOR, label="below threshold")
        ax.legend(fontsize=7, frameon=False, loc="upper right")
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def export_trip_charts(
    trip_rows: pd.DataFrame, measure: str, threshold: float, out_dir: Path
) -> int:
    """Write one per-trip chart per route, direction and day type.

    The y-axis is shared across all routes within a day type (and stretched to
    keep the threshold line visible) so charts compare directly. Trips with no
    value for *measure* cannot be placed on the scale and are left off.

    Args:
        trip_rows: Output of :func:`build_trip_rows`.
        measure: A key of :data:`LOW_RIDERSHIP_MEASURES`.
        threshold: Low-ridership threshold; <= 0 draws plain charts.
        out_dir: Charts folder (created if needed).

    Returns:
        Number of PNGs written.
    """
    column = LOW_RIDERSHIP_MEASURES[measure]
    rows = trip_rows.loc[trip_rows[column].notna()].copy()
    if rows.empty:
        logging.warning("No trips have a %s value; skipping per-trip charts.", measure)
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    labels = rows["start_time"].astype(str).str.strip()
    rows["_label"] = labels.where(labels != "", rows["trip_id"].astype(str))
    y_by_day = rows.groupby("day_type")[column].max() * 1.05
    if threshold > 0:
        y_by_day = y_by_day.clip(lower=threshold * 1.2)
    ylabel = {
        "pass_per_hour": "Avg boardings / running hour",
        "boardings": "Avg daily boardings",
    }[measure]
    written = 0
    for (day_type, route, direction), sub in rows.groupby(
        ["day_type", "route_id", "direction_id"], sort=False
    ):
        sub = sub.sort_values("start_minutes")
        label = f"Route {route}"
        stem = f"route_{_sanitize_token(route)}"
        if str(direction) not in ("", BLANK_LABEL):
            label = f"{label} direction {direction}"
            stem = f"{stem}_dir{_sanitize_token(direction)}"
        out_path = out_dir / f"{stem}_{_sanitize_token(day_type)}.png"
        draw_trip_chart(
            sub,
            f"{label} — {day_type} {measure} by trip",
            column,
            ylabel,
            threshold,
            out_path,
            float(y_by_day[day_type]),
        )
        written += 1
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


def write_run_log(
    log_path: Path,
    settings_lines: Sequence[str],
    periods: Sequence[TimePeriod],
    periods_source: str,
    summary_lines: Sequence[str],
) -> bool:
    """Write the run-log sidecar into the output folder.

    Args:
        log_path: Where to write the log.
        settings_lines: The settings actually used (after CLI overrides).
        periods: The time periods used.
        periods_source: Where the time periods came from.
        summary_lines: Build summary lines.

    Returns:
        True if the log was written, False otherwise.
    """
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
        RUN_LOG_TITLE,
        "=" * 72,
        f"Run timestamp:    {dt.datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {log_path.parent}",
        f"Source script:    {source_display}",
        "",
        "-" * 72,
        "SETTINGS USED",
        "-" * 72,
        *settings_lines,
        "",
        "-" * 72,
        f"TIME PERIODS USED (from {periods_source})",
        "-" * 72,
        "# Same format as a time-periods file; copy these lines into one to reuse them.",
        *(format_period(p) for p in periods),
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
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False
    logging.info("Run log saved to '%s'.", log_path)
    return True


# =============================================================================
# PIPELINE
# =============================================================================


def grain_filename(prefix: str, level: str, cut: str) -> str:
    """Return the CSV name for one grain, e.g. ``ridership_by_route_and_time_period.csv``."""
    suffix = "".join(f"_and_{col}" for col in TIME_CUTS[cut])
    return f"{prefix}_by_{level}{suffix}.csv"


def _write_csv(table: pd.DataFrame, path: Path, files: List[Path]) -> None:
    """Write *table* to *path* (creating its folder) and record the path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(path, index=False)
    files.append(path)


def schedule_for_run(
    audit_dates: Iterable[pd.Timestamp],
    feeds: Sequence[GtfsFeed],
    trips_performed: pd.DataFrame,
    settings: RunSettings,
) -> pd.DataFrame:
    """Build the run's GTFS schedule (see :func:`schedule_coverage`) for the routes in TIDES.

    The window runs from ``START_DATE`` (else the first audited date) to
    ``END_DATE`` (else the last), so dates with no TIDES records at all are
    included. Only routes with a ``trips_performed`` row in the window (and kept
    by the route filters) are checked; GTFS routes the export lacks entirely are
    named in a warning instead of flagging every date.

    Args:
        audit_dates: Dates already audited from the TIDES data.
        feeds: Loaded GTFS feeds (empty skips the check).
        trips_performed: The TIDES ``trips_performed`` table (all rows).
        settings: The run settings (date range and route filters).

    Returns:
        The schedule rows; empty without feeds or dates.
    """
    dates = sorted(audit_dates)
    if not feeds or (not dates and (settings.start_date is None or settings.end_date is None)):
        return schedule_coverage([], feeds, {})
    start = pd.Timestamp(settings.start_date) if settings.start_date else dates[0]
    end = pd.Timestamp(settings.end_date) if settings.end_date else dates[-1]
    schedule = schedule_coverage(
        pd.date_range(start, end, freq="D"), feeds, trip_records_by_date(trips_performed)
    )
    if schedule.empty or "route_id" not in trips_performed.columns:
        return schedule
    trip_dates = _parse_dates(trips_performed["service_date"])
    in_window = (trip_dates >= start) & (trip_dates <= end)
    tides_routes = set(trips_performed.loc[in_window, "route_id"].dropna().astype(str).str.strip())
    tides_routes.discard("")
    wanted = set(schedule["route_id"])
    if settings.routes_to_include:
        wanted &= {str(r).strip() for r in settings.routes_to_include}
    wanted -= {str(r).strip() for r in settings.routes_to_exclude}
    absent = sorted(wanted - tides_routes)
    if absent:
        logging.warning(
            "%d GTFS route(s) scheduled in the date range have no TIDES records at all and "
            "are left out of the schedule checks: %s",
            len(absent),
            ", ".join(absent[:10]) + (" ..." if len(absent) > 10 else ""),
        )
    return schedule.loc[schedule["route_id"].isin(wanted & tides_routes)].reset_index(drop=True)


def _resolve_run_settings(
    settings: RunSettings,
) -> Tuple[List[str], List[str], Dict[str, Tuple[int, ...]], List[str]]:
    """Check the settings that ``run`` cannot take on trust.

    Args:
        settings: The run settings.

    Returns:
        ``(levels, time cuts, day types, chart levels)``.

    Raises:
        TimePeriodError: If the periods do not cover the day exactly once.
        SettingsError: If any other setting is unusable.
    """
    problems = find_coverage_problems(settings.periods)
    if problems:
        raise TimePeriodError(
            _problem_report("The time periods do not cover the day exactly once:", problems)
        )
    if settings.levels is None:
        levels = resolve_flags(EXPORT_LEVELS, list(LEVELS), "EXPORT_LEVELS")
    else:
        levels = check_names(settings.levels, list(LEVELS), "levels")
    if settings.time_cuts is None:
        cuts = resolve_flags(EXPORT_TIME_CUTS, list(TIME_CUTS), "EXPORT_TIME_CUTS")
    else:
        cuts = check_names(settings.time_cuts, list(TIME_CUTS), "time cuts")
    day_types = build_day_types(
        DAY_TYPES if settings.day_types is None else settings.day_types,
        settings.holiday_day_type,
    )
    unknown_charts = [lv for lv in settings.chart_levels if lv not in CHARTABLE_LEVELS]
    if unknown_charts:
        raise SettingsError(
            f"CHART_LEVELS has entries that cannot be charted: {', '.join(unknown_charts)}. "
            f"Use any of {', '.join(CHARTABLE_LEVELS)}."
        )
    if settings.low_ridership_measure not in LOW_RIDERSHIP_MEASURES:
        raise SettingsError(
            f"LOW_RIDERSHIP_MEASURE must be one of {', '.join(LOW_RIDERSHIP_MEASURES)}, "
            f"not {settings.low_ridership_measure!r}."
        )
    if settings.missing_counts not in MISSING_COUNTS_CHOICES:
        raise SettingsError(
            f"MISSING_COUNTS must be one of {', '.join(MISSING_COUNTS_CHOICES)}, "
            f"not {settings.missing_counts!r}."
        )
    for name, value in (
        ("MAX_UNSCHEDULED_SHARE", settings.max_unscheduled_share),
        ("MAX_CANCELED_SHARE", settings.max_canceled_share),
        ("MAX_UNRECORDED_SHARE", settings.max_unrecorded_share),
        ("MAX_TRIP_UNRECORDED_SHARE", settings.max_trip_unrecorded_share),
    ):
        if not 0.0 <= value <= 1.0:
            raise SettingsError(f"{name} must be between 0 and 1, not {value!r}.")
    if settings.start_date and settings.end_date and settings.start_date > settings.end_date:
        raise SettingsError(
            f"START_DATE {settings.start_date} is after END_DATE {settings.end_date}."
        )
    return levels, cuts, day_types, list(settings.chart_levels)


def run(settings: RunSettings) -> RunResult:
    """Build every enabled table, write them with the charts, and write the run log.

    Args:
        settings: Resolved settings.

    Returns:
        The tables built (also written under ``settings.output_dir``).

    Raises:
        TimePeriodError: If ``settings.periods`` do not cover the day exactly once.
        SettingsError: If another setting is unusable.
        InputDataError: If the TIDES tables cannot support the exports.
        OSError: If an input cannot be read or an output cannot be written.
        RuntimeError: If the run log cannot be written and it is required.
    """
    levels, cuts, day_types, chart_levels = _resolve_run_settings(settings)
    holiday = settings.holiday_day_type.strip()
    order = day_type_order(day_types, holiday)
    periods = list(settings.periods)

    stop_visits, stop_visit_files = load_tides_table(
        settings.stop_visits_path, "stop_visits", STOP_VISITS_PATTERN, keep_text=True
    )
    trips, trip_files = load_tides_table(
        settings.trips_performed_path, "trips_performed", TRIPS_PERFORMED_PATTERN
    )
    if settings.routes_to_include or settings.routes_to_exclude:
        _require_columns(trips, ["route_id"], "trips_performed", "the route filters need")
    # Limit both tables before any date statistic, so other routes cannot flag a date.
    stop_visits, trips = scope_routes(
        stop_visits, trips, settings.routes_to_include, settings.routes_to_exclude
    )

    stop_visits, duplicate_stats = dedupe_stop_visits(stop_visits)

    # Neither step may stop the run yet: the date audit below is written first,
    # so it exists even when no stop visit survives (e.g. a range of canceled dates).
    matched = join_trips(stop_visits, trips, require_rows=False)
    joined = filter_dates(matched, settings.start_date, settings.end_date, require_rows=False)
    joined = add_trip_key(joined)
    # Counts are checked before MISSING_COUNTS drops anything, so the date table
    # reports every visit and trip with missing counts.
    counted = add_ridership(drop_skipped(joined))
    counted["_visit_id"] = np.arange(len(counted))
    visit_stats = duplicate_stats.join(missing_count_stats(counted), how="outer").fillna(0)

    # Every date with a trips_performed row in range is audited, so a date whose
    # trips were all canceled is listed (and flagged) even with no stop visits.
    trip_stats = trip_date_stats(trips)
    in_range = pd.Series(True, index=trip_stats.index)
    if settings.start_date is not None:
        in_range &= trip_stats.index >= pd.Timestamp(settings.start_date)
    if settings.end_date is not None:
        in_range &= trip_stats.index <= pd.Timestamp(settings.end_date)
    audit_dates = set(joined["service_date"].unique()) | set(trip_stats.index[in_range])
    feeds = [load_gtfs_feed(str(path)) for path in settings.gtfs_paths]
    schedule = schedule_for_run(audit_dates, feeds, trips, settings)
    coverage_stats = coverage_by_date(schedule) if feeds else None
    # Every date GTFS schedules in the range is audited, including dates with no
    # TIDES records at all (a full AVL outage).
    audit_dates |= set(schedule["service_date"].unique())
    classification = classify_service_dates(
        sorted(audit_dates),
        day_types,
        settings.holidays,
        holiday,
        feeds,
        trip_stats,
        settings.max_unscheduled_share,
        settings.max_canceled_share,
        visit_stats,
        coverage_stats,
        settings.max_unrecorded_share,
    )
    classification["excluded"] = (classification["day_type"] == "") | (
        classification["flagged"] & settings.exclude_flagged_dates
    )
    log_date_classification(classification, holiday)
    published = classification.drop(columns=["_stamp", "_day_types"])
    files: List[Path] = []
    out_dir = settings.output_dir
    _write_csv(published, out_dir / DATE_CLASSIFICATION_FILENAME, files)
    trip_coverage = pd.DataFrame()
    if feeds:
        trip_coverage = build_trip_coverage(
            schedule, classification, periods, order, settings.max_trip_unrecorded_share
        )
        _write_csv(trip_coverage, out_dir / TRIP_COVERAGE_FILENAME, files)
        flagged_trips = int(trip_coverage["flagged"].sum()) if not trip_coverage.empty else 0
        if flagged_trips:
            logging.warning(
                "%d scheduled trip(s) have no TIDES record on more than %.0f%% of their "
                "scheduled dates; see %s.",
                flagged_trips,
                settings.max_trip_unrecorded_share * 100,
                TRIP_COVERAGE_FILENAME,
            )
    elif (out_dir / TRIP_COVERAGE_FILENAME).exists():
        (out_dir / TRIP_COVERAGE_FILENAME).unlink()
        logging.info("No GTFS feed given; removed the previous %s.", TRIP_COVERAGE_FILENAME)
    written = f" {DATE_CLASSIFICATION_FILENAME} was still written."
    if matched.empty:
        raise InputDataError(NO_MATCH_MESSAGE + written)
    if joined.empty:
        raise InputDataError(out_of_range_message(settings.start_date, settings.end_date) + written)
    date_table = date_table_from_classification(classification, settings.exclude_flagged_dates)
    if date_table.empty:
        raise InputDataError(
            "No service date is left in any day type; check DAY_TYPES and "
            "EXCLUDE_FLAGGED_DATES." + written
        )

    # --- ridership -------------------------------------------------------------
    needs_time = any(set(TIME_CUTS[cut]) - {"month"} for cut in cuts)
    visits = (
        apply_missing_counts(counted, settings.missing_counts)
        .pipe(add_time_period, periods, settings.time_columns, needs_time)
        .pipe(add_service_hour, settings.cutover_hour)
        .pipe(add_month)
        .pipe(add_day_type, date_table)
    )
    if visits.empty:
        raise InputDataError(
            "No stop visits are left on a service date in any day type; check DAY_TYPES, "
            "EXCLUDE_FLAGGED_DATES and MISSING_COUNTS."
        )
    system_days = {
        False: observed_dates(visits, ["day_type"]),
        True: observed_dates(visits, ["day_type", "month"]),
    }
    day_counts = system_days[False].set_index("day_type")["days_observed"].to_dict()
    for day_type in [d for d in order if d in day_counts]:
        logging.info("%s: averaged over %d service date(s).", day_type, day_counts[day_type])
    visits = filter_routes(visits, settings.routes_to_include, settings.routes_to_exclude)
    visits = label_blank_groups(visits, GROUP_KEY_COLUMNS).pipe(add_performed_trip_key)

    ridership: Dict[Tuple[str, str], pd.DataFrame] = {}
    for level in levels:
        missing = missing_level_columns(level, visits.columns)
        if missing:
            logging.warning(
                "Skipping the %s level: the data has no %s column.", level, ", ".join(missing)
            )
            continue
        for cut in cuts:
            month_days = system_days["month" in TIME_CUTS[cut]]
            table = summarize_ridership(visits, level, cut, periods, month_days, order)
            ridership[(level, cut)] = table
            _write_csv(
                table, out_dir / RIDERSHIP_SUBDIR / grain_filename("ridership", level, cut), files
            )
    logging.info("Wrote %d ridership table(s) to %s.", len(ridership), out_dir / RIDERSHIP_SUBDIR)

    service_cut_tables: Dict[str, pd.DataFrame] = {}
    if settings.export_service_cut_tables:
        service_cut_tables = build_service_cut_tables(visits)
        for day_type, table in service_cut_tables.items():
            name = f"ridership_by_trip_{_sanitize_token(day_type).lower()}.csv"
            _write_csv(table, out_dir / SERVICE_CUT_SUBDIR / name, files)

    trip_rows = build_trip_rows(visits, settings.cutover_hour)
    low_count = flag_low_ridership(
        trip_rows,
        settings.low_ridership_measure,
        settings.low_ridership_threshold,
        out_dir / LOW_RIDERSHIP_FILENAME,
        order,
    )
    if (out_dir / LOW_RIDERSHIP_FILENAME).exists():
        files.append(out_dir / LOW_RIDERSHIP_FILENAME)

    # --- maximum load ----------------------------------------------------------
    max_load: Dict[Tuple[str, str], pd.DataFrame] = {}
    by_trip = pd.DataFrame()
    if settings.export_max_load:
        per_trip = build_trip_max_load(
            joined, periods, settings.vehicle_capacity, settings.cutover_hour
        )
        if per_trip.empty:
            logging.warning("stop_visits has no departure_load values; maximum load is skipped.")
        else:
            per_trip = add_day_type(per_trip, date_table)
            try:
                per_trip = filter_routes(
                    per_trip, settings.routes_to_include, settings.routes_to_exclude, warn=False
                )
            except InputDataError:
                per_trip = per_trip.iloc[0:0]
            per_trip = label_blank_groups(per_trip, GROUP_KEY_COLUMNS, warn=False)
        if not per_trip.empty:
            by_trip = build_max_load_by_trip_export(per_trip, order, periods)
            _write_csv(by_trip, out_dir / MAX_LOAD_SUBDIR / MAX_LOAD_BY_TRIP_FILENAME, files)
            for level in [lv for lv in levels if lv in MAX_LOAD_LEVELS]:
                if missing_level_columns(level, per_trip.columns):
                    continue
                for cut in cuts:
                    table = summarize_max_load(
                        per_trip, level, cut, settings.vehicle_capacity, order, periods
                    )
                    max_load[(level, cut)] = table
                    path = out_dir / MAX_LOAD_SUBDIR / grain_filename("max_load", level, cut)
                    _write_csv(table, path, files)
            logging.info(
                "Wrote %d maximum-load table(s) to %s.",
                len(max_load) + 1,
                out_dir / MAX_LOAD_SUBDIR,
            )

    # --- charts ----------------------------------------------------------------
    charts = 0
    if settings.export_charts:
        charts_dir = out_dir / CHARTS_SUBDIR
        charts += export_summary_charts(
            ridership,
            chart_levels,
            [("Avg daily boardings", "avg_daily_boardings")],
            "Avg daily boardings",
            charts_dir / "ridership",
            periods,
        )
        charts += export_summary_charts(
            max_load,
            chart_levels,
            [("Mean max load", "mean_max_load"), ("Peak max load", "peak_max_load")],
            "Passengers",
            charts_dir / "max_load",
            periods,
        )
        charts += export_trip_charts(
            trip_rows,
            settings.low_ridership_measure,
            settings.low_ridership_threshold,
            charts_dir / "trips",
        )
        logging.info("Wrote %d chart PNG(s) to %s.", charts, charts_dir)

    # --- run log ---------------------------------------------------------------
    holidays_text = ", ".join(d.isoformat() for d in settings.holidays) or "(none)"
    settings_lines = [
        f"stop_visits:        {_input_text(settings.stop_visits_path, stop_visit_files)}",
        f"trips_performed:    {_input_text(settings.trips_performed_path, trip_files)}",
        f"Levels:             {', '.join(levels)}",
        f"Time cuts:          {', '.join(cuts)}",
        f"Maximum load:       {settings.export_max_load} "
        f"(vehicle capacity {settings.vehicle_capacity})",
        "Day types:          "
        + "; ".join(
            f"{name} = {', '.join(WEEKDAY_NAMES[n][:3] for n in nums)}"
            for name, nums in day_types.items()
        ),
        f"HOLIDAYS list:      {holidays_text} (day type {holiday})",
        f"GTFS feeds:         {', '.join(str(p) for p in settings.gtfs_paths) or '(none)'}",
        f"Date checks:        flag above {settings.max_unscheduled_share:.0%} of trips "
        f"unscheduled, {settings.max_canceled_share:.0%} canceled or "
        f"{settings.max_unrecorded_share:.0%} of scheduled trips without a record; "
        f"exclude flagged dates: {settings.exclude_flagged_dates}",
        f"Date range:         {settings.start_date or '(start)'} to {settings.end_date or '(end)'}",
        f"Time columns:       {', '.join(settings.time_columns)}",
        f"Service day starts: {settings.cutover_hour:02d}:00",
        f"Routes included:    {', '.join(settings.routes_to_include) or '(all)'}",
        f"Routes excluded:    {', '.join(settings.routes_to_exclude) or '(none)'}",
        f"Missing counts:     {settings.missing_counts}",
        f"Low ridership:      below {settings.low_ridership_threshold:g} "
        f"{settings.low_ridership_measure}",
    ]
    n_trips = len(visits[["service_date", "trip_id_performed"]].drop_duplicates())
    # One row per visit used (a visit repeats once per day type when day types overlap).
    pooled = visits.drop_duplicates("_visit_id")
    summary_lines = [
        f"Ridership tables:   {len(ridership)}",
        f"Max-load tables:    {len(max_load) + (0 if by_trip.empty else 1)}",
        f"Total boardings:    {pooled['boardings'].sum():.0f}",
        f"Total alightings:   {pooled['alightings'].sum():.0f}",
        f"Stop visits used:   {len(pooled)}",
        f"Trips observed:     {n_trips}",
        "Service dates:      "
        + ", ".join(f"{d} {day_counts[d]}" for d in order if d in day_counts),
        "Holiday dates:      "
        + (
            ", ".join(
                f"{d} ({src})"
                for d, src, types in zip(
                    published["service_date"],
                    published["day_type_source"],
                    classification["_day_types"],
                )
                if holiday in types
            )
            or "(none)"
        ),
        "Flagged dates:      "
        + (
            "; ".join(
                f"{d}: {why}"
                for d, why in zip(published["service_date"], published["flag_reason"])
                if why
            )
            or "(none)"
        ),
        "Schedule coverage:  "
        + (
            f"{int(trip_coverage['flagged'].sum()) if not trip_coverage.empty else 0} trip(s) "
            f"without a record on more than {settings.max_trip_unrecorded_share:.0%} of "
            "their scheduled dates"
            if feeds
            else "(no GTFS)"
        ),
        f"Low-ridership trips: {low_count}",
        f"Charts written:     {charts}",
    ]
    logged = write_run_log(
        out_dir / RUN_LOG_FILENAME,
        settings_lines,
        periods,
        settings.periods_source,
        summary_lines,
    )
    if not logged and settings.require_run_log:
        raise RuntimeError(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to suppress this "
            "error when a sidecar file is genuinely impossible."
        )
    return RunResult(
        ridership, max_load, by_trip, trip_rows, service_cut_tables, published, trip_coverage, files
    )


# =============================================================================
# CLI / MAIN
# =============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the command-line argument parser (defaults are the CONFIGURATION values)."""
    p = argparse.ArgumentParser(
        description="Export TIDES ridership and maximum load at every grain.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--stop-visits",
        default=STOP_VISITS_PATH,
        help="TIDES stop_visits CSV or Parquet, or a folder.",
    )
    p.add_argument(
        "--trips-performed",
        default=TRIPS_PERFORMED_PATH,
        help="TIDES trips_performed CSV or Parquet, or a folder.",
    )
    p.add_argument("--output-dir", default=OUTPUT_DIR, help="Folder for the tables and run log.")
    p.add_argument(
        "--levels",
        nargs="+",
        choices=list(LEVELS),
        default=None,
        help="Levels to export; replaces EXPORT_LEVELS.",
    )
    p.add_argument(
        "--time-cuts",
        nargs="+",
        choices=list(TIME_CUTS),
        default=None,
        help="Time cuts to export; replaces EXPORT_TIME_CUTS.",
    )
    p.add_argument(
        "--max-load",
        action=argparse.BooleanOptionalAction,
        default=EXPORT_MAX_LOAD,
        help="Export maximum-load tables.",
    )
    p.add_argument(
        "--vehicle-capacity",
        type=int,
        default=VEHICLE_CAPACITY,
        help="Capacity used for the load factor.",
    )
    periods = p.add_mutually_exclusive_group()
    periods.add_argument(
        "--time-periods-file",
        default=TIME_PERIODS_FILE,
        help="Text file of time periods, one 'NAME = HH:MM - HH:MM' per line; replaces "
        "TIME_PERIODS.",
    )
    periods.add_argument(
        "--time-period",
        action="append",
        metavar="NAME=HH:MM-HH:MM",
        help="One time period; repeat the flag for each. Replaces TIME_PERIODS and any "
        "time-periods file. Leave unset to use those.",
    )
    p.add_argument("--start-date", default=START_DATE, help="First service date (YYYY-MM-DD).")
    p.add_argument("--end-date", default=END_DATE, help="Last service date (YYYY-MM-DD).")
    p.add_argument(
        "--gtfs",
        nargs="+",
        default=None,
        metavar="FEED",
        help="GTFS feeds (folders or .zip), oldest first; replaces GTFS_PATHS.",
    )
    p.add_argument(
        "--holiday",
        action="append",
        metavar="YYYY-MM-DD",
        help="One holiday date; repeat the flag for each. Replaces HOLIDAYS.",
    )
    p.add_argument(
        "--missing-counts",
        choices=list(MISSING_COUNTS_CHOICES),
        default=MISSING_COUNTS,
        help="How visits without usable APC counts are treated.",
    )
    p.add_argument(
        "--exclude-flagged-dates",
        action=argparse.BooleanOptionalAction,
        default=EXCLUDE_FLAGGED_DATES,
        help="Leave flagged dates out of every table.",
    )
    p.add_argument(
        "--routes-include",
        nargs="*",
        default=list(ROUTES_TO_INCLUDE),
        metavar="ROUTE_ID",
        help="Keep only these route_ids.",
    )
    p.add_argument(
        "--routes-exclude",
        nargs="*",
        default=list(ROUTES_TO_EXCLUDE),
        metavar="ROUTE_ID",
        help="Drop these route_ids.",
    )
    p.add_argument(
        "--charts",
        action=argparse.BooleanOptionalAction,
        default=EXPORT_CHARTS,
        help="Write chart PNGs (--charts) or skip them (--no-charts).",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Check the settings, then build and write every enabled table.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv`` (or nothing in
            a notebook).

    Returns:
        Process exit code: 0 on success, 1 on a runtime failure, 2 if a setting
        fails its checks or the input paths are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))

    try:
        periods, source = resolve_time_periods(
            args.time_period, args.time_periods_file, TIME_PERIODS
        )
    except TimePeriodError as exc:
        logging.error("%s", exc)
        return 2
    logging.info("Time periods from %s:", source)
    for period in periods:
        logging.info("  %s", format_period(period))

    try:
        holiday_setting = "--holiday" if args.holiday else "HOLIDAYS"
        holidays = parse_iso_dates(args.holiday or HOLIDAYS, holiday_setting)
        start = parse_optional_date(args.start_date, "START_DATE")
        end = parse_optional_date(args.end_date, "END_DATE")
        settings = RunSettings(
            stop_visits_path=Path(args.stop_visits).expanduser(),
            trips_performed_path=Path(args.trips_performed).expanduser(),
            output_dir=Path(args.output_dir).expanduser(),
            periods=periods,
            periods_source=source,
            levels=args.levels,
            time_cuts=args.time_cuts,
            export_max_load=args.max_load,
            vehicle_capacity=args.vehicle_capacity,
            gtfs_paths=tuple(args.gtfs) if args.gtfs else tuple(GTFS_PATHS),
            holidays=holidays,
            start_date=start,
            end_date=end,
            exclude_flagged_dates=args.exclude_flagged_dates,
            missing_counts=args.missing_counts,
            routes_to_include=tuple(args.routes_include),
            routes_to_exclude=tuple(args.routes_exclude),
            export_charts=args.charts,
        )
        _resolve_run_settings(settings)
    except SettingsError as exc:
        logging.error("%s", exc)
        return 2

    placeholders = [
        name
        for name, value in (
            ("STOP_VISITS_PATH", args.stop_visits),
            ("TRIPS_PERFORMED_PATH", args.trips_performed),
            ("OUTPUT_DIR", args.output_dir),
        )
        if str(value).strip() in PLACEHOLDER_PATHS
    ]
    if placeholders:
        logging.warning(
            "%s still hold the placeholder path. Update the CONFIGURATION section or pass "
            "--stop-visits / --trips-performed / --output-dir before running.",
            ", ".join(placeholders),
        )
        return 2
    for path in (settings.stop_visits_path, settings.trips_performed_path):
        if not path.exists():
            logging.error("Input file not found: %s", path)
            return 1
    for feed in settings.gtfs_paths:
        if not Path(feed).expanduser().exists():
            logging.error("GTFS feed not found: %s", feed)
            return 1

    try:
        run(settings)
    except (InputDataError, SettingsError, OSError, RuntimeError) as exc:
        logging.error("%s", exc)
        return 1
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
