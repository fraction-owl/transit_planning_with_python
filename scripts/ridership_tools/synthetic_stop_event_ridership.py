"""Model passenger activity at observed stop events from signup and NTD ridership.

MODELED, NOT OBSERVED. ``modeled_boardings`` and ``modeled_alightings`` are not APC
counts. They show how each route's actual monthly NTD boardings would be spread over
the stop events AVL recorded IF the signup's pattern by stop, direction and time of
day still held. They do not estimate what any particular trip carried. Use them for
stop prioritization, route and segment demand profiles, passenger exposure to service
problems, approximate time-of-day demand and monthly dashboards; not for per-trip
counts or crowding, trip-level APC anomaly checks, or checking an operator's count.

Method: each signup stratum (route x direction x stop x time period x service period)
gives a rate per stop event, BOARD_ALL / AVG_SERVICED (fields configurable; see SIGNUP
FIELDS). Each observed event takes its stratum's rate, placed in a time period by its
scheduled time. Per route x month x service period, calibration_factor = NTD mth_board
/ the sum of those rates over the events that occurred, and modeled_boardings = rate x
calibration_factor, so the events sum to the NTD total. A missed trip has no events
and gets nothing. Alightings follow ALIGHTING_CALIBRATION. A group with a missing or
unusable NTD total, or with poor event coverage, is not calibrated and stays blank.

Inputs
------
- TIDES ``stop_visits`` and ``trips_performed`` (CSV or Parquet), e.g. from
  ``clever_to_tides.py``.
- Signup ridership by route, direction, stop and time period (CSV or Excel).
- ``_combined/all_routes_monthly_long.csv`` from ``ntd_monthly_trends_export.py``.
- Optional GTFS feed, to translate stop_id and stop_code or read route_short_name.

Outputs
-------
- ``modeled_stop_events.csv``: every observed stop event with its rates, factors,
  modeled values, ``model_match_level`` and ``ridership_is_observed = False``.
- ``modeled_ridership_qa.csv``: one row per route x month x service period with
  coverage, calibration and reconciliation figures.
- ``unmatched_stop_events.csv``: events with no usable signup stratum, and why.
- ``stop_ridership_for_facilities.csv``: signup average-day boardings by stop and
  service period (signup averages, not modeled), for ``stop_upgrades_flagger.py``.
- A run log with the interpretation caveat, settings and the CONFIGURATION block.

Typical usage
-------------
Update the paths in CONFIGURATION (or pass ``--stop-visits`` and the other flags) and
run from a shell, ArcGIS Pro's Python window, or a Jupyter notebook.

See Also:
    - ``ntd_monthly_trends_export.py``
    - ``clever_to_tides.py``
    - ``ridership_from_tides.py``
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import logging
import os
import re
import sys
import warnings
import zipfile
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from typing import (
    IO,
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

import numpy as np
import pandas as pd

# Sentinel markers used by extract_config_block / write_run_log to identify the
# configuration block within this file's source. Each string must appear exactly
# once in this file as a stand-alone comment line. Edit with care.
CONFIG_BEGIN_MARKER: str = "# === BEGIN CONFIG ==="
CONFIG_END_MARKER: str = "# === END CONFIG ==="

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# INPUTS ----------------------------------------------------------------------
# TIDES stop_visits and trips_performed (CSV or Parquet), for example from
# clever_to_tides.py. Every in-service stop visit is an observed stop event; its
# route_id and direction come from trips_performed.
STOP_VISITS_PATH: str = r"Path\To\Your\stop_visits.csv"
TRIPS_PERFORMED_PATH: str = r"Path\To\Your\trips_performed.csv"

# Signup ridership (CSV or Excel): one row per route x direction x stop x time
# period. Either one file holding every service period, with a
# SIGNUP_SERVICE_PERIOD_FIELD column ...
SIGNUP_PATH: str = r"Path\To\Your\signup_ridership_by_route_and_stop.csv"
# ... or one file per service period as {service period: path}. Ridecheck exports
# one workbook per day type. When this is set, SIGNUP_PATH is not read.
SIGNUP_PATHS_BY_SERVICE_PERIOD: Mapping[str, str] = {}
# Excel sheet to read; None reads the first sheet.
SIGNUP_SHEET: Optional[str] = None

# NTD control totals: _combined/all_routes_monthly_long.csv written by
# ntd_monthly_trends_export.py. Run it for the months and routes you model.
NTD_MONTHLY_LONG_PATH: str = r"Path\To\Your\_combined\all_routes_monthly_long.csv"

# GTFS feed, a folder or .zip. Needed only to translate between stop_id and
# stop_code (STOPS below) or to read route_short_name (ROUTE_KEY). "" = no feed.
GTFS_PATH: str = ""

OUTPUT_DIR: str = r"Path\To\Your\Output_Folder"
EVENTS_FILENAME: str = "modeled_stop_events.csv"
QA_FILENAME: str = "modeled_ridership_qa.csv"
UNMATCHED_FILENAME: str = "unmatched_stop_events.csv"
FACILITIES_FILENAME: str = "stop_ridership_for_facilities.csv"
RUN_LOG_FILENAME: str = "synthetic_stop_event_ridership_runlog.txt"

# SIGNUP FIELDS ---------------------------------------------------------------
# Column names, matched without regard to case or surrounding spaces.
SIGNUP_ROUTE_FIELD: str = "ROUTE_NAME"
# "" when the signup has no direction column. Its strata then pool both
# directions, and no event can match at the "exact" level.
SIGNUP_DIRECTION_FIELD: str = "DIRECTION_NAME"
SIGNUP_STOP_FIELD: str = "STOP_ID"
SIGNUP_TIME_PERIOD_FIELD: str = "TIME_PERIOD"
# Ignored when SIGNUP_PATHS_BY_SERVICE_PERIOD is set.
SIGNUP_SERVICE_PERIOD_FIELD: str = "SERVICE_PERIOD"

# The method needs boardings per served stop event:
#     base_boardings_per_event  = SIGNUP_BOARDINGS_FIELD  / SIGNUP_EVENT_DENOMINATOR_FIELD
#     base_alightings_per_event = SIGNUP_ALIGHTINGS_FIELD / SIGNUP_EVENT_DENOMINATOR_FIELD
# That is right only when the boardings and alightings are AVERAGE-DAY TOTALS for
# the stratum (every trip in the time period summed, as the Ridecheck
# ALL_TIME_PERIODS export's BOARD_ALL and ALIGHT_ALL are: its time periods sum to
# the daily total) and the denominator is the AVERAGE NUMBER OF STOP EVENTS PER DAY
# behind them (trips that served that stop in that period on an average day).
# Confirm what your export's fields mean. The wrong denominator includes a trip
# count summed over every signup day instead of per day; one that counts trips
# that never served the stop; and one that counts only visits where the doors
# opened while the TIDES events include every visit (that overstates lightly used
# stops). The script never chooses between AVG_SERVICED, TRIPS_ALL and
# TRIPS_GROSS: it uses the field named here and checks it (DENOMINATOR CHECK).
SIGNUP_BOARDINGS_FIELD: str = "BOARD_ALL"
SIGNUP_ALIGHTINGS_FIELD: str = "ALIGHT_ALL"
SIGNUP_EVENT_DENOMINATOR_FIELD: str = "AVG_SERVICED"

# Signup rows repeating a route x direction x stop x time period x service
# period: "error" stops and lists them; "sum" adds their boardings, alightings
# and denominators together (for a stop that a loop serves twice per trip).
DUPLICATE_SIGNUP_STRATA: str = "error"
# Signup rows with boardings or alightings but a zero or blank denominator:
# "error" stops and lists them; "exclude" leaves those strata out, so events
# there stay unmatched. Rows with no riders and no denominator (no service in
# the signup) are always left out, and their events stay unmatched.
INVALID_DENOMINATOR_ROWS: str = "error"

# DENOMINATOR CHECK -----------------------------------------------------------
# With the meaning above, a stratum should show about as many observed stop
# events per service date as its denominator. The QA file reports that ratio per
# calibration group (events_per_signup_stop_event); AVL gaps pull it below 1 and
# added service pushes it above. When its median over all groups falls outside
# this band, the denominator almost certainly counts something else (trips summed
# over a 20-day signup give about 0.05). "error" then stops before writing any
# output; "warn" logs and continues.
DENOMINATOR_RATIO_MIN: float = 0.33
DENOMINATOR_RATIO_MAX: float = 3.0
DENOMINATOR_CHECK: str = "error"

# ROUTES ----------------------------------------------------------------------
# Which GTFS field the signup and NTD route values hold: "route_id",
# "route_short_name" or "auto" (either), as route_key in the planning runner's
# agency_settings.txt. Event routes are always trips_performed.route_id. "auto"
# without GTFS_PATH reads them as route_id; with it, a value that is one route's
# route_id and another route's short name is ambiguous, and its events are not
# modeled. Route values are compared the way ntd_monthly_trends_export.py folds
# them: upper case, no spaces, no trailing ".0". Leading zeros are kept.
ROUTE_KEY: str = "auto"

# STOPS -----------------------------------------------------------------------
# The stop key used to match and in the outputs: "stop_code" (the planning
# runner's default) or "stop_id". Stop names are never used to match.
STOP_KEY: str = "stop_code"
# stop_visits column holding the stop, and which GTFS field its values are.
# clever_to_tides.py writes the CLEVER Timepoint ID there; check which it is.
EVENT_STOP_FIELD: str = "stop_id"
EVENT_STOP_FIELD_HOLDS: str = "stop_id"
# Which GTFS field the signup stop values are. Ridecheck's STOP_ID is usually
# the public stop code. A side that differs from STOP_KEY is translated through
# GTFS stops.txt (boarding locations only); a stop_code shared by several
# stop_ids cannot be translated to stop_id and is reported.
SIGNUP_STOP_FIELD_HOLDS: str = "stop_code"

# DIRECTIONS ------------------------------------------------------------------
# Column (trips_performed, else stop_visits) holding each event's direction.
EVENT_DIRECTION_FIELD: str = "direction_id"
# Signup direction label -> event direction value for every route, e.g.
# {"NORTHBOUND": "0", "SOUTHBOUND": "1"}. Labels compare without regard to case.
# Empty compares the two as they are. No fuzzy matching is done.
DIRECTION_CROSSWALK: Mapping[str, str] = {}
# Optional CSV of route-specific pairs with columns route, signup_direction and
# event_direction. Its routes ignore DIRECTION_CROSSWALK. Two signup labels that
# land on the same direction of one route stop the run as ambiguous.
DIRECTION_CROSSWALK_PATH: str = ""

# TIME PERIODS ----------------------------------------------------------------
# Time periods as {name: ("HH:MM", "HH:MM")}, start inclusive, end exclusive,
# covering the day exactly once (the planning runner's time_periods.txt rules).
# They must be the SIGNUP'S OWN period boundaries: the signup's rates apply to
# exactly these windows.
TIME_PERIODS: Mapping[str, Tuple[str, str]] = {
    "Early AM": ("04:00", "06:00"),
    "AM Peak": ("06:00", "09:00"),
    "Midday": ("09:00", "15:00"),
    "PM Peak": ("15:00", "18:00"),
    "Late PM": ("18:00", "22:00"),
    "Night": ("22:00", "04:00"),
}
# Optional time-periods file ("NAME = HH:MM - HH:MM" per line); replaces
# TIME_PERIODS. See planning_settings_example/time_periods.txt.
TIME_PERIODS_FILE: Optional[str] = None
# Signup TIME_PERIOD label -> TIME_PERIODS name. A label not listed is compared
# with the names ignoring case, spaces, hyphens and underscores; a label that
# still matches no name stops the run. The defaults are the Ridecheck labels
# used by data_request_by_stop_processor.py; check that their windows match.
SIGNUP_TIME_PERIOD_MAP: Mapping[str, str] = {
    "AM EARLY": "Early AM",
    "AM PEAK": "AM Peak",
    "MIDDAY": "Midday",
    "PM PEAK": "PM Peak",
    "PM LATE": "Late PM",
    "PM NITE": "Night",
}
# stop_visits columns tried in order for an event's time period. Signup periods
# describe scheduled service, so a late bus stays in its scheduled period.
# Observed times are used only when no scheduled time is readable; the event's
# time_period_basis then says "observed".
SCHEDULED_TIME_FIELDS: Sequence[str] = ("schedule_departure_time", "schedule_arrival_time")
OBSERVED_TIME_FIELDS: Sequence[str] = ("actual_departure_time", "actual_arrival_time")

# SERVICE PERIODS -------------------------------------------------------------
# Service periods as {name: weekdays}. The names must be the NTD and signup
# service period values (compared without regard to case; Wkday, Sat and Sun
# are read as Weekday, Saturday and Sunday). A weekday may be in one entry only.
SERVICE_PERIOD_DAYS: Mapping[str, Sequence[str]] = {
    "Weekday": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"),
    "Saturday": ("Saturday",),
    "Sunday": ("Sunday",),
}
# Optional TIDES column (trips_performed, else stop_visits) that already names
# each event's service period. When set it replaces the weekday rule and the
# holiday settings. "" = derive the service period from service_date.
EVENT_SERVICE_PERIOD_FIELD: str = ""
# Holiday dates as "YYYY-MM-DD", plus an optional file in the planning runner's
# holidays.txt format (one date per line, "#" comments). Holidays are not
# treated as ordinary weekdays: their events go to HOLIDAY_SERVICE_PERIOD.
HOLIDAYS: Sequence[str] = ()
HOLIDAYS_FILE: Optional[str] = None
# "Holiday" matches no NTD or signup service period, so holiday events stay
# unmatched and out of every calibration group. Set it to "Sunday" (say) only
# if your NTD totals count holiday service under that service period.
HOLIDAY_SERVICE_PERIOD: str = "Holiday"

# EVENTS ----------------------------------------------------------------------
# stop_visits schedule_relationship values that are not stop events. Canceled
# and non-revenue trips (trips_performed trip_type other than In service) are
# always left out.
EXCLUDED_VISIT_STATUSES: Sequence[str] = ("Skipped",)
# Optional service-date range as "YYYY-MM-DD", both ends inclusive.
START_DATE: Optional[str] = None
END_DATE: Optional[str] = None

# NTD FIELDS ------------------------------------------------------------------
# Columns of all_routes_monthly_long.csv. NTD_MONTH_FIELD may hold dates
# (period_dt) or "Mon-YYYY" (period). NTD_INCOMPLETE_FIELD counts NTD rows that
# lacked MTH_BOARD or DAYS; "" if the file has no such column.
NTD_ROUTE_FIELD: str = "route"
NTD_MONTH_FIELD: str = "period_dt"
NTD_SERVICE_PERIOD_FIELD: str = "service_period"
NTD_BOARDINGS_FIELD: str = "mth_board"
NTD_DAYS_FIELD: str = "days"
NTD_INCOMPLETE_FIELD: str = "missing_value_rows"

# MATCHING --------------------------------------------------------------------
# Fallbacks tried in order when an event has no exact signup stratum (route +
# direction + stop + time period + service period). Empty, the default, means
# exact matches only. Each fallback pools signup strata that may differ:
#   "drop_direction"                 - route + stop + time period + service period
#   "drop_time_period"               - route + direction + stop + service period
#   "drop_direction_and_time_period" - route + stop + service period
# Every event records the level it matched at in model_match_level.
MATCH_FALLBACKS: Sequence[str] = ()

# CALIBRATION -----------------------------------------------------------------
# NTD gives boardings only. "reconcile_to_boardings" scales the signup's
# alighting pattern separately so each group's modeled alightings also sum to
# the NTD total (every boarding alights somewhere on the route). "same_factor"
# applies the boarding factor to the alighting pattern, keeping the signup's
# boarding/alighting imbalance, so alightings do not sum to the NTD total.
ALIGHTING_CALIBRATION: str = "reconcile_to_boardings"
# Calibration factors outside this range are flagged in the QA file; they are
# warnings, never a reason to leave a group out.
CALIBRATION_FACTOR_WARN_LOW: float = 0.5
CALIBRATION_FACTOR_WARN_HIGH: float = 2.0
# A group is not calibrated when its event coverage falls below any of these
# percentages (judgment calls; set one to 0 to switch it off):
#   service dates with events / NTD service days
MIN_SERVICE_DAY_COVERAGE_PCT: float = 75.0
#   signup average-day boardings at strata with matched events / route total
#   (low when AVL records only timepoints or misses part of the route)
MIN_SIGNUP_BOARDINGS_COVERAGE_PCT: float = 90.0
#   matched events / observed events
MIN_MATCHED_EVENT_PCT: float = 90.0
# What a group that is not calibrated gets: "blank" leaves modeled values empty;
# "signup_rates" writes the uncalibrated signup rates instead, with
# ridership_source "signup_profile_uncalibrated" (not reconciled to NTD).
NOT_CALIBRATED_GROUPS: str = "blank"

LOG_LEVEL: int = logging.INFO

# When True, a failed run-log write aborts the script so an output is never left
# without a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

# =============================================================================
# CONSTANTS
# =============================================================================

RIDERSHIP_SOURCE: str = "signup_profile_calibrated_to_ntd"
UNCALIBRATED_SOURCE: str = "signup_profile_uncalibrated"
FACILITY_SOURCE: str = "signup_average_day"
RUN_LOG_TITLE: str = "SYNTHETIC STOP-EVENT RIDERSHIP RUN LOG (MODELED, NOT OBSERVED)"

PLACEHOLDER_PATHS: frozenset[str] = frozenset(
    {
        r"Path\To\Your\stop_visits.csv",
        r"Path\To\Your\trips_performed.csv",
        r"Path\To\Your\signup_ridership_by_route_and_stop.csv",
        r"Path\To\Your\_combined\all_routes_monthly_long.csv",
        r"Path\To\Your\Output_Folder",
    }
)

INTERPRETATION: Tuple[str, ...] = (
    "MODELED, NOT OBSERVED: modeled_boardings and modeled_alightings are not APC counts.",
    "They spread each route's actual monthly NTD boardings (route x month x service",
    "period) over the stop events AVL recorded, in proportion to the signup's average",
    "boardings per stop event for the same route, direction, stop, time period and",
    "service period. They show how the month's riders would be distributed IF the",
    "signup's pattern by stop, direction and time of day still held. They do not say",
    "how many people any particular trip carried.",
    "Suitable for: stop prioritization, route and segment demand profiles, passenger",
    "exposure to service problems, approximate time-of-day demand, monthly dashboards.",
    "Not suitable for: 'trip 123 carried 47 passengers', per-trip crowding, trip-level",
    "APC anomaly detection, or checking an operator's passenger count.",
)

ROUTE_KEYS: Tuple[str, ...] = ("auto", "route_id", "route_short_name")
STOP_KEYS: Tuple[str, ...] = ("stop_code", "stop_id")
ALIGHTING_MODES: Tuple[str, ...] = ("reconcile_to_boardings", "same_factor")
FALLBACK_CHOICES: Tuple[str, ...] = (
    "drop_direction",
    "drop_time_period",
    "drop_direction_and_time_period",
)
DUPLICATE_MODES: Tuple[str, ...] = ("error", "sum")
INVALID_DENOMINATOR_MODES: Tuple[str, ...] = ("error", "exclude")
NOT_CALIBRATED_MODES: Tuple[str, ...] = ("blank", "signup_rates")
DENOMINATOR_CHECK_MODES: Tuple[str, ...] = ("error", "warn")

# Internal key columns: the route label, the direction compared as a label
# key, the stop key, and the two period columns.
STRATUM_KEYS: List[str] = ["route", "_dir", "_stop", "time_period", "service_period"]
GROUP_KEYS: List[str] = ["route", "month", "service_period"]

MATCH_UNMATCHED: str = "unmatched"
# Match level names by the signup keys a level uses.
LEVEL_NAMES: Dict[frozenset[str], str] = {
    frozenset(STRATUM_KEYS): "exact",
    frozenset({"route", "_stop", "time_period", "service_period"}): "route_stop_period_service",
    frozenset({"route", "_dir", "_stop", "service_period"}): "route_direction_stop_service",
    frozenset({"route", "_stop", "service_period"}): "route_stop_service",
}
FALLBACK_DROPS: Dict[str, Tuple[str, ...]] = {
    "drop_direction": ("_dir",),
    "drop_time_period": ("time_period",),
    "drop_direction_and_time_period": ("_dir", "time_period"),
}

STATUS_CALIBRATED: str = "calibrated"
STATUS_NOT_CALIBRATED: str = "not_calibrated"
STATUS_NO_EVENTS: str = "no_observed_events"

# Service period spellings read as the standard names (as the NTD exporter does).
SERVICE_PERIOD_SYNONYMS: Dict[str, str] = {
    "week day": "weekday",
    "wkday": "weekday",
    "wkdy": "weekday",
    "sat": "saturday",
    "sun": "sunday",
}

# Source identifiers carried from stop_visits / trips_performed when present.
EVENT_ID_COLUMNS: Tuple[str, ...] = (
    "trip_id_performed",
    "trip_id_scheduled",
    "trip_stop_sequence",
    "pattern_id",
    "vehicle_id",
)

# APC count columns in TIDES stop_visits; only used to warn that they exist.
APC_COUNT_COLUMNS: Tuple[str, ...] = ("boarding_1", "alighting_1", "boarding_2", "alighting_2")

# =============================================================================
# COPIED HELPERS (canonical versions in utils/; keep these copies identical)
# =============================================================================

MINUTES_PER_DAY: int = 24 * 60

WEEKDAY_NAMES: Tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)

HOLIDAY_DAY_TYPE: str = "Holiday"


class TimePeriodError(ValueError):
    """Raised when the time periods are malformed or do not cover the day exactly once."""


class SettingsError(ValueError):
    """Raised when a setting (day types, dates, grain flags, measure) is unusable."""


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


_ISO_CLOCK_RE = r"^\d{4}-\d{2}-\d{2}[T ](\d{2}):(\d{2})"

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


# =============================================================================
# SETTINGS
# =============================================================================


class InputDataError(ValueError):
    """An input file is missing, unreadable or fails a check; main() returns 1."""


class ModelSettings(NamedTuple):
    """Resolved settings for one run (CONFIGURATION values after CLI overrides)."""

    stop_visits_path: Path
    trips_performed_path: Path
    signup_path: Path
    ntd_monthly_long_path: Path
    output_dir: Path
    periods: Sequence[TimePeriod]
    periods_source: str = "TIME_PERIODS in the CONFIGURATION block"
    signup_paths_by_service_period: Mapping[str, str] = SIGNUP_PATHS_BY_SERVICE_PERIOD
    signup_sheet: Optional[str] = SIGNUP_SHEET
    gtfs_path: Optional[Path] = None
    signup_route_field: str = SIGNUP_ROUTE_FIELD
    signup_direction_field: str = SIGNUP_DIRECTION_FIELD
    signup_stop_field: str = SIGNUP_STOP_FIELD
    signup_time_period_field: str = SIGNUP_TIME_PERIOD_FIELD
    signup_service_period_field: str = SIGNUP_SERVICE_PERIOD_FIELD
    signup_boardings_field: str = SIGNUP_BOARDINGS_FIELD
    signup_alightings_field: str = SIGNUP_ALIGHTINGS_FIELD
    signup_event_denominator_field: str = SIGNUP_EVENT_DENOMINATOR_FIELD
    duplicate_signup_strata: str = DUPLICATE_SIGNUP_STRATA
    invalid_denominator_rows: str = INVALID_DENOMINATOR_ROWS
    denominator_ratio_min: float = DENOMINATOR_RATIO_MIN
    denominator_ratio_max: float = DENOMINATOR_RATIO_MAX
    denominator_check: str = DENOMINATOR_CHECK
    route_key: str = ROUTE_KEY
    stop_key: str = STOP_KEY
    event_stop_field: str = EVENT_STOP_FIELD
    event_stop_field_holds: str = EVENT_STOP_FIELD_HOLDS
    signup_stop_field_holds: str = SIGNUP_STOP_FIELD_HOLDS
    event_direction_field: str = EVENT_DIRECTION_FIELD
    direction_crosswalk: Mapping[str, str] = DIRECTION_CROSSWALK
    direction_crosswalk_path: Optional[Path] = None
    signup_time_period_map: Mapping[str, str] = SIGNUP_TIME_PERIOD_MAP
    scheduled_time_fields: Sequence[str] = SCHEDULED_TIME_FIELDS
    observed_time_fields: Sequence[str] = OBSERVED_TIME_FIELDS
    service_period_days: Mapping[str, Sequence[str]] = SERVICE_PERIOD_DAYS
    event_service_period_field: str = EVENT_SERVICE_PERIOD_FIELD
    holidays: Sequence[dt.date] = ()
    holiday_service_period: str = HOLIDAY_SERVICE_PERIOD
    excluded_visit_statuses: Sequence[str] = EXCLUDED_VISIT_STATUSES
    start_date: Optional[dt.date] = None
    end_date: Optional[dt.date] = None
    ntd_route_field: str = NTD_ROUTE_FIELD
    ntd_month_field: str = NTD_MONTH_FIELD
    ntd_service_period_field: str = NTD_SERVICE_PERIOD_FIELD
    ntd_boardings_field: str = NTD_BOARDINGS_FIELD
    ntd_days_field: str = NTD_DAYS_FIELD
    ntd_incomplete_field: str = NTD_INCOMPLETE_FIELD
    match_fallbacks: Sequence[str] = MATCH_FALLBACKS
    alighting_calibration: str = ALIGHTING_CALIBRATION
    calibration_factor_warn_low: float = CALIBRATION_FACTOR_WARN_LOW
    calibration_factor_warn_high: float = CALIBRATION_FACTOR_WARN_HIGH
    min_service_day_coverage_pct: float = MIN_SERVICE_DAY_COVERAGE_PCT
    min_signup_boardings_coverage_pct: float = MIN_SIGNUP_BOARDINGS_COVERAGE_PCT
    min_matched_event_pct: float = MIN_MATCHED_EVENT_PCT
    not_calibrated_groups: str = NOT_CALIBRATED_GROUPS


def _choice(value: str, choices: Sequence[str], setting: str, problems: List[str]) -> None:
    """Append a problem when *value* is not one of *choices*."""
    if value not in choices:
        problems.append(f"{setting} is {value!r}; use one of {', '.join(choices)}")


def service_period_numbers(settings: ModelSettings) -> Dict[str, Tuple[int, ...]]:
    """Check ``SERVICE_PERIOD_DAYS`` and return each service period's weekday numbers.

    Raises:
        SettingsError: If an entry is unusable or a weekday is in two entries.
    """
    numbers = build_day_types(settings.service_period_days)
    seen: Dict[int, str] = {}
    problems = []
    for name, days in numbers.items():
        for day in days:
            if day in seen:
                problems.append(f"{WEEKDAY_NAMES[day]} is in both {seen[day]!r} and {name!r}")
            seen[day] = name
    if problems:
        raise SettingsError(_problem_report("SERVICE_PERIOD_DAYS is not usable:", problems))
    return numbers


def check_settings(settings: ModelSettings) -> None:
    """Check the settings before any data is read.

    Raises:
        SettingsError: Listing every problem found.
    """
    problems: List[str] = []
    _choice(settings.route_key, ROUTE_KEYS, "ROUTE_KEY", problems)
    _choice(settings.stop_key, STOP_KEYS, "STOP_KEY", problems)
    _choice(settings.event_stop_field_holds, STOP_KEYS, "EVENT_STOP_FIELD_HOLDS", problems)
    _choice(settings.signup_stop_field_holds, STOP_KEYS, "SIGNUP_STOP_FIELD_HOLDS", problems)
    _choice(settings.alighting_calibration, ALIGHTING_MODES, "ALIGHTING_CALIBRATION", problems)
    _choice(settings.duplicate_signup_strata, DUPLICATE_MODES, "DUPLICATE_SIGNUP_STRATA", problems)
    _choice(
        settings.invalid_denominator_rows,
        INVALID_DENOMINATOR_MODES,
        "INVALID_DENOMINATOR_ROWS",
        problems,
    )
    _choice(settings.not_calibrated_groups, NOT_CALIBRATED_MODES, "NOT_CALIBRATED_GROUPS", problems)
    _choice(settings.denominator_check, DENOMINATOR_CHECK_MODES, "DENOMINATOR_CHECK", problems)
    for fallback in settings.match_fallbacks:
        _choice(fallback, FALLBACK_CHOICES, "MATCH_FALLBACKS entry", problems)
    for name in (
        "signup_route_field",
        "signup_stop_field",
        "signup_time_period_field",
        "signup_boardings_field",
        "signup_alightings_field",
        "signup_event_denominator_field",
        "event_stop_field",
        "ntd_route_field",
        "ntd_month_field",
        "ntd_service_period_field",
        "ntd_boardings_field",
    ):
        if not str(getattr(settings, name)).strip():
            problems.append(f"{name.upper()} is blank")
    if not settings.signup_paths_by_service_period and not settings.signup_service_period_field:
        problems.append(
            "SIGNUP_SERVICE_PERIOD_FIELD is blank; set it or SIGNUP_PATHS_BY_SERVICE_PERIOD"
        )
    if settings.signup_direction_field and not settings.event_direction_field:
        problems.append("EVENT_DIRECTION_FIELD is blank but SIGNUP_DIRECTION_FIELD is set")
    if not settings.holiday_service_period.strip():
        problems.append("HOLIDAY_SERVICE_PERIOD is blank")
    needs_gtfs = [
        reason
        for reason, needed in (
            (
                "EVENT_STOP_FIELD_HOLDS differs from STOP_KEY",
                settings.event_stop_field_holds != settings.stop_key,
            ),
            (
                "SIGNUP_STOP_FIELD_HOLDS differs from STOP_KEY",
                settings.signup_stop_field_holds != settings.stop_key,
            ),
            ("ROUTE_KEY is route_short_name", settings.route_key == "route_short_name"),
        )
        if needed
    ]
    if needs_gtfs and settings.gtfs_path is None:
        problems.append(
            "GTFS_PATH is blank, but a GTFS feed is needed because "
            + " and ".join(needs_gtfs)
            + ". Set GTFS_PATH (or --gtfs-path), or change those settings."
        )
    for setting, value in (
        ("MIN_SERVICE_DAY_COVERAGE_PCT", settings.min_service_day_coverage_pct),
        ("MIN_SIGNUP_BOARDINGS_COVERAGE_PCT", settings.min_signup_boardings_coverage_pct),
        ("MIN_MATCHED_EVENT_PCT", settings.min_matched_event_pct),
    ):
        if not 0 <= value <= 100:
            problems.append(f"{setting} is {value}; use a percentage from 0 to 100")
    if not 0 < settings.calibration_factor_warn_low < settings.calibration_factor_warn_high:
        problems.append(
            "CALIBRATION_FACTOR_WARN_LOW must be above 0 and below CALIBRATION_FACTOR_WARN_HIGH"
        )
    if not 0 < settings.denominator_ratio_min < settings.denominator_ratio_max:
        problems.append("DENOMINATOR_RATIO_MIN must be above 0 and below DENOMINATOR_RATIO_MAX")
    if settings.start_date and settings.end_date and settings.start_date > settings.end_date:
        problems.append("START_DATE is after END_DATE")
    try:
        names = service_period_numbers(settings)
    except SettingsError as exc:
        problems.append(str(exc))
        names = {}
    for key in settings.signup_paths_by_service_period:
        if names and normalize_service_period(key, list(names)) not in names:
            problems.append(
                f"SIGNUP_PATHS_BY_SERVICE_PERIOD key {key!r} is not a SERVICE_PERIOD_DAYS name"
            )
    if problems:
        raise SettingsError(_problem_report("The settings are not usable:", problems))


# =============================================================================
# TEXT AND KEY NORMALIZATION
# =============================================================================


def clean_text(values: pd.Series) -> pd.Series:
    """Return *values* as stripped text (object dtype); blanks become NaN.

    Identifiers stay text, so leading zeros are kept.
    """
    text = values.astype("string").str.strip()
    text = text.mask(text == "", pd.NA)
    return text.astype(object).where(text.notna(), np.nan)


def drop_float_suffix(values: pd.Series) -> pd.Series:
    """Turn spreadsheet whole numbers such as ``1001.0`` back into ``1001``."""
    return values.str.replace(r"^(\d+)\.0+$", r"\1", regex=True)


def normalize_route_labels(values: pd.Series) -> pd.Series:
    """Fold route values as ntd_monthly_trends_export.py does: upper case, no spaces, no .0."""
    text = drop_float_suffix(clean_text(values))
    text = text.str.upper().str.replace(" ", "", regex=False).str.replace(r"\.0$", "", regex=True)
    return text.mask(text == "", np.nan)


def label_key(value: object) -> str:
    """Return *value* casefolded without spaces, hyphens or underscores, for label matching."""
    return re.sub(r"[\s_\-]+", "", str(value)).casefold()


def label_keys(values: pd.Series) -> pd.Series:
    """Apply :func:`label_key` to the non-blank values of *values*."""
    return values.map(lambda v: label_key(v) if isinstance(v, str) else np.nan)


def normalize_service_period(value: object, names: Sequence[str]) -> object:
    """Return the configured service period name *value* means, or *value* unchanged.

    Matching ignores case, and Wkday / Sat / Sun style spellings are read as the
    standard names (the NTD exporter's rule).
    """
    if not isinstance(value, str):
        return value
    lookup = {n.casefold(): n for n in names}
    key = value.strip().casefold()
    key = SERVICE_PERIOD_SYNONYMS.get(key, key)
    return lookup.get(key, value.strip())


def normalize_service_periods(values: pd.Series, names: Sequence[str]) -> pd.Series:
    """Apply :func:`normalize_service_period` to a column."""
    return clean_text(values).map(lambda v: normalize_service_period(v, names))


def describe_rows(frame: pd.DataFrame, mask: pd.Series, limit: int = 10) -> str:
    """Name up to *limit* source rows (file and spreadsheet row) where *mask* is True."""
    rows = frame.loc[mask, ["_source", "_row"]]
    shown = [f"{src} row {row}" for src, row in rows.head(limit).itertuples(index=False)]
    more = f" (and {len(rows) - limit} more)" if len(rows) > limit else ""
    return ", ".join(shown) + more


# =============================================================================
# READING
# =============================================================================


def read_parquet_as_text(path: Path) -> pd.DataFrame:
    """Read a Parquet table with every column as text, so typed IDs keep their form.

    Raises:
        InputDataError: If pyarrow is missing or the file cannot be read.
    """
    try:
        pa = import_module("pyarrow")
        pq = import_module("pyarrow.parquet")
    except ImportError as exc:
        raise InputDataError(
            f"Reading {path.name} needs the pyarrow package; install it or use a CSV copy."
        ) from exc
    try:
        table = pq.read_table(path)
        table = table.cast(pa.schema([(name, pa.string()) for name in table.column_names]))
        frame = table.to_pandas()
    except Exception as exc:  # pyarrow raises several unrelated types
        raise InputDataError(f"Could not read Parquet file '{path}': {exc}") from exc
    return frame.astype(object).where(frame.notna(), np.nan)


def read_table(path: Path, label: str, sheet: Optional[str] = None) -> pd.DataFrame:
    """Read a CSV, Parquet or Excel table with every column as text.

    Args:
        path: The file.
        label: What the file is, for messages.
        sheet: Excel sheet name; None reads the first sheet.

    Returns:
        The table, columns stripped of surrounding spaces, blanks as NaN.

    Raises:
        InputDataError: If the file is missing or cannot be read.
    """
    if not path.is_file():
        raise InputDataError(f"{label} not found: {path}")
    suffix = path.suffix.casefold()
    try:
        if suffix == ".parquet":
            frame = read_parquet_as_text(path)
        elif suffix in (".xlsx", ".xlsm", ".xls"):
            frame = pd.read_excel(path, sheet_name=sheet if sheet else 0, dtype=str)
        else:
            frame = pd.read_csv(
                path,
                dtype=str,
                keep_default_na=False,
                na_values=[""],
                encoding="utf-8-sig",
                low_memory=False,
            )
    except InputDataError:
        raise
    except (OSError, ValueError, ImportError, UnicodeError) as exc:
        raise InputDataError(f"Could not read {label} '{path}': {exc}") from exc
    frame.columns = [str(c).strip() for c in frame.columns]
    return frame


def resolve_column(frame: pd.DataFrame, name: str, label: str, setting: str) -> str:
    """Return the column of *frame* called *name*, ignoring case and surrounding spaces.

    Raises:
        InputDataError: If there is no such column.
    """
    lookup = {str(c).strip().casefold(): c for c in frame.columns}
    found = lookup.get(name.strip().casefold())
    if found is None:
        raise InputDataError(
            f"{label} has no {name!r} column ({setting}). Its columns are: "
            + ", ".join(map(str, frame.columns))
        )
    return found


def parse_numbers(frame: pd.DataFrame, column: str, label: str) -> pd.Series:
    """Parse a numeric column (thousands commas allowed); blanks stay NaN.

    Raises:
        InputDataError: If a non-blank value is not a number.
    """
    text = clean_text(frame[column]).str.replace(",", "", regex=False)
    numbers = pd.to_numeric(text, errors="coerce").astype(float)
    bad = text.notna() & numbers.isna()
    if bad.any():
        where = describe_rows(frame, bad) if "_source" in frame else f"{int(bad.sum())} row(s)"
        raise InputDataError(f"{label} holds text that is not a number in {where}.")
    return numbers


def parse_one_date(value: str) -> Optional[pd.Timestamp]:
    """Parse one date or timestamp (month first, as US exports write) to midnight, or None."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        stamp = pd.to_datetime(value, errors="coerce")
    if pd.isna(stamp):
        return None
    stamp = pd.Timestamp(stamp)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_localize(None)
    return stamp.normalize()


def parse_service_dates(values: pd.Series) -> pd.Series:
    """Parse service dates to midnight timestamps (NaT if unreadable).

    Each distinct value is parsed on its own, so one file may mix formats such as
    ``1/5/2026`` and ``2026-01-05``.
    """
    text = clean_text(values)
    lookup = {value: parse_one_date(value) for value in text.dropna().unique()}
    return pd.to_datetime(text.map(lookup))


def read_gtfs_table(gtfs_path: Path, name: str, required: Sequence[str]) -> pd.DataFrame:
    """Read one GTFS file as text.

    Raises:
        InputDataError: If the file cannot be read or lacks a required column.
    """
    try:
        with open_gtfs_file(gtfs_path, name) as handle:
            frame = pd.read_csv(handle, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except (OSError, ValueError, UnicodeError) as exc:
        raise InputDataError(f"Could not read {name} from GTFS '{gtfs_path}': {exc}") from exc
    frame.columns = [str(c).strip() for c in frame.columns]
    missing = [c for c in required if c not in frame.columns]
    if missing:
        raise InputDataError(f"GTFS {name} has no {', '.join(missing)} column(s).")
    for column in frame.columns:
        frame[column] = clean_text(frame[column])
    return frame


def read_holidays_file(path: Path) -> List[str]:
    """Return the date strings in a holidays.txt-style file (one per line, # comments).

    Raises:
        SettingsError: If the file cannot be read.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise SettingsError(f"Could not read HOLIDAYS_FILE '{path}': {exc}") from exc
    lines = (raw.split("#", 1)[0].strip() for raw in text.splitlines())
    return [line for line in lines if line]


def read_direction_crosswalk(path: Path) -> Dict[Tuple[str, str], str]:
    """Read the route-specific direction crosswalk CSV.

    Returns:
        ``{(route label, signup label key): event direction value}``.

    Raises:
        InputDataError: If the file lacks a column or maps one label two ways.
    """
    frame = read_table(path, "DIRECTION_CROSSWALK_PATH")
    cols = [
        resolve_column(frame, name, "The direction crosswalk", "DIRECTION_CROSSWALK_PATH")
        for name in ("route", "signup_direction", "event_direction")
    ]
    routes = normalize_route_labels(frame[cols[0]])
    labels = label_keys(clean_text(frame[cols[1]]))
    values = clean_text(frame[cols[2]])
    out: Dict[Tuple[str, str], str] = {}
    problems = []
    for route, label, value in zip(routes, labels, values):
        if not all(isinstance(v, str) for v in (route, label, value)):
            problems.append("a row has a blank route, signup_direction or event_direction")
            continue
        key = (route, label)
        if key in out and label_key(out[key]) != label_key(value):
            problems.append(f"route {route} maps {label!r} to both {out[key]!r} and {value!r}")
        out[key] = value
    if problems:
        raise InputDataError(
            _problem_report(f"The direction crosswalk '{path}' is ambiguous:", problems)
        )
    return out


# =============================================================================
# ROUTES AND STOPS
# =============================================================================


def resolve_route_labels(
    route_ids: pd.Series,
    route_key: str,
    gtfs_routes: Optional[pd.DataFrame],
    reporting: Iterable[str],
) -> Tuple[pd.Series, pd.Series]:
    """Give each event route_id the route label the signup and NTD use.

    Args:
        route_ids: Event ``route_id`` values.
        route_key: ``ROUTE_KEY``.
        gtfs_routes: GTFS routes.txt as text, or None.
        reporting: Route labels found in the signup and NTD files.

    Returns:
        ``(labels, problems)``: the label for each event (NaN when none can be
        given) and a problem code (NaN when there is none).
    """
    ids = clean_text(route_ids)
    reporting_set = set(reporting)
    id_label = normalize_route_labels(ids)
    problems = pd.Series(np.nan, index=ids.index, dtype=object)
    if route_key == "route_id" or (route_key == "auto" and gtfs_routes is None):
        return id_label, problems
    assert gtfs_routes is not None  # check_settings requires GTFS for route_short_name
    short_col = gtfs_routes.get("route_short_name", pd.Series(np.nan, index=gtfs_routes.index))
    known = pd.DataFrame(
        {
            "route_id": gtfs_routes["route_id"],
            "id_label": normalize_route_labels(gtfs_routes["route_id"]),
            "name_label": normalize_route_labels(short_col),
        }
    ).drop_duplicates("route_id")
    name_of = dict(zip(known["route_id"], known["name_label"]))
    if route_key == "route_short_name":
        labels = ids.map(name_of)
        problems = problems.mask(
            ids.notna() & ~ids.isin(set(known["route_id"])), "route_not_in_gtfs"
        )
        problems = problems.mask(problems.isna() & ids.notna() & labels.isna(), "no_short_name")
        return labels, problems

    # auto: a reporting value that is one route's id and another route's short
    # name is ambiguous (the planning runner's rule), as is a route whose id and
    # short name are both reporting values that differ.
    ambiguous_ids: set[str] = set()
    for value in reporting_set:
        by_id = set(known.loc[known["id_label"] == value, "route_id"])
        by_name = set(known.loc[known["name_label"] == value, "route_id"])
        if by_id and by_name and by_id != by_name:
            ambiguous_ids |= by_id | by_name
    name_label = ids.map(name_of)
    use_id = id_label.isin(reporting_set)
    use_name = name_label.isin(reporting_set)
    labels = id_label.where(use_id | ~use_name, name_label)
    both = use_id & use_name & (id_label != name_label)
    problems = problems.mask(both | ids.isin(ambiguous_ids), "ambiguous_route_mapping")
    return labels, problems


def stop_lookup(stops: pd.DataFrame) -> pd.DataFrame:
    """Return the boarding locations of GTFS stops.txt (stop_id, stop_code)."""
    if "location_type" in stops.columns:
        stops = stops.loc[stops["location_type"].isna() | (stops["location_type"] == "0")]
    return stops[["stop_id", "stop_code"]].drop_duplicates("stop_id")


def translate_stops(
    values: pd.Series, holds: str, key: str, stops: Optional[pd.DataFrame]
) -> Tuple[pd.Series, pd.Series]:
    """Translate stop values to the stop key through GTFS when the two differ.

    Args:
        values: Stop values as text.
        holds: Which GTFS field *values* are (stop_id or stop_code).
        key: ``STOP_KEY``.
        stops: :func:`stop_lookup` output, or None when no translation is needed.

    Returns:
        ``(stop keys, problems)``; a value that cannot be translated has a NaN
        key and a problem code.
    """
    problems = pd.Series(np.nan, index=values.index, dtype=object)
    if holds == key:
        return values, problems
    assert stops is not None  # check_settings requires GTFS for a translation
    if holds == "stop_id":
        code_of = dict(zip(stops["stop_id"], stops["stop_code"]))
        out = values.map(code_of)
        known = values.isin(set(stops["stop_id"]))
        problems = problems.mask(values.notna() & ~known, "stop_id_not_in_gtfs")
        problems = problems.mask(values.notna() & known & out.isna(), "no_stop_code_in_gtfs")
        return out, problems
    coded = stops.dropna(subset=["stop_code"])
    counts = coded.groupby("stop_code")["stop_id"].nunique()
    single = coded[coded["stop_code"].isin(counts[counts == 1].index)]
    out = values.map(dict(zip(single["stop_code"], single["stop_id"])))
    shared = values.isin(set(counts[counts > 1].index))
    problems = problems.mask(values.notna() & shared, "stop_code_shared_by_several_stop_ids")
    problems = problems.mask(values.notna() & out.isna() & problems.isna(), "stop_code_not_in_gtfs")
    return out, problems


# =============================================================================
# SIGNUP
# =============================================================================


class SignupData(NamedTuple):
    """The signup after normalization, validation and rate derivation."""

    rows: pd.DataFrame  # usable rows: route, _dir, _stop, periods, _b, _a, _d
    strata: pd.DataFrame  # valid strata with _rate_b and _rate_a
    excluded: pd.DataFrame  # STRATUM_KEYS plus reason, for strata left out
    totals: pd.DataFrame  # route, service_period, signup_daily_boardings / _stop_events
    time_period_map: Dict[str, str]
    direction_pairs: List[Tuple[str, str, str]]  # (route, signup label, event value)
    notes: List[str]


def signup_files(settings: ModelSettings) -> List[Tuple[Path, Optional[str]]]:
    """Return the signup files to read, each with its service period (None = from a column)."""
    if settings.signup_paths_by_service_period:
        return [
            (Path(p).expanduser(), sp) for sp, p in settings.signup_paths_by_service_period.items()
        ]
    return [(settings.signup_path, None)]


def load_signup(settings: ModelSettings) -> pd.DataFrame:
    """Read the signup file(s) into one table with internal column names.

    Returns:
        Text columns ``_route_raw``, ``_dir_raw``, ``_stop_raw``, ``_tp_raw``,
        ``_sp_raw``, ``_b_raw``, ``_a_raw``, ``_d_raw`` plus ``_source`` and
        ``_row`` (spreadsheet row number) for messages.
    """
    specs = signup_files(settings)
    fields = {
        "_route_raw": (settings.signup_route_field, "SIGNUP_ROUTE_FIELD"),
        "_stop_raw": (settings.signup_stop_field, "SIGNUP_STOP_FIELD"),
        "_tp_raw": (settings.signup_time_period_field, "SIGNUP_TIME_PERIOD_FIELD"),
        "_b_raw": (settings.signup_boardings_field, "SIGNUP_BOARDINGS_FIELD"),
        "_a_raw": (settings.signup_alightings_field, "SIGNUP_ALIGHTINGS_FIELD"),
        "_d_raw": (settings.signup_event_denominator_field, "SIGNUP_EVENT_DENOMINATOR_FIELD"),
    }
    if settings.signup_direction_field:
        fields["_dir_raw"] = (settings.signup_direction_field, "SIGNUP_DIRECTION_FIELD")
    frames = []
    for path, service_period in specs:
        label = f"Signup file '{path.name}'"
        raw = read_table(path, label, settings.signup_sheet)
        part = pd.DataFrame(index=raw.index)
        for internal, (name, setting) in fields.items():
            part[internal] = raw[resolve_column(raw, name, label, setting)]
        if service_period is None:
            col = resolve_column(
                raw, settings.signup_service_period_field, label, "SIGNUP_SERVICE_PERIOD_FIELD"
            )
            part["_sp_raw"] = raw[col]
        else:
            part["_sp_raw"] = service_period
        if "_dir_raw" not in part:
            part["_dir_raw"] = np.nan
        part["_source"] = path.name
        part["_row"] = part.index + 2  # one header row, rows counted from 1
        frames.append(part)
    signup = pd.concat(frames, ignore_index=True)
    if signup.empty:
        raise InputDataError("The signup file(s) hold no rows.")
    return signup


def map_signup_time_periods(
    labels: pd.Series, mapping: Mapping[str, str], periods: Sequence[TimePeriod]
) -> Tuple[pd.Series, Dict[str, str]]:
    """Map signup time-period labels to the configured time-period names.

    Raises:
        InputDataError: If a label maps to no time period.
    """
    names = {label_key(p.name): p.name for p in periods}
    explicit = {label_key(k): v for k, v in mapping.items()}
    used: Dict[str, str] = {}
    problems = []
    for label in sorted(labels.dropna().unique()):
        key = label_key(label)
        target = explicit.get(key, label)
        if label_key(target) in names:
            used[label] = names[label_key(target)]
        elif key in explicit:
            problems.append(f"{label!r} maps to {target!r}, which is not a time period name")
        else:
            problems.append(f"{label!r} matches no time period name")
    if problems:
        raise InputDataError(
            _problem_report("Signup time periods do not match TIME_PERIODS:", problems)
            + "\nTime period names: "
            + ", ".join(p.name for p in periods)
            + ". Add the labels to SIGNUP_TIME_PERIOD_MAP."
        )
    return labels.map(used), used


def map_signup_directions(
    signup: pd.DataFrame,
    global_map: Mapping[str, str],
    route_map: Mapping[Tuple[str, str], str],
) -> Tuple[pd.Series, List[Tuple[str, str, str]], List[str]]:
    """Give each signup row the event direction value its label stands for.

    Returns:
        ``(event direction values, pairs used, labels without a mapping)``.

    Raises:
        InputDataError: If two labels of one route land on the same direction.
    """
    global_lookup: Dict[str, str] = {}
    for label, value in global_map.items():
        key = label_key(label)
        if key in global_lookup and label_key(global_lookup[key]) != label_key(value):
            raise InputDataError(f"DIRECTION_CROSSWALK maps {label!r} two ways.")
        global_lookup[key] = str(value).strip()
    mapped_routes = {route for route, _ in route_map}
    configured = bool(global_lookup or route_map)
    pairs = (
        signup[["route", "_dir_raw"]].dropna().drop_duplicates().sort_values(["route", "_dir_raw"])
    )
    value_of: Dict[Tuple[str, str], str] = {}
    unmapped: List[str] = []
    used: List[Tuple[str, str, str]] = []
    for route, label in pairs.itertuples(index=False):
        key = label_key(label)
        if route in mapped_routes:
            value = route_map.get((route, key))
        else:
            value = global_lookup.get(key)
        if value is None:
            value = label
            if configured:
                unmapped.append(f"route {route}: {label!r}")
        value_of[(route, label)] = value
        used.append((route, label, value))
    values = pd.Series(
        [value_of.get((r, d), np.nan) for r, d in zip(signup["route"], signup["_dir_raw"])],
        index=signup.index,
        dtype=object,
    )
    check = pd.DataFrame({"route": signup["route"], "value": label_keys(values)})
    check["label"] = label_keys(signup["_dir_raw"])
    labels_per = check.dropna().groupby(["route", "value"])["label"].nunique()
    clash = labels_per[labels_per > 1]
    if not clash.empty:
        details = [
            f"route {route}: labels "
            + ", ".join(
                sorted(
                    set(
                        signup.loc[
                            (check["route"] == route) & (check["value"] == value), "_dir_raw"
                        ]
                    )
                )
            )
            + f" all map to direction {value!r}"
            for route, value in clash.index
        ]
        raise InputDataError(
            _problem_report("The direction mapping is ambiguous:", details)
            + "\nGive each signup direction label of a route its own event direction."
        )
    return values, used, unmapped


def prepare_signup(
    raw: pd.DataFrame,
    settings: ModelSettings,
    service_periods: Sequence[str],
    stops: Optional[pd.DataFrame],
    route_map: Mapping[Tuple[str, str], str],
) -> SignupData:
    """Normalize, validate and aggregate the signup, and derive rates per stop event.

    Raises:
        InputDataError: If the signup fails a check.
    """
    notes: List[str] = []
    signup = raw.copy()
    signup["route"] = normalize_route_labels(signup["_route_raw"])
    signup["_stop_raw"] = drop_float_suffix(clean_text(signup["_stop_raw"]))
    signup["_tp_raw"] = clean_text(signup["_tp_raw"])
    signup["_dir_raw"] = clean_text(signup["_dir_raw"])
    signup["service_period"] = normalize_service_periods(signup["_sp_raw"], service_periods)
    required = {"route": "route", "_stop_raw": "stop", "_tp_raw": "time period"}
    required["service_period"] = "service period"
    if settings.signup_direction_field:
        required["_dir_raw"] = "direction"
    for column, what in required.items():
        blank = signup[column].isna()
        if blank.any():
            raise InputDataError(
                f"Signup rows have a blank {what}: {describe_rows(signup, blank)}. "
                "Every row needs a route, stop, time period, service period and direction."
            )
    signup["_b"] = parse_numbers(signup, "_b_raw", f"Signup {settings.signup_boardings_field}")
    signup["_a"] = parse_numbers(signup, "_a_raw", f"Signup {settings.signup_alightings_field}")
    signup["_d"] = parse_numbers(
        signup, "_d_raw", f"Signup {settings.signup_event_denominator_field}"
    )
    for column, name in (
        ("_b", settings.signup_boardings_field),
        ("_a", settings.signup_alightings_field),
    ):
        blank = signup[column].isna()
        if blank.any():
            raise InputDataError(
                f"Signup {name} is blank in {describe_rows(signup, blank)}. A blank is not "
                "a zero; fill it in or remove the row."
            )
    negative = (signup[["_b", "_a", "_d"]] < 0).any(axis=1)
    if negative.any():
        raise InputDataError(f"Signup values are negative in {describe_rows(signup, negative)}.")

    unknown_sp = ~signup["service_period"].isin(service_periods)
    if unknown_sp.any():
        values = sorted(set(signup.loc[unknown_sp, "service_period"]))
        note = (
            f"Left out {int(unknown_sp.sum())} signup row(s) whose service period matches no "
            f"SERVICE_PERIOD_DAYS name: {', '.join(values)}"
        )
        logging.warning("%s.", note)
        notes.append(note)
        signup = signup.loc[~unknown_sp].copy()

    signup["time_period"], tp_map = map_signup_time_periods(
        signup["_tp_raw"], settings.signup_time_period_map, settings.periods
    )
    if settings.signup_direction_field:
        direction, pairs, unmapped = map_signup_directions(
            signup, settings.direction_crosswalk, route_map
        )
        if unmapped:
            note = "Signup direction labels with no crosswalk entry, compared as written: " + (
                "; ".join(unmapped)
            )
            logging.warning("%s.", note)
            notes.append(note)
        signup["_direction"] = direction
        signup["_dir"] = label_keys(direction)
    else:
        pairs = []
        signup["_direction"] = np.nan
        signup["_dir"] = "*"  # one pooled direction; never compared with events

    totals = signup.groupby(["route", "service_period"], as_index=False).agg(
        signup_daily_boardings=("_b", "sum")
    )

    signup["_stop"], stop_problem = translate_stops(
        signup["_stop_raw"], settings.signup_stop_field_holds, settings.stop_key, stops
    )
    unresolved = stop_problem.notna()
    if unresolved.any():
        counts = stop_problem[unresolved].value_counts()
        lost = signup.loc[unresolved, "_b"].sum()
        note = (
            f"Left out {int(unresolved.sum())} signup row(s) ({lost:,.1f} average-day "
            f"boardings) whose stop could not be translated to {settings.stop_key}: "
            + ", ".join(f"{k} {v}" for k, v in counts.items())
            + "; e.g. "
            + ", ".join(sorted(set(signup.loc[unresolved, "_stop_raw"]))[:10])
        )
        logging.warning("%s.", note)
        notes.append(note)
        signup = signup.loc[~unresolved].copy()

    duplicated = signup.duplicated(STRATUM_KEYS, keep=False)
    if duplicated.any():
        n_strata = signup.loc[duplicated, STRATUM_KEYS].drop_duplicates().shape[0]
        if settings.duplicate_signup_strata == "error":
            raise InputDataError(
                f"{n_strata} signup stratum/strata (route x direction x stop x time period x "
                f"service period) appear on more than one row: {describe_rows(signup, duplicated)}."
                " Remove repeated rows, or set DUPLICATE_SIGNUP_STRATA = 'sum' if the rows are "
                "separate parts of one stratum (a stop served twice per trip)."
            )
        note = f"Summed {int(duplicated.sum())} signup rows into {n_strata} repeated strata"
        logging.warning("%s (DUPLICATE_SIGNUP_STRATA = 'sum').", note)
        notes.append(note)
    rows = signup.copy()
    strata = signup.groupby(STRATUM_KEYS, as_index=False).agg(
        _b=("_b", "sum"),
        _a=("_a", "sum"),
        _d=("_d", "sum"),
        _d_count=("_d", "count"),
        _rows=("_d", "size"),
        _source=("_source", "first"),
        _row=("_row", "first"),
    )
    # A blank denominator on any row of a stratum leaves its sum unusable.
    strata.loc[strata["_d_count"] < strata["_rows"], "_d"] = np.nan
    strata = strata.drop(columns=["_d_count", "_rows"])

    no_denominator = strata["_d"].isna() | (strata["_d"] <= 0)
    riders = (strata["_b"] > 0) | (strata["_a"] > 0)
    invalid = no_denominator & riders
    if invalid.any() and settings.invalid_denominator_rows == "error":
        field = settings.signup_event_denominator_field
        raise InputDataError(
            f"{int(invalid.sum())} signup stratum/strata have boardings or alightings but a zero "
            f"or blank {field}: {describe_rows(strata, invalid)}. "
            "The rate per stop event cannot be derived there. Check the denominator field, or "
            "set INVALID_DENOMINATOR_ROWS = 'exclude' to leave those strata out."
        )
    excluded = pd.concat(
        [
            strata.loc[invalid, STRATUM_KEYS].assign(reason="signup_stratum_invalid_denominator"),
            strata.loc[no_denominator & ~riders, STRATUM_KEYS].assign(
                reason="signup_stratum_without_service"
            ),
        ],
        ignore_index=True,
    )
    if invalid.any():
        note = (
            f"Left out {int(invalid.sum())} signup strata with riders but no usable "
            f"{settings.signup_event_denominator_field} (INVALID_DENOMINATOR_ROWS = 'exclude')"
        )
        logging.warning("%s.", note)
        notes.append(note)
    if (no_denominator & ~riders).any():
        notes.append(
            f"Left out {int((no_denominator & ~riders).sum())} signup strata with no riders "
            f"and no {settings.signup_event_denominator_field} (no service in the signup)"
        )
    strata = strata.loc[~no_denominator].copy()
    strata["_rate_b"] = strata["_b"] / strata["_d"]
    strata["_rate_a"] = strata["_a"] / strata["_d"]
    stop_events = strata.groupby(["route", "service_period"], as_index=False).agg(
        signup_daily_stop_events=("_d", "sum")
    )
    totals = totals.merge(stop_events, on=["route", "service_period"], how="left")
    return SignupData(rows, strata, excluded, totals, tp_map, pairs, notes)


# =============================================================================
# EVENTS
# =============================================================================


def first_readable_time(frame: pd.DataFrame, columns: Sequence[str]) -> Tuple[pd.Series, pd.Series]:
    """Return the raw value and minute of day from the first column with a readable time."""
    raw = pd.Series(np.nan, index=frame.index, dtype=object)
    minutes = pd.Series(np.nan, index=frame.index, dtype="float64")
    for column in columns:
        if column not in frame.columns:
            continue
        todo = minutes.isna()
        if not todo.any():
            break
        values = frame.loc[todo, column]
        found = minute_of_day(values)
        got = found.index[found.notna()]
        minutes.loc[got] = found.loc[got]
        raw.loc[got] = values.loc[got]
    return raw, minutes


def assign_service_periods(
    frame: pd.DataFrame,
    dates: pd.Series,
    settings: ModelSettings,
    numbers: Mapping[str, Tuple[int, ...]],
) -> Tuple[pd.Series, pd.Series]:
    """Return each row's service period and how it was found.

    The weekday rule (``SERVICE_PERIOD_DAYS``) applies unless
    ``EVENT_SERVICE_PERIOD_FIELD`` names a column; holidays then go to
    ``HOLIDAY_SERVICE_PERIOD``.
    """
    names = list(numbers)
    if settings.event_service_period_field:
        column = resolve_column(
            frame, settings.event_service_period_field, "TIDES data", "EVENT_SERVICE_PERIOD_FIELD"
        )
        period = normalize_service_periods(frame[column], [*names, settings.holiday_service_period])
        basis = pd.Series("event_field", index=frame.index, dtype=object)
        return period, basis
    weekday = dates.dt.weekday
    period = pd.Series(np.nan, index=frame.index, dtype=object)
    for name, days in numbers.items():
        period = period.mask(weekday.isin(days), name)
    basis = pd.Series("weekday_rule", index=frame.index, dtype=object)
    if settings.holidays:
        is_holiday = dates.isin(pd.to_datetime(list(settings.holidays)))
        period = period.mask(is_holiday, settings.holiday_service_period)
        basis = basis.mask(is_holiday, "holiday_list")
    return period, basis


def filter_trips(trips: pd.DataFrame) -> Tuple[pd.DataFrame, List[str]]:
    """Keep in-service, not-canceled trips; one row per service_date + trip_id_performed."""
    notes = []
    keep = pd.Series(True, index=trips.index)
    if "schedule_relationship" in trips.columns:
        status = clean_text(trips["schedule_relationship"]).fillna("scheduled").str.casefold()
        canceled = status.isin(["canceled", "cancelled"])
        keep &= ~canceled
        if canceled.any():
            notes.append(f"Left out {int(canceled.sum())} canceled trip(s)")
    if "trip_type" in trips.columns:
        kind = clean_text(trips["trip_type"]).fillna("in service").str.casefold()
        other = kind != "in service"
        keep &= ~other
        if other.any():
            notes.append(f"Left out {int(other.sum())} non-revenue trip(s) (trip_type)")
    kept = trips.loc[keep & trips["service_date"].notna()]
    duplicated = kept.duplicated(["service_date", "trip_id_performed"])
    if duplicated.any():
        notes.append(
            f"trips_performed repeats {int(duplicated.sum())} service_date + trip_id_performed "
            "pair(s); the first row of each is used"
        )
    return kept.loc[~duplicated].copy(), notes


def prepare_events(
    visits: pd.DataFrame,
    trips: pd.DataFrame,
    settings: ModelSettings,
    numbers: Mapping[str, Tuple[int, ...]],
    stops: Optional[pd.DataFrame],
    gtfs_routes: Optional[pd.DataFrame],
    reporting_routes: Iterable[str],
) -> Tuple[pd.DataFrame, pd.DataFrame, List[str]]:
    """Join stop visits to trips and give every observed stop event its keys.

    Returns:
        ``(events, trips kept, notes)``.

    Raises:
        InputDataError: If a required column is missing or nothing survives.
    """
    notes: List[str] = []
    keys = ["service_date", "trip_id_performed"]
    for frame, label in ((visits, "stop_visits"), (trips, "trips_performed")):
        missing = [c for c in keys if c not in frame.columns]
        if missing:
            raise InputDataError(f"{label} has no {', '.join(missing)} column(s).")
    if "route_id" not in trips.columns:
        raise InputDataError("trips_performed has no route_id column.")
    visits = visits.copy()
    trips = trips.copy()
    for frame in (visits, trips):
        frame["trip_id_performed"] = clean_text(frame["trip_id_performed"])
        frame["service_date"] = parse_service_dates(frame["service_date"])
    bad_dates = visits["service_date"].isna()
    if bad_dates.any():
        notes.append(f"Left out {int(bad_dates.sum())} stop visit(s) with no readable service_date")
        visits = visits.loc[~bad_dates]
    for date, setting, keep in (
        (settings.start_date, "START_DATE", lambda d, b: d >= b),
        (settings.end_date, "END_DATE", lambda d, b: d <= b),
    ):
        if date is not None:
            bound = pd.Timestamp(date)
            visits = visits.loc[keep(visits["service_date"], bound)]
            trips = trips.loc[trips["service_date"].isna() | keep(trips["service_date"], bound)]
            notes.append(f"{setting} {date.isoformat()} applied")
    trips, trip_notes = filter_trips(trips)
    notes.extend(trip_notes)

    present_apc = [c for c in APC_COUNT_COLUMNS if c in visits.columns]
    if (
        present_apc
        and visits[present_apc].apply(pd.to_numeric, errors="coerce").notna().any().any()
    ):
        note = (
            "stop_visits holds APC counts; this script ignores them and models ridership from "
            "the signup and NTD (ridership_from_tides.py reads observed APC counts)"
        )
        logging.warning("%s.", note)
        notes.append(note)

    direction_col = settings.event_direction_field
    trip_cols = ["route_id", "trip_id_scheduled"]
    if direction_col:
        trip_cols.append(direction_col)
    if settings.event_service_period_field:
        trip_cols.append(settings.event_service_period_field)
    trip_cols = [c for c in dict.fromkeys(trip_cols) if c in trips.columns]
    visit_side = visits.drop(columns=[c for c in trip_cols if c in visits.columns])
    joined = visit_side.merge(trips[[*keys, *trip_cols]], on=keys, how="left", indicator=True)
    no_trip = joined["_merge"] != "both"
    if no_trip.any():
        notes.append(
            f"Left out {int(no_trip.sum())} stop visit(s) with no in-service trips_performed row "
            "on the same service_date (canceled, non-revenue or absent trips)"
        )
    events = joined.loc[~no_trip].drop(columns="_merge").reset_index(drop=True)

    if "schedule_relationship" in events.columns and settings.excluded_visit_statuses:
        excluded = {s.casefold() for s in settings.excluded_visit_statuses}
        status = clean_text(events["schedule_relationship"]).fillna("").str.casefold()
        drop = status.isin(excluded)
        if drop.any():
            notes.append(
                f"Left out {int(drop.sum())} stop visit(s) marked "
                + "/".join(settings.excluded_visit_statuses)
            )
            events = events.loc[~drop].reset_index(drop=True)
    if "trip_stop_sequence" in events.columns:
        repeat = events.duplicated([*keys, "trip_stop_sequence"])
        what = "repeated service_date + trip_id_performed + trip_stop_sequence"
    else:
        repeat = events.duplicated()
        what = "exactly repeated"
    if repeat.any():
        notes.append(f"Left out {int(repeat.sum())} {what} stop visit(s); the first is kept")
        events = events.loc[~repeat].reset_index(drop=True)
    if events.empty:
        raise InputDataError(
            "No observed stop events remain after joining stop_visits to in-service "
            "trips_performed rows. Check that both tables cover the same service dates and "
            "trip_id_performed values."
        )

    if settings.signup_direction_field and direction_col not in events.columns:
        raise InputDataError(
            f"Neither trips_performed nor stop_visits has the {direction_col!r} column "
            "(EVENT_DIRECTION_FIELD)."
        )
    stop_col = resolve_column(events, settings.event_stop_field, "stop_visits", "EVENT_STOP_FIELD")
    events["_stop_raw"] = clean_text(events[stop_col])
    events["_stop"], events["_stop_problem"] = translate_stops(
        events["_stop_raw"], settings.event_stop_field_holds, settings.stop_key, stops
    )
    events["route_id"] = clean_text(events["route_id"])
    events["route"], events["_route_problem"] = resolve_route_labels(
        events["route_id"], settings.route_key, gtfs_routes, reporting_routes
    )
    if settings.signup_direction_field:
        events["_direction"] = clean_text(events[direction_col])
        events["_dir"] = label_keys(events["_direction"])
    else:
        events["_direction"] = (
            clean_text(events[direction_col]) if direction_col in events.columns else np.nan
        )
        events["_dir"] = "*"
    events["service_period"], events["service_period_basis"] = assign_service_periods(
        events, events["service_date"], settings, numbers
    )
    events["month"] = events["service_date"].dt.strftime("%Y-%m")

    events["scheduled_time"], scheduled = first_readable_time(
        events, settings.scheduled_time_fields
    )
    events["observed_time"], observed = first_readable_time(events, settings.observed_time_fields)
    minutes = scheduled.fillna(observed)
    events["time_period_basis"] = np.where(
        scheduled.notna(), "scheduled", np.where(observed.notna(), "observed", "none")
    )
    lookup = period_lookup(settings.periods)
    events["time_period"] = pd.Series(np.nan, index=events.index, dtype=object)
    readable = minutes.notna()
    events.loc[readable, "time_period"] = lookup[minutes[readable].astype(int).to_numpy()]

    trips["route"], _ = resolve_route_labels(
        trips["route_id"], settings.route_key, gtfs_routes, reporting_routes
    )
    trips["month"] = trips["service_date"].dt.strftime("%Y-%m")
    if settings.event_service_period_field and (
        settings.event_service_period_field not in trips.columns
    ):
        trips["service_period"] = np.nan
    else:
        trips["service_period"], _ = assign_service_periods(
            trips, trips["service_date"], settings, numbers
        )
    return events, trips, notes


# =============================================================================
# MATCHING
# =============================================================================


def match_levels(settings: ModelSettings) -> List[Tuple[str, List[str]]]:
    """Return the (level name, signup keys) pairs to try, in order, without repeats."""
    drops: List[Tuple[str, ...]] = [()]
    drops.extend(FALLBACK_DROPS[f] for f in settings.match_fallbacks)
    levels: List[Tuple[str, List[str]]] = []
    seen: set[frozenset[str]] = set()
    for dropped in drops:
        removed = set(dropped)
        if not settings.signup_direction_field:
            removed.add("_dir")
        keys = [k for k in STRATUM_KEYS if k not in removed]
        if frozenset(keys) in seen:
            continue
        seen.add(frozenset(keys))
        levels.append((LEVEL_NAMES[frozenset(keys)], keys))
    return levels


def match_events(events: pd.DataFrame, signup: SignupData, settings: ModelSettings) -> pd.DataFrame:
    """Give each event the signup rate of its stratum, recording the level it matched at.

    Exact matching comes first; each fallback in ``MATCH_FALLBACKS`` then pools the
    signup strata over the keys it drops (summing boardings, alightings and
    denominators before dividing). Unmatched events keep blank rates and get an
    ``unmatched_reason``.
    """
    out = events.copy()
    out["base_boardings_per_event"] = np.nan
    out["base_alightings_per_event"] = np.nan
    out["model_match_level"] = MATCH_UNMATCHED
    eligible = out["_route_problem"].isna() & out["_stop_problem"].isna()
    for level, keys in match_levels(settings):
        todo = eligible & (out["model_match_level"] == MATCH_UNMATCHED)
        todo &= out[keys].notna().all(axis=1)
        if not todo.any():
            continue
        # Pooled rate = summed riders / summed denominators (on unique keys this
        # is the stratum's own rate).
        table = signup.strata.groupby(keys, as_index=False)[["_b", "_a", "_d"]].sum()
        table["_rate_b"] = table["_b"] / table["_d"]
        table["_rate_a"] = table["_a"] / table["_d"]
        table = table[[*keys, "_rate_b", "_rate_a"]]
        merged = (
            out.loc[todo, keys]
            .reset_index()
            .merge(table, on=keys, how="left", validate="many_to_one")
            .set_index("index")
        )
        hit = merged.index[merged["_rate_b"].notna()]
        out.loc[hit, "base_boardings_per_event"] = merged.loc[hit, "_rate_b"]
        out.loc[hit, "base_alightings_per_event"] = merged.loc[hit, "_rate_a"]
        out.loc[hit, "model_match_level"] = level
    out["unmatched_reason"] = unmatched_reasons(out, signup, settings)
    return out


def _in_reference(
    frame: pd.DataFrame, mask: pd.Series, ref: pd.DataFrame, keys: List[str]
) -> pd.Series:
    """Return, for rows where *mask* is True, whether their *keys* appear in *ref*."""
    result = pd.Series(False, index=frame.index)
    if not mask.any() or ref.empty:
        return result
    reference = pd.MultiIndex.from_frame(ref[keys].drop_duplicates())
    result.loc[mask] = pd.MultiIndex.from_frame(frame.loc[mask, keys]).isin(reference)
    return result


def unmatched_reasons(
    events: pd.DataFrame, signup: SignupData, settings: ModelSettings
) -> pd.Series:
    """Explain why each unmatched event found no signup stratum (NaN for matched events)."""
    reason: pd.Series = pd.Series(index=events.index, dtype=object)
    todo = events["model_match_level"] == MATCH_UNMATCHED

    def assign(mask: pd.Series, value: pd.Series | str) -> None:
        nonlocal todo
        hit = todo & mask
        if not isinstance(value, pd.Series):
            value = pd.Series(value, index=events.index, dtype=object)
        reason.loc[hit] = value.loc[hit]
        todo = todo & ~hit

    rows = signup.rows
    assign(events["_route_problem"].notna(), events["_route_problem"])
    assign(events["_stop_problem"].notna(), events["_stop_problem"])
    assign(events["route"].isna(), "no_route_value")
    assign(events["_stop"].isna(), "no_stop_value")
    assign(events["service_period"].isna(), "no_service_period")
    assign(
        ~events["service_period"].isin(set(rows["service_period"])), "service_period_not_in_signup"
    )
    assign(~_in_reference(events, todo, rows, ["route", "service_period"]), "route_not_in_signup")
    assign(
        ~_in_reference(events, todo, rows, ["route", "service_period", "_stop"]),
        "stop_not_on_route_in_signup",
    )
    if settings.signup_direction_field:
        assign(events["_dir"].isna(), "no_event_direction")
        assign(
            ~_in_reference(events, todo, rows, ["route", "service_period", "_stop", "_dir"]),
            "direction_not_in_signup",
        )
    assign(events["time_period"].isna(), "no_event_time")
    for excluded_reason in ("signup_stratum_invalid_denominator", "signup_stratum_without_service"):
        ref = signup.excluded.loc[signup.excluded["reason"] == excluded_reason]
        assign(_in_reference(events, todo, ref, STRATUM_KEYS), excluded_reason)
    assign(pd.Series(True, index=events.index), "time_period_not_in_signup")
    return reason


# =============================================================================
# NTD
# =============================================================================


def parse_months(values: pd.Series) -> pd.Series:
    """Return ``YYYY-MM`` for NTD month values (dates or ``Mon-YYYY``); NaN if unreadable."""
    text = clean_text(values)
    lookup: Dict[str, object] = {}
    for value in text.dropna().unique():
        try:
            parsed: Optional[pd.Timestamp] = pd.Timestamp(dt.datetime.strptime(value, "%b-%Y"))
        except ValueError:
            parsed = parse_one_date(value)
        lookup[value] = np.nan if parsed is None else parsed.strftime("%Y-%m")
    return text.map(lookup)


def prepare_ntd(
    raw: pd.DataFrame, settings: ModelSettings, service_periods: Sequence[str]
) -> pd.DataFrame:
    """Return one row per route x month x service period of NTD control totals.

    Repeated rows for one group are kept as a single row with ``ntd_rows`` > 1
    and blank totals, so the group is reported as ambiguous rather than summed.

    Raises:
        InputDataError: If a column is missing or a value is unreadable.
    """
    label = "The NTD monthly file"
    frame = pd.DataFrame(index=raw.index)
    frame["_source"] = "NTD file"
    frame["_row"] = raw.index + 2
    col = resolve_column(raw, settings.ntd_route_field, label, "NTD_ROUTE_FIELD")
    frame["route"] = normalize_route_labels(raw[col])
    col = resolve_column(raw, settings.ntd_month_field, label, "NTD_MONTH_FIELD")
    frame["month"] = parse_months(raw[col])
    bad = frame["month"].isna()
    if bad.any():
        raise InputDataError(
            f"{label} has blank or unreadable months in {describe_rows(frame, bad)}."
        )
    col = resolve_column(raw, settings.ntd_service_period_field, label, "NTD_SERVICE_PERIOD_FIELD")
    frame["service_period"] = normalize_service_periods(raw[col], service_periods)
    col = resolve_column(raw, settings.ntd_boardings_field, label, "NTD_BOARDINGS_FIELD")
    frame["_board"] = raw[col]
    frame["ntd_boardings"] = parse_numbers(frame, "_board", f"NTD {settings.ntd_boardings_field}")
    if settings.ntd_days_field:
        col = resolve_column(raw, settings.ntd_days_field, label, "NTD_DAYS_FIELD")
        frame["_days"] = raw[col]
        frame["ntd_service_days"] = parse_numbers(frame, "_days", f"NTD {settings.ntd_days_field}")
    else:
        frame["ntd_service_days"] = np.nan
    if settings.ntd_incomplete_field:
        col = resolve_column(raw, settings.ntd_incomplete_field, label, "NTD_INCOMPLETE_FIELD")
        frame["_inc"] = raw[col]
        incomplete = parse_numbers(frame, "_inc", f"NTD {settings.ntd_incomplete_field}")
        frame["ntd_incomplete"] = incomplete.fillna(0) > 0
    else:
        frame["ntd_incomplete"] = False
    frame = frame.dropna(subset=["route"])
    grouped = frame.groupby(GROUP_KEYS, as_index=False).agg(
        ntd_rows=("ntd_boardings", "size"),
        ntd_boardings=("ntd_boardings", "first"),
        ntd_service_days=("ntd_service_days", "first"),
        ntd_incomplete=("ntd_incomplete", "any"),
    )
    repeated = grouped["ntd_rows"] > 1
    grouped.loc[repeated, ["ntd_boardings", "ntd_service_days"]] = np.nan
    return grouped


# =============================================================================
# CALIBRATION AND QA
# =============================================================================


def _pct(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    """Return 100 * numerator / denominator, NaN where the denominator is not positive."""
    den = denominator.where(denominator > 0)
    return 100.0 * numerator / den


def _join_flags(frame: pd.DataFrame, conditions: Sequence[Tuple[str, pd.Series]]) -> pd.Series:
    """Return the ``;``-joined names of the conditions that hold on each row."""
    text = pd.Series("", index=frame.index, dtype=object)
    for name, condition in conditions:
        holds = condition.fillna(False).astype(bool)
        text = text.where(~holds, text + ";" + name)
    return text.str.lstrip(";")


def build_qa(
    events: pd.DataFrame,
    trips: pd.DataFrame,
    signup: SignupData,
    ntd: pd.DataFrame,
    settings: ModelSettings,
) -> pd.DataFrame:
    """Summarize coverage and calibrate each route x month x service period group."""
    levels = match_levels(settings)
    primary = levels[0][0]
    ev = events.assign(
        _matched=events["model_match_level"] != MATCH_UNMATCHED,
        _exact=events["model_match_level"] == "exact",
        _primary=events["model_match_level"] == primary,
        _observed_time=events["time_period_basis"] == "observed",
        _ambiguous=events["_route_problem"] == "ambiguous_route_mapping",
        _trip=events["service_date"].dt.strftime("%Y-%m-%d")
        + "|"
        + events["trip_id_performed"].astype(str),
    )
    qa = ev.groupby(GROUP_KEYS, dropna=False).agg(
        observed_stop_events=("_matched", "size"),
        matched_stop_events=("_matched", "sum"),
        matched_exact_events=("_exact", "sum"),
        _primary_events=("_primary", "sum"),
        service_dates_with_events=("service_date", "nunique"),
        trips_with_stop_events=("_trip", "nunique"),
        events_time_period_from_observed_time=("_observed_time", "sum"),
        uncalibrated_modeled_boardings=("base_boardings_per_event", "sum"),
        uncalibrated_modeled_alightings=("base_alightings_per_event", "sum"),
        _ambiguous_events=("_ambiguous", "sum"),
    )
    qa = qa.reset_index()

    # NTD groups in the modeled months for routes the events or signup know.
    months = set(ev["month"].dropna())
    routes = set(ev["route"].dropna()) | set(signup.rows["route"])
    ntd_in = ntd[ntd["month"].isin(months) & ntd["route"].isin(routes)]
    qa = qa.merge(ntd_in, on=GROUP_KEYS, how="outer")
    for column in (
        "observed_stop_events",
        "matched_stop_events",
        "matched_exact_events",
        "_primary_events",
        "service_dates_with_events",
        "trips_with_stop_events",
        "events_time_period_from_observed_time",
        "uncalibrated_modeled_boardings",
        "uncalibrated_modeled_alightings",
        "_ambiguous_events",
    ):
        qa[column] = qa[column].fillna(0)
    qa["ntd_rows"] = qa["ntd_rows"].fillna(0).astype(int)
    qa["ntd_incomplete"] = qa["ntd_incomplete"].astype("boolean").fillna(False).astype(bool)
    qa["unmatched_stop_events"] = qa["observed_stop_events"] - qa["matched_stop_events"]
    qa["matched_fallback_events"] = qa["matched_stop_events"] - qa["matched_exact_events"]
    qa["pct_matched"] = _pct(qa["matched_stop_events"], qa["observed_stop_events"])
    qa["pct_ntd_service_days_observed"] = _pct(
        qa["service_dates_with_events"], qa["ntd_service_days"]
    )

    performed = trips.dropna(subset=["service_date"]).assign(
        _trip=trips["service_date"].dt.strftime("%Y-%m-%d")
        + "|"
        + trips["trip_id_performed"].astype(str)
    )
    trip_counts = (
        performed.groupby(GROUP_KEYS, dropna=False)["_trip"]
        .nunique()
        .rename("trips_performed_in_service")
        .reset_index()
    )
    qa = qa.merge(trip_counts, on=GROUP_KEYS, how="left")
    qa["pct_trips_with_stop_events"] = _pct(
        qa["trips_with_stop_events"], qa["trips_performed_in_service"]
    )

    # Signup coverage: the exact strata each group's matched events stand on.
    covered = []
    for level, keys in levels:
        hit = ev.loc[ev["model_match_level"] == level, ["month", *keys]].drop_duplicates()
        if not hit.empty:
            covered.append(
                signup.strata[[*STRATUM_KEYS, "_b", "_d"]].merge(hit, on=keys).assign(_level=level)
            )
    if covered:
        cov = pd.concat(covered, ignore_index=True)
        at_observed = (
            cov.drop_duplicates(["month", *STRATUM_KEYS])
            .groupby(GROUP_KEYS)["_b"]
            .sum()
            .rename("signup_daily_boardings_at_observed_strata")
        )
        primary_d = (
            cov.loc[cov["_level"] == primary]
            .drop_duplicates(["month", *STRATUM_KEYS])
            .groupby(GROUP_KEYS)["_d"]
            .sum()
            .rename("_primary_stop_events")
        )
        qa = qa.merge(at_observed.reset_index(), on=GROUP_KEYS, how="left")
        qa = qa.merge(primary_d.reset_index(), on=GROUP_KEYS, how="left")
    else:
        qa["signup_daily_boardings_at_observed_strata"] = np.nan
        qa["_primary_stop_events"] = np.nan
    qa = qa.merge(signup.totals, on=["route", "service_period"], how="left")
    qa["signup_daily_boardings_at_observed_strata"] = qa[
        "signup_daily_boardings_at_observed_strata"
    ].where(
        qa["signup_daily_boardings"].isna(),
        qa["signup_daily_boardings_at_observed_strata"].fillna(0),
    )
    qa["pct_signup_boardings_at_observed_strata"] = _pct(
        qa["signup_daily_boardings_at_observed_strata"], qa["signup_daily_boardings"]
    )
    qa["events_per_signup_stop_event"] = qa["_primary_events"] / (
        qa["service_dates_with_events"] * qa["_primary_stop_events"]
    ).where(lambda s: s > 0)

    has_events = qa["observed_stop_events"] > 0
    ntd_total = qa["ntd_boardings"]
    reasons = _join_flags(
        qa,
        [
            ("ambiguous_route_mapping", qa["_ambiguous_events"] > 0),
            ("ntd_duplicate_rows", qa["ntd_rows"] > 1),
            ("ntd_total_missing", ntd_total.isna() & (qa["ntd_rows"] <= 1)),
            ("ntd_total_negative", ntd_total < 0),
            ("ntd_entry_incomplete", qa["ntd_incomplete"]),
            ("ntd_total_zero", ntd_total == 0),
            (
                "zero_modeled_denominator",
                (qa["uncalibrated_modeled_boardings"] <= 0) & (ntd_total > 0),
            ),
            (
                "low_service_day_coverage",
                qa["pct_ntd_service_days_observed"] < settings.min_service_day_coverage_pct,
            ),
            (
                "low_signup_boardings_coverage",
                qa["pct_signup_boardings_at_observed_strata"]
                < settings.min_signup_boardings_coverage_pct,
            ),
            ("low_matched_event_share", qa["pct_matched"] < settings.min_matched_event_pct),
        ],
    )
    qa["not_calibrated_reasons"] = reasons.where(has_events, "no_observed_events")
    calibrated = has_events & (reasons == "")
    qa["calibration_status"] = np.where(
        calibrated, STATUS_CALIBRATED, np.where(has_events, STATUS_NOT_CALIBRATED, STATUS_NO_EVENTS)
    )
    qa["calibration_factor"] = (ntd_total / qa["uncalibrated_modeled_boardings"]).where(calibrated)
    if settings.alighting_calibration == "same_factor":
        qa["alighting_calibration_factor"] = qa["calibration_factor"]
    else:
        alight_den = qa["uncalibrated_modeled_alightings"].where(
            qa["uncalibrated_modeled_alightings"] > 0
        )
        qa["alighting_calibration_factor"] = (ntd_total / alight_den).where(calibrated)
    qa["qa_flags"] = _join_flags(
        qa,
        [
            (
                "calibration_factor_low",
                qa["calibration_factor"] < settings.calibration_factor_warn_low,
            ),
            (
                "calibration_factor_high",
                qa["calibration_factor"] > settings.calibration_factor_warn_high,
            ),
            ("alighting_factor_undefined", calibrated & qa["alighting_calibration_factor"].isna()),
            (
                "more_service_dates_than_ntd_days",
                qa["service_dates_with_events"] > qa["ntd_service_days"],
            ),
            (
                "events_per_signup_stop_event_outside_band",
                (qa["events_per_signup_stop_event"] < settings.denominator_ratio_min)
                | (qa["events_per_signup_stop_event"] > settings.denominator_ratio_max),
            ),
            ("time_period_from_observed_time", qa["events_time_period_from_observed_time"] > 0),
        ],
    )
    return qa


def apply_calibration(
    events: pd.DataFrame, qa: pd.DataFrame, settings: ModelSettings
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Write calibrated values onto the events and the reconciliation onto the QA table."""
    factors = qa[
        [*GROUP_KEYS, "calibration_status", "calibration_factor", "alighting_calibration_factor"]
    ]
    out = events.merge(factors, on=GROUP_KEYS, how="left", validate="many_to_one")
    out["modeled_boardings"] = out["base_boardings_per_event"] * out["calibration_factor"]
    out["modeled_alightings"] = (
        out["base_alightings_per_event"] * out["alighting_calibration_factor"]
    )
    out["ridership_source"] = RIDERSHIP_SOURCE
    if settings.not_calibrated_groups == "signup_rates":
        use_rates = (out["calibration_status"] != STATUS_CALIBRATED) & out[
            "base_boardings_per_event"
        ].notna()
        out.loc[use_rates, "modeled_boardings"] = out.loc[use_rates, "base_boardings_per_event"]
        out.loc[use_rates, "modeled_alightings"] = out.loc[use_rates, "base_alightings_per_event"]
        out.loc[use_rates, "ridership_source"] = UNCALIBRATED_SOURCE
    out["ridership_is_observed"] = False

    sums = out.groupby(GROUP_KEYS, dropna=False).agg(
        calibrated_modeled_boardings=("modeled_boardings", lambda s: s.sum(min_count=1)),
        calibrated_modeled_alightings=("modeled_alightings", lambda s: s.sum(min_count=1)),
    )
    qa = qa.merge(sums.reset_index(), on=GROUP_KEYS, how="left")
    calibrated = qa["calibration_status"] == STATUS_CALIBRATED
    for column in ("calibrated_modeled_boardings", "calibrated_modeled_alightings"):
        qa[column] = qa[column].where(calibrated)
    qa["reconciliation_difference"] = qa["calibrated_modeled_boardings"] - qa["ntd_boardings"]
    qa["ridership_source"] = np.where(calibrated, RIDERSHIP_SOURCE, "")
    if settings.not_calibrated_groups == "signup_rates":
        qa.loc[~calibrated & (qa["uncalibrated_modeled_boardings"] > 0), "ridership_source"] = (
            UNCALIBRATED_SOURCE
        )
    return out, qa


# =============================================================================
# OUTPUT TABLES
# =============================================================================

QA_COLUMNS: List[str] = [
    "route",
    "month",
    "service_period",
    "calibration_status",
    "not_calibrated_reasons",
    "qa_flags",
    "observed_stop_events",
    "matched_stop_events",
    "pct_matched",
    "matched_exact_events",
    "matched_fallback_events",
    "unmatched_stop_events",
    "service_dates_with_events",
    "ntd_service_days",
    "pct_ntd_service_days_observed",
    "trips_performed_in_service",
    "trips_with_stop_events",
    "pct_trips_with_stop_events",
    "events_time_period_from_observed_time",
    "signup_daily_boardings",
    "signup_daily_boardings_at_observed_strata",
    "pct_signup_boardings_at_observed_strata",
    "signup_daily_stop_events",
    "events_per_signup_stop_event",
    "uncalibrated_modeled_boardings",
    "uncalibrated_modeled_alightings",
    "ntd_boardings",
    "calibration_factor",
    "alighting_calibration_factor",
    "calibrated_modeled_boardings",
    "calibrated_modeled_alightings",
    "reconciliation_difference",
    "ridership_source",
]


def event_table(events: pd.DataFrame, settings: ModelSettings) -> pd.DataFrame:
    """Return the event output columns, one row per observed stop event."""
    out = pd.DataFrame(index=events.index)
    out["service_date"] = events["service_date"].dt.strftime("%Y-%m-%d")
    out["month"] = events["month"]
    out["route"] = events["route"]
    out["route_id"] = events["route_id"]
    direction_name = settings.event_direction_field or "direction"
    out[direction_name] = events["_direction"]
    if settings.event_stop_field != settings.stop_key:
        out[settings.event_stop_field] = events["_stop_raw"]
    out[settings.stop_key] = events["_stop"]
    out["service_period"] = events["service_period"]
    out["service_period_basis"] = events["service_period_basis"]
    out["time_period"] = events["time_period"]
    out["time_period_basis"] = events["time_period_basis"]
    for column in EVENT_ID_COLUMNS:
        if column in events.columns and column not in out.columns:
            out[column] = events[column]
    out["scheduled_time"] = events["scheduled_time"]
    out["observed_time"] = events["observed_time"]
    if "schedule_relationship" in events.columns:
        out["visit_schedule_relationship"] = events["schedule_relationship"]
    for column in (
        "base_boardings_per_event",
        "base_alightings_per_event",
        "calibration_factor",
        "alighting_calibration_factor",
        "modeled_boardings",
        "modeled_alightings",
        "model_match_level",
        "unmatched_reason",
        "calibration_status",
        "ridership_source",
        "ridership_is_observed",
    ):
        out[column] = events[column]
    return out


def facility_table(
    rows: pd.DataFrame, service_periods: Sequence[str], stop_key: str
) -> pd.DataFrame:
    """Return signup average-day boardings and alightings by stop and service period.

    Sums every route, direction and time period at a stop. A stop with no rows
    for a service period the signup covers gets 0; a service period the signup
    does not cover at all stays blank.
    """
    stops = sorted(rows["_stop"].dropna().unique())
    out = pd.DataFrame({stop_key: stops})
    sums = rows.groupby(["_stop", "service_period"])[["_b", "_a"]].sum()
    present = set(rows["service_period"])
    for kind, column in (("boardings", "_b"), ("alightings", "_a")):
        for period in service_periods:
            slug = re.sub(r"[^0-9a-z]+", "_", period.casefold()).strip("_")
            name = f"average_{slug}_{kind}"
            if period in present:
                values = sums[column].xs(period, level="service_period")
                out[name] = out[stop_key].map(values).fillna(0.0)
            else:
                out[name] = np.nan
    routes = rows.groupby("_stop")["route"].agg(lambda s: " ".join(sorted(set(s))))
    out["signup_routes"] = out[stop_key].map(routes)
    out["source"] = FACILITY_SOURCE
    return out


# =============================================================================
# RUN
# =============================================================================


class ModelResults(NamedTuple):
    """Everything one run produces."""

    events: pd.DataFrame
    qa: pd.DataFrame
    unmatched: pd.DataFrame
    facilities: pd.DataFrame
    signup: SignupData
    notes: List[str]
    inputs: List[str]


def describe_input(label: str, path: Path, rows: int) -> str:
    """Describe a resolved input file for the run log."""
    try:
        stat = path.stat()
        stamp = dt.datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
        detail = f"{stat.st_size:,} bytes, modified {stamp}"
    except OSError:
        detail = "size unknown"
    return f"{label}: {path.resolve()} ({rows:,} rows; {detail})"


def run_model(settings: ModelSettings) -> ModelResults:
    """Read the inputs and build every output table.

    Raises:
        InputDataError: If an input is missing, unreadable or fails a check.
    """
    numbers = service_period_numbers(settings)
    service_periods = list(numbers)
    inputs: List[str] = []
    notes: List[str] = []

    stops = gtfs_routes = None
    if settings.gtfs_path is not None:
        if (
            settings.event_stop_field_holds != settings.stop_key
            or settings.signup_stop_field_holds != settings.stop_key
        ):
            stops = stop_lookup(
                read_gtfs_table(settings.gtfs_path, "stops.txt", ["stop_id", "stop_code"])
            )
        if settings.route_key != "route_id":
            gtfs_routes = read_gtfs_table(settings.gtfs_path, "routes.txt", ["route_id"])
            if settings.route_key == "route_short_name" and "route_short_name" not in gtfs_routes:
                raise InputDataError("GTFS routes.txt has no route_short_name column (ROUTE_KEY).")
        inputs.append(f"GTFS feed: {settings.gtfs_path.resolve()}")
    route_map: Dict[Tuple[str, str], str] = {}
    if settings.direction_crosswalk_path is not None:
        route_map = read_direction_crosswalk(settings.direction_crosswalk_path)
        inputs.append(f"Direction crosswalk: {settings.direction_crosswalk_path.resolve()}")

    signup_raw = load_signup(settings)
    for path, _ in signup_files(settings):
        rows = int((signup_raw["_source"] == path.name).sum())
        inputs.append(describe_input("Signup", path, rows))
    signup = prepare_signup(signup_raw, settings, service_periods, stops, route_map)
    notes.extend(signup.notes)

    ntd_raw = read_table(settings.ntd_monthly_long_path, "NTD monthly file")
    inputs.append(describe_input("NTD monthly long", settings.ntd_monthly_long_path, len(ntd_raw)))
    ntd = prepare_ntd(ntd_raw, settings, service_periods)

    visits = read_table(settings.stop_visits_path, "stop_visits")
    trips = read_table(settings.trips_performed_path, "trips_performed")
    inputs.append(describe_input("stop_visits", settings.stop_visits_path, len(visits)))
    inputs.append(describe_input("trips_performed", settings.trips_performed_path, len(trips)))
    reporting = set(signup.rows["route"]) | set(ntd["route"])
    events, kept_trips, event_notes = prepare_events(
        visits, trips, settings, numbers, stops, gtfs_routes, reporting
    )
    notes.extend(event_notes)
    for note in event_notes:
        logging.info("%s.", note)

    unknown_sp = sorted(set(events["service_period"].dropna()) - set(signup.rows["service_period"]))
    if unknown_sp:
        note = (
            "Event service periods with no signup rows (their events stay unmatched): "
            + ", ".join(unknown_sp)
        )
        logging.warning("%s.", note)
        notes.append(note)
    no_ntd = sorted(set(events["service_period"].dropna()) - set(ntd["service_period"].dropna()))
    if no_ntd:
        notes.append("Event service periods with no NTD rows: " + ", ".join(no_ntd))
    if settings.signup_direction_field:
        event_dirs = set(events["_dir"].dropna())
        signup_dirs = set(signup.rows["_dir"].dropna())
        if event_dirs and signup_dirs and not event_dirs & signup_dirs:
            logging.warning(
                "No signup direction (%s) equals an event direction (%s). Set "
                "DIRECTION_CROSSWALK or DIRECTION_CROSSWALK_PATH.",
                ", ".join(sorted(signup.rows["_direction"].dropna().unique())[:6]),
                ", ".join(sorted(events["_direction"].dropna().unique())[:6]),
            )

    matched = match_events(events, signup, settings)
    qa = build_qa(matched, kept_trips, signup, ntd, settings)
    matched, qa = apply_calibration(matched, qa, settings)
    qa = qa.sort_values(GROUP_KEYS, na_position="last", ignore_index=True)[QA_COLUMNS]
    table = event_table(matched, settings)
    unmatched = table.loc[table["model_match_level"] == MATCH_UNMATCHED].reset_index(drop=True)
    facilities = facility_table(signup.rows, service_periods, settings.stop_key)
    return ModelResults(table, qa, unmatched, facilities, signup, notes, inputs)


def check_denominator(qa: pd.DataFrame, settings: ModelSettings) -> List[str]:
    """Compare the median events_per_signup_stop_event with the configured band.

    Returns:
        Lines for the run log.

    Raises:
        InputDataError: If the median is outside the band and DENOMINATOR_CHECK
            is "error".
    """
    ratios = qa["events_per_signup_stop_event"].dropna()
    if ratios.empty:
        line = (
            "Denominator check: not possible (no group has events matched at the first "
            "level with a positive signup denominator)."
        )
        logging.warning("%s", line)
        return [line]
    median = float(ratios.median())
    line = (
        f"Denominator check: median events_per_signup_stop_event {median:.3f} over "
        f"{len(ratios)} group(s); band {settings.denominator_ratio_min}-"
        f"{settings.denominator_ratio_max} (field {settings.signup_event_denominator_field})."
    )
    if settings.denominator_ratio_min <= median <= settings.denominator_ratio_max:
        logging.info("%s", line)
        return [line]
    message = (
        f"{line} Observed stop events per service date do not resemble "
        f"{settings.signup_event_denominator_field}, so it is probably not the average number of "
        "stop events per day behind the signup boardings. Check what the field means "
        "(SIGNUP_EVENT_DENOMINATOR_FIELD), or set DENOMINATOR_CHECK = 'warn' once you have "
        "confirmed it."
    )
    if settings.denominator_check == "error":
        raise InputDataError(message)
    logging.warning("%s", message)
    return [message]


def summary_lines(results: ModelResults, settings: ModelSettings) -> List[str]:
    """Return build-summary lines for the run log."""
    events, qa = results.events, results.qa
    lines = [
        f"Observed stop events: {len(events):,}",
        "Events by model_match_level: "
        + ", ".join(f"{k} {v:,}" for k, v in events["model_match_level"].value_counts().items()),
    ]
    reasons = results.unmatched["unmatched_reason"].value_counts()
    if not reasons.empty:
        lines.append(
            "Unmatched events by reason: " + ", ".join(f"{k} {v:,}" for k, v in reasons.items())
        )
    basis = events["time_period_basis"].value_counts()
    lines.append("Time period basis: " + ", ".join(f"{k} {v:,}" for k, v in basis.items()))
    status = qa["calibration_status"].value_counts()
    lines.append("Calibration groups: " + ", ".join(f"{k} {v:,}" for k, v in status.items()))
    for reason, count in (
        qa["not_calibrated_reasons"]
        .str.split(";")
        .explode()
        .loc[lambda s: s != ""]
        .value_counts()
        .items()
    ):
        lines.append(f"  not calibrated because {reason}: {count:,} group(s)")
    flags = qa["qa_flags"].str.split(";").explode().loc[lambda s: s != ""].value_counts()
    for flag, count in flags.items():
        lines.append(f"  QA flag {flag}: {count:,} group(s)")
    calibrated = qa["calibration_status"] == STATUS_CALIBRATED
    if calibrated.any():
        worst = qa.loc[calibrated, "reconciliation_difference"].abs().max()
        lines.append(
            f"Calibrated groups reconcile to NTD within {worst:.6g} boardings "
            f"(NTD total {qa.loc[calibrated, 'ntd_boardings'].sum():,.0f})."
        )
    lines.append(f"Stops in {settings.stop_key} facility summary: {len(results.facilities):,}")
    return lines


def settings_lines(settings: ModelSettings) -> List[str]:
    """Return the settings used, one per line, for the run log."""
    lines = []
    for name, value in settings._asdict().items():
        if name == "periods":
            continue
        if isinstance(value, Path):
            value = value.expanduser().resolve()
        elif isinstance(value, (list, tuple)) and value and isinstance(value[0], dt.date):
            value = [d.isoformat() for d in value]
        lines.append(
            f"{name.upper()} = {value!r}"
            if not isinstance(value, Path)
            else f"{name.upper()} = {value}"
        )
    return lines


def write_run_log(
    log_path: Path, settings: ModelSettings, results: ModelResults, checks: List[str]
) -> bool:
    """Write the run-log sidecar into the output folder.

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
    rule = "-" * 72
    lines: List[str] = [
        "=" * 72,
        RUN_LOG_TITLE,
        "=" * 72,
        f"Run timestamp:    {dt.datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {log_path.parent}",
        f"Source script:    {source_display}",
        "",
        rule,
        "HOW TO READ THESE OUTPUTS",
        rule,
        *INTERPRETATION,
        "",
        rule,
        "RESOLVED INPUTS",
        rule,
        *results.inputs,
        "",
        rule,
        "SETTINGS USED",
        rule,
        *settings_lines(settings),
        "",
        rule,
        f"TIME PERIODS USED (from {settings.periods_source})",
        rule,
        *(format_period(p) for p in settings.periods),
        "",
        rule,
        "SIGNUP TIME PERIOD LABELS USED",
        rule,
        *(f"{label} -> {name}" for label, name in results.signup.time_period_map.items()),
        "",
        rule,
        "SIGNUP DIRECTION LABELS USED (route: signup label -> event direction)",
        rule,
        *(f"{route}: {label} -> {value}" for route, label, value in results.signup.direction_pairs),
        "",
        rule,
        "BUILD SUMMARY",
        rule,
        *summary_lines(results, settings),
        *checks,
        *results.notes,
        "",
        rule,
        "CONFIGURATION (verbatim from source)",
        rule,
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


def resolve_source_file() -> Optional[Path]:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


def write_outputs(results: ModelResults, settings: ModelSettings) -> List[Path]:
    """Write the four CSV outputs and return their paths.

    Raises:
        InputDataError: If an output would overwrite an input file.
    """
    out_dir = settings.output_dir
    paths = [
        out_dir / EVENTS_FILENAME,
        out_dir / QA_FILENAME,
        out_dir / UNMATCHED_FILENAME,
        out_dir / FACILITIES_FILENAME,
    ]
    inputs = {
        p.expanduser().resolve()
        for p in (
            settings.stop_visits_path,
            settings.trips_performed_path,
            settings.signup_path,
            settings.ntd_monthly_long_path,
            *(Path(p) for p in settings.signup_paths_by_service_period.values()),
        )
    }
    clash = [p for p in paths if p.resolve() in inputs]
    if clash:
        raise InputDataError(
            f"An output would overwrite an input: {clash[0]}. Choose another OUTPUT_DIR."
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    tables = (results.events, results.qa, results.unmatched, results.facilities)
    for path, table in zip(paths, tables):
        table.to_csv(path, index=False)
        logging.info("Wrote %s (%d rows).", path, len(table))
    return paths


# =============================================================================
# COMMAND LINE
# =============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    """Mirror the main CONFIGURATION settings as command-line flags."""
    p = argparse.ArgumentParser(
        description="Model passenger activity at observed stop events (modeled, not observed).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    p.add_argument(
        "--stop-visits", default=STOP_VISITS_PATH, help="TIDES stop_visits CSV or Parquet."
    )
    p.add_argument(
        "--trips-performed",
        default=TRIPS_PERFORMED_PATH,
        help="TIDES trips_performed CSV or Parquet.",
    )
    p.add_argument("--signup", default=SIGNUP_PATH, help="Signup ridership CSV or Excel.")
    p.add_argument(
        "--signup-for",
        action="append",
        metavar="SERVICE_PERIOD=PATH",
        help="One signup file per service period; replaces SIGNUP_PATHS_BY_SERVICE_PERIOD.",
    )
    p.add_argument(
        "--ntd-monthly-long", default=NTD_MONTHLY_LONG_PATH, help="all_routes_monthly_long.csv."
    )
    p.add_argument("--gtfs-path", default=GTFS_PATH, help="GTFS folder or .zip ('' = none).")
    p.add_argument("--output-dir", default=OUTPUT_DIR, help="Folder for the outputs.")
    p.add_argument("--route-key", default=ROUTE_KEY, choices=ROUTE_KEYS)
    p.add_argument("--stop-key", default=STOP_KEY, choices=STOP_KEYS)
    p.add_argument("--event-stop-field-holds", default=EVENT_STOP_FIELD_HOLDS, choices=STOP_KEYS)
    p.add_argument("--signup-stop-field-holds", default=SIGNUP_STOP_FIELD_HOLDS, choices=STOP_KEYS)
    p.add_argument(
        "--denominator-field",
        default=SIGNUP_EVENT_DENOMINATOR_FIELD,
        help="Signup column of average-day stop events per stratum.",
    )
    p.add_argument(
        "--denominator-check", default=DENOMINATOR_CHECK, choices=DENOMINATOR_CHECK_MODES
    )
    p.add_argument("--time-periods-file", default=TIME_PERIODS_FILE, help="Time-periods .txt file.")
    p.add_argument(
        "--time-period",
        action="append",
        metavar="NAME=HH:MM-HH:MM",
        help="A time period; repeat for each. Replaces TIME_PERIODS and the file.",
    )
    p.add_argument("--holiday", action="append", metavar="YYYY-MM-DD", help="Replaces HOLIDAYS.")
    p.add_argument("--holidays-file", default=HOLIDAYS_FILE, help="holidays.txt-style file.")
    p.add_argument("--holiday-service-period", default=HOLIDAY_SERVICE_PERIOD)
    p.add_argument("--start-date", default=START_DATE, help="First service date, YYYY-MM-DD.")
    p.add_argument("--end-date", default=END_DATE, help="Last service date, YYYY-MM-DD.")
    p.add_argument(
        "--match-fallback",
        action="append",
        choices=FALLBACK_CHOICES,
        help="A matching fallback; repeat in order. Replaces MATCH_FALLBACKS.",
    )
    p.add_argument(
        "--duplicate-signup-strata", default=DUPLICATE_SIGNUP_STRATA, choices=DUPLICATE_MODES
    )
    p.add_argument(
        "--invalid-denominator-rows",
        default=INVALID_DENOMINATOR_ROWS,
        choices=INVALID_DENOMINATOR_MODES,
    )
    p.add_argument(
        "--alighting-calibration", default=ALIGHTING_CALIBRATION, choices=ALIGHTING_MODES
    )
    p.add_argument(
        "--not-calibrated-groups", default=NOT_CALIBRATED_GROUPS, choices=NOT_CALIBRATED_MODES
    )
    return p


def settings_from_args(
    args: argparse.Namespace, periods: Sequence[TimePeriod], periods_source: str
) -> ModelSettings:
    """Build the run settings from the parsed flags and the CONFIGURATION block.

    Raises:
        SettingsError: If a date or a --signup-for value is unusable.
    """
    holiday_values: List[str] = list(args.holiday) if args.holiday else list(HOLIDAYS)
    if args.holidays_file:
        holiday_values += read_holidays_file(Path(args.holidays_file).expanduser())
    holidays = parse_iso_dates(holiday_values, "HOLIDAYS / HOLIDAYS_FILE")
    by_period: Mapping[str, str] = SIGNUP_PATHS_BY_SERVICE_PERIOD
    if args.signup_for:
        pairs = {}
        for item in args.signup_for:
            name, sep, path = item.partition("=")
            if not sep or not name.strip() or not path.strip():
                raise SettingsError(f"--signup-for {item!r} is not SERVICE_PERIOD=PATH.")
            pairs[name.strip()] = path.strip()
        by_period = pairs
    gtfs = str(args.gtfs_path or "").strip()
    crosswalk = DIRECTION_CROSSWALK_PATH.strip()
    # Every setting is read from the module here, at call time, so a constant
    # changed after import (in a notebook, say) takes effect.
    return ModelSettings(
        stop_visits_path=Path(args.stop_visits).expanduser(),
        trips_performed_path=Path(args.trips_performed).expanduser(),
        signup_path=Path(args.signup).expanduser(),
        ntd_monthly_long_path=Path(args.ntd_monthly_long).expanduser(),
        output_dir=Path(args.output_dir).expanduser(),
        periods=periods,
        periods_source=periods_source,
        signup_paths_by_service_period=dict(by_period),
        signup_sheet=SIGNUP_SHEET,
        gtfs_path=Path(gtfs).expanduser() if gtfs else None,
        signup_route_field=SIGNUP_ROUTE_FIELD,
        signup_direction_field=SIGNUP_DIRECTION_FIELD,
        signup_stop_field=SIGNUP_STOP_FIELD,
        signup_time_period_field=SIGNUP_TIME_PERIOD_FIELD,
        signup_service_period_field=SIGNUP_SERVICE_PERIOD_FIELD,
        signup_boardings_field=SIGNUP_BOARDINGS_FIELD,
        signup_alightings_field=SIGNUP_ALIGHTINGS_FIELD,
        signup_event_denominator_field=args.denominator_field,
        duplicate_signup_strata=args.duplicate_signup_strata,
        invalid_denominator_rows=args.invalid_denominator_rows,
        denominator_ratio_min=DENOMINATOR_RATIO_MIN,
        denominator_ratio_max=DENOMINATOR_RATIO_MAX,
        denominator_check=args.denominator_check,
        route_key=args.route_key,
        stop_key=args.stop_key,
        event_stop_field=EVENT_STOP_FIELD,
        event_stop_field_holds=args.event_stop_field_holds,
        signup_stop_field_holds=args.signup_stop_field_holds,
        event_direction_field=EVENT_DIRECTION_FIELD,
        direction_crosswalk=dict(DIRECTION_CROSSWALK),
        direction_crosswalk_path=Path(crosswalk).expanduser() if crosswalk else None,
        signup_time_period_map=dict(SIGNUP_TIME_PERIOD_MAP),
        scheduled_time_fields=tuple(SCHEDULED_TIME_FIELDS),
        observed_time_fields=tuple(OBSERVED_TIME_FIELDS),
        service_period_days=dict(SERVICE_PERIOD_DAYS),
        event_service_period_field=EVENT_SERVICE_PERIOD_FIELD,
        holidays=holidays,
        holiday_service_period=args.holiday_service_period,
        excluded_visit_statuses=tuple(EXCLUDED_VISIT_STATUSES),
        start_date=parse_optional_date(args.start_date, "START_DATE"),
        end_date=parse_optional_date(args.end_date, "END_DATE"),
        ntd_route_field=NTD_ROUTE_FIELD,
        ntd_month_field=NTD_MONTH_FIELD,
        ntd_service_period_field=NTD_SERVICE_PERIOD_FIELD,
        ntd_boardings_field=NTD_BOARDINGS_FIELD,
        ntd_days_field=NTD_DAYS_FIELD,
        ntd_incomplete_field=NTD_INCOMPLETE_FIELD,
        match_fallbacks=(
            tuple(args.match_fallback) if args.match_fallback else tuple(MATCH_FALLBACKS)
        ),
        alighting_calibration=args.alighting_calibration,
        calibration_factor_warn_low=CALIBRATION_FACTOR_WARN_LOW,
        calibration_factor_warn_high=CALIBRATION_FACTOR_WARN_HIGH,
        min_service_day_coverage_pct=MIN_SERVICE_DAY_COVERAGE_PCT,
        min_signup_boardings_coverage_pct=MIN_SIGNUP_BOARDINGS_COVERAGE_PCT,
        min_matched_event_pct=MIN_MATCHED_EVENT_PCT,
        not_calibrated_groups=args.not_calibrated_groups,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Check the settings, model the stop events and write the outputs.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv`` (or nothing in
            a notebook).

    Returns:
        Process exit code: 0 on success, 1 on a runtime failure, 2 if a setting
        is unusable or an input path is still a placeholder.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    placeholders = [
        flag
        for flag, value in (
            ("--stop-visits", args.stop_visits),
            ("--trips-performed", args.trips_performed),
            ("--ntd-monthly-long", args.ntd_monthly_long),
            ("--output-dir", args.output_dir),
            (
                "--signup",
                None if (args.signup_for or SIGNUP_PATHS_BY_SERVICE_PERIOD) else args.signup,
            ),
        )
        if value is not None and str(value).strip() in PLACEHOLDER_PATHS
    ]
    if placeholders:
        logging.warning(
            "Input or output paths are still placeholders (%s). Update the CONFIGURATION "
            "section or pass those flags before running.",
            ", ".join(placeholders),
        )
        return 2
    try:
        periods, source = resolve_time_periods(
            args.time_period, args.time_periods_file, TIME_PERIODS
        )
        settings = settings_from_args(args, periods, source)
        check_settings(settings)
    except (TimePeriodError, SettingsError) as exc:
        logging.error("%s", exc)
        return 2

    for line in INTERPRETATION:
        logging.info("%s", line)
    try:
        results = run_model(settings)
        checks = check_denominator(results.qa, settings)
        write_outputs(results, settings)
    except InputDataError as exc:
        logging.error("%s", exc)
        return 1
    except OSError as exc:
        logging.error("Could not write the outputs: %s", exc)
        return 1

    for line in summary_lines(results, settings):
        logging.info("%s", line)
    log_path = settings.output_dir / RUN_LOG_FILENAME
    if not write_run_log(log_path, settings, results, checks) and REQUIRE_RUN_LOG:
        logging.error(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to suppress this "
            "error when a sidecar file is genuinely impossible."
        )
        return 1
    logging.info(
        "Script completed successfully. Modeled (not observed) stop-event ridership is in %s.",
        settings.output_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
