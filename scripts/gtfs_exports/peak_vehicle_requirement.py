"""Count the peak vehicle requirement (PVR) of a GTFS schedule, optionally with TODS.

The PVR is the most vehicles a schedule has out of the garage at one moment. For every
set of services that runs together on some date, the script rebuilds each vehicle block,
counts the vehicles out at every second of the service day, and reports the peak, when
it happens, and how it splits by route, by garage and by time period. Each day type
reports its typical schedule (the service set it runs most often) and its highest-PVR
schedule, such as school days with tripper buses.

A vehicle is out from pull-out to pull-in. With TODS 2.1 supplements these are the
scheduled pull-out and pull-in trips: their garage stops place each vehicle in a garage,
and a pull-in followed later by a pull-out returns the vehicle to the garage in between.
Without them a vehicle is out from its first trip's arrival at the first stop to its last
trip's departure from the last stop, plus the pull-out / pull-in allowances, and
GARAGE_RELEASE_GAP_MIN can return it to the garage during long gaps. Between trips a
vehicle counts toward its next trip's route; after its last trip, toward its last route.

Inputs
------
- GTFS_PATH: a GTFS feed (folder or ``.zip``) with ``block_id`` in trips.txt. Trips in
  frequencies.txt stop the run.
- TODS_PATH (optional): TODS 2.1 supplement files for that feed (folder or ``.zip``),
  for example from ``tsde_to_tods.py``.
- GARAGE_ASSIGNMENT_PATH (optional): a CSV of route_id (or route_short_name) and garage,
  for vehicles that have no TODS pull-out or pull-in.

Outputs
-------
- ``pvr_by_day_type.csv``: each day type's typical and highest-PVR schedule.
- ``pvr_by_service_set.csv``: PVR, peak windows, blocks and QA counts per service set.
- ``pvr_by_route.csv`` and ``pvr_by_garage.csv``: each route's and garage's own peak and
  its vehicles at the system peak.
- ``pvr_by_time_period.csv``: most vehicles out in each time period (system, garage, route).
- ``pvr_profile.csv``: most vehicles out in each PROFILE_BIN_MIN-minute bin.
- ``pvr_vehicles.csv``: every vehicle piece (pull-out to pull-in) and whether it is out
  at the system peak.
- ``peak_vehicle_requirement_runlog.txt``: run-log sidecar with the CONFIGURATION block.

Limitations
-----------
Each service day stands alone: vehicles still out after midnight from the day before are
not added to the next day's count. A trip without a block_id counts as its own vehicle.
The PVR excludes spare vehicles.

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass the matching CLI flags) and run
from a shell, ArcGIS Pro's Python window, or a Jupyter notebook.

See Also:
    - ``scheduled_service_hours.py``
    - ``tsde_to_tods.py``
    - ``trip_cut_savings.py``
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import logging
import os
import re
import sys
import zipfile
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

import numpy as np
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# GTFS feed (folder or .zip) with block_id in trips.txt, and its TODS 2.1
# supplement files (folder or .zip). Set TODS_PATH = None when you have no TODS.
GTFS_PATH: str = r"Path\To\Your\GTFS_Folder_or.zip"
TODS_PATH: Optional[str] = r"Path\To\Your\TODS_Folder_or.zip"
OUTPUT_DIR: str = r"Path\To\Your\Output_Folder"

# Dates to analyse, as YYYYMMDD or YYYY-MM-DD. A blank START_DATE / END_DATE uses
# the feed's first / last service date; narrow them when the feed holds two
# schedules, such as the current one and the next service change. A non-empty
# SERVICE_DATES list replaces the range with just those dates.
START_DATE: str = ""
END_DATE: str = ""
SERVICE_DATES: List[str] = []

# Dates labelled Holiday, plus the observed U.S. federal holidays when True.
HOLIDAY_DATES: List[str] = []
USE_FEDERAL_HOLIDAYS: bool = True

# Routes to count. ROUTE_TYPES keeps only these GTFS route_type codes (["3"] is
# bus only; empty keeps every type). ROUTES_TO_EXCLUDE takes route_id or
# route_short_name values.
ROUTE_TYPES: List[str] = []
ROUTES_TO_EXCLUDE: List[str] = []

# For a vehicle without a TODS pull-out (pull-in): minutes it is counted before
# its first trip (after its last trip) for the trip from (to) the garage.
PULL_OUT_ALLOWANCE_MIN: int = 0
PULL_IN_ALLOWANCE_MIN: int = 0

# Blocks without TODS pull-outs or pull-ins: a gap between trips of at least this
# many minutes returns the vehicle to the garage. None keeps it out until its
# last trip. Must be at least PULL_OUT_ALLOWANCE_MIN + PULL_IN_ALLOWANCE_MIN.
GARAGE_RELEASE_GAP_MIN: Optional[int] = None

# Optional CSV naming each route's garage, used for vehicles without a TODS
# pull-out or pull-in: a "garage" column plus "route_id" or "route_short_name".
# A vehicle takes the garage of its first trip's route.
GARAGE_ASSIGNMENT_PATH: Optional[str] = None

# Time periods for pvr_by_time_period.csv as (start, end) 24-hour HH:MM times that
# together cover the day exactly once; a period may wrap past midnight. A
# TIME_PERIODS_FILE (one "NAME = HH:MM - HH:MM" per line) replaces them.
TIME_PERIODS: Dict[str, Tuple[str, str]] = {
    "Early AM": ("04:00", "06:00"),
    "AM Peak": ("06:00", "09:00"),
    "Midday": ("09:00", "15:00"),
    "PM Peak": ("15:00", "18:00"),
    "Late PM": ("18:00", "22:00"),
    "Night": ("22:00", "04:00"),
}
TIME_PERIODS_FILE: Optional[str] = None

# Width of each pvr_profile.csv row in minutes. Each row holds the most vehicles
# out at any moment within it, so the profile's highest row equals the PVR.
PROFILE_BIN_MIN: int = 15

DAY_TYPE_FILENAME: str = "pvr_by_day_type.csv"
SERVICE_SET_FILENAME: str = "pvr_by_service_set.csv"
ROUTE_FILENAME: str = "pvr_by_route.csv"
GARAGE_FILENAME: str = "pvr_by_garage.csv"
TIME_PERIOD_FILENAME: str = "pvr_by_time_period.csv"
PROFILE_FILENAME: str = "pvr_profile.csv"
VEHICLE_FILENAME: str = "pvr_vehicles.csv"
RUN_LOG_FILENAME: str = "peak_vehicle_requirement_runlog.txt"

LOG_LEVEL: int = logging.INFO

# When True, a failed run-log write aborts the script so an output is never left
# without a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

DAY_TYPES: Tuple[str, ...] = ("Weekday", "Saturday", "Sunday", "Holiday")
WEEKDAY_LABELS: Tuple[str, ...] = ("Weekday",) * 5 + ("Saturday", "Sunday")
# TODS_trip_type -> movement category; any other non-blank type is "other_nonrevenue".
NONREVENUE_CATEGORIES: Dict[str, str] = {
    "pull-out": "pull_out",
    "pull-back": "pull_in",
    "pull-in": "pull_in",
    "deadhead": "deadhead",
}
UNASSIGNED_GARAGE: str = "(unassigned)"
NONREVENUE_ROUTE: str = "(nonrevenue)"
SYSTEM_LEVEL: str = "system"
_PLACEHOLDER_MARKERS: Tuple[str, ...] = ("path\\to\\", "path/to/")

MINUTES_PER_DAY: int = 24 * 60


class ConfigurationError(ValueError):
    """A setting is unusable; reported without a traceback with exit code 2."""


class TimePeriodError(ValueError):
    """Raised when the time periods are malformed or do not cover the day exactly once."""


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


class Settings(NamedTuple):
    """Resolved settings for one run (mirrors the CONFIGURATION block)."""

    gtfs_path: Path
    tods_path: Optional[Path]
    output_dir: Path
    start_date: Optional[dt.date]
    end_date: Optional[dt.date]
    service_dates: List[dt.date]
    holiday_dates: List[dt.date]
    use_federal_holidays: bool
    route_types: List[str]
    routes_to_exclude: List[str]
    pull_out_allowance_s: int
    pull_in_allowance_s: int
    release_gap_s: Optional[int]
    garage_assignment_path: Optional[Path]
    periods: List[TimePeriod]
    period_source: str
    profile_bin_min: int


# =============================================================================
# REUSABLE HELPERS (verbatim copies of utils/ canonical versions)
# =============================================================================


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


def apply_supplement(
    base: Optional[pd.DataFrame], supplement: Optional[pd.DataFrame], keys: Sequence[str]
) -> pd.DataFrame:
    """Apply one TODS supplement file to its GTFS table (TODS 2.1 evaluation rules).

    A row whose primary key matches the GTFS table deletes that row when
    ``TODS_delete`` is ``1`` and otherwise overwrites it with the row's
    non-empty values; a row with a new key is added whole.

    Args:
        base: The GTFS table (``None`` or empty if the feed lacks it).
        supplement: The ``*_supplement.txt`` table, or ``None``.
        keys: The GTFS file's primary-key columns.

    Returns:
        The supplemented table, all values as text.

    Raises:
        ValueError: If the supplement lacks a key column or both deletes and
            re-adds the same primary key.
    """
    base = pd.DataFrame(columns=list(keys)) if base is None else base.fillna("")
    if supplement is None or supplement.empty:
        return base.copy()
    supplement = supplement.fillna("")
    missing = [k for k in keys if k not in supplement.columns]
    if missing:
        raise ValueError(f"Supplement file is missing primary-key column(s): {missing}")
    rows: dict[tuple, dict[str, Any]] = {
        tuple(r[k] for k in keys): r for r in base.to_dict("records")
    }
    order = list(rows)
    deleted: set[tuple] = set()
    written: set[tuple] = set()
    for record in supplement.to_dict("records"):
        key = tuple(record[k] for k in keys)
        values = {c: v for c, v in record.items() if c != "TODS_delete"}
        if str(record.get("TODS_delete", "")).strip() == "1":
            if key in rows:
                deleted.add(key)
            else:
                logging.warning("TODS_delete for %s matches no GTFS row; ignored.", key)
            continue
        written.add(key)
        if key in rows:
            rows[key].update({c: v for c, v in values.items() if v != ""})
        else:
            rows[key] = values
            order.append(key)
    if deleted & written:
        raise ValueError(f"Supplement both deletes and re-adds key(s): {sorted(deleted & written)}")
    out = pd.DataFrame([rows[k] for k in order if k not in deleted])
    return out.reindex(columns=list(dict.fromkeys([*base.columns, *out.columns]))).fillna("")


def drop_trips_on_deleted_routes(
    trips: pd.DataFrame, routes_before: pd.DataFrame, routes_after: pd.DataFrame
) -> pd.DataFrame:
    """Drop trips whose route a TODS ``routes_supplement.txt`` deletes.

    TODS ignores trips that reference a deleted route unless they are
    reassigned, so pass *trips* after ``trips_supplement.txt`` has been
    applied: a trip moved to a surviving route keeps its new ``route_id`` and
    stays. Each dropped trip is counted in a warning.

    Args:
        trips: Trips table with a ``route_id`` column, already supplemented.
        routes_before: ``routes.txt`` before ``routes_supplement.txt``.
        routes_after: The same table after :func:`apply_supplement`.

    Returns:
        *trips* without the rows on deleted routes.
    """
    deleted = set(routes_before.get("route_id", pd.Series(dtype=str)).astype(str)) - set(
        routes_after.get("route_id", pd.Series(dtype=str)).astype(str)
    )
    if not deleted:
        return trips
    on_deleted = trips["route_id"].astype(str).isin(deleted)
    if on_deleted.any():
        logging.warning(
            "Ignoring %d trip(s) on route(s) deleted in routes_supplement.txt (%s); "
            "reassign them to another route in trips_supplement.txt to keep them.",
            int(on_deleted.sum()),
            ", ".join(sorted(deleted)),
        )
    return trips.loc[~on_deleted]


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


def service_ids_active_on(
    active_dates: Mapping[str, set[dt.date]],
    target_date: dt.date,
) -> set[str]:
    """Return the service_ids operating on *target_date*.

    Args:
        active_dates: Output of :func:`expand_service_active_dates`.
        target_date: The calendar date to query.

    Returns:
        Set of service_id strings active on that date (possibly empty).
    """
    return {sid for sid, dates in active_dates.items() if target_date in dates}


def federal_holidays_observed(year: int) -> set[dt.date]:
    """Return the observed dates of the U.S. federal holidays of *year*.

    Covers the eleven holidays of 5 U.S.C. 6103: New Year's Day, Birthday of
    Martin Luther King Jr. (3rd Monday of January), Washington's Birthday
    (3rd Monday of February), Memorial Day (last Monday of May), Juneteenth
    (June 19, from its 2021 establishment onward), Independence Day, Labor
    Day (1st Monday of September), Columbus Day (2nd Monday of October),
    Veterans Day, Thanksgiving (4th Thursday of November), and Christmas.

    Fixed-date holidays falling on a Saturday are observed on the preceding
    Friday and those falling on a Sunday on the following Monday, so an
    observed date can land in the *previous* calendar year (e.g. New Year's
    Day 2022 was observed on 2021-12-31). Callers classifying a span of dates
    should therefore union this set over ``range(first_year, last_year + 2)``.

    Args:
        year: Calendar year whose holidays are computed.

    Returns:
        The observed dates of *year*'s federal holidays.
    """

    def nth_weekday(month: int, weekday: int, n: int) -> dt.date:
        first = dt.date(year, month, 1)
        offset = (weekday - first.weekday()) % 7
        return first + dt.timedelta(days=offset + 7 * (n - 1))

    def last_monday(month: int) -> dt.date:
        next_month = dt.date(year + (month == 12), month % 12 + 1, 1)
        last = next_month - dt.timedelta(days=1)
        return last - dt.timedelta(days=last.weekday())

    def observed(day: dt.date) -> dt.date:
        if day.weekday() == 5:  # Saturday -> preceding Friday
            return day - dt.timedelta(days=1)
        if day.weekday() == 6:  # Sunday -> following Monday
            return day + dt.timedelta(days=1)
        return day

    fixed = [
        dt.date(year, 1, 1),  # New Year's Day
        dt.date(year, 7, 4),  # Independence Day
        dt.date(year, 11, 11),  # Veterans Day
        dt.date(year, 12, 25),  # Christmas Day
    ]
    if year >= 2021:
        fixed.append(dt.date(year, 6, 19))  # Juneteenth
    floating = [
        nth_weekday(1, 0, 3),  # Birthday of Martin Luther King Jr.
        nth_weekday(2, 0, 3),  # Washington's Birthday
        last_monday(5),  # Memorial Day
        nth_weekday(9, 0, 1),  # Labor Day
        nth_weekday(10, 0, 2),  # Columbus Day
        nth_weekday(11, 3, 4),  # Thanksgiving Day
    ]
    return {observed(day) for day in fixed} | set(floating)


def route_display_name(short_name: object, long_name: object, route_id: object) -> str:
    """Name a route for reports: its short name, else its long name, else its route_id.

    GTFS requires only one of route_short_name and route_long_name, so either
    may be blank; route_id, which is always present, identifies the route.
    """
    for value in (short_name, long_name, route_id):
        text = "" if value is None or pd.isna(value) else str(value).strip()
        if text:
            return text
    return ""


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
# LOADING GTFS AND TODS
# =============================================================================


def feed_members(path: Path) -> set[str]:
    """Return the file names present in a feed folder or ``.zip`` (basenames)."""
    if path.is_dir():
        return {p.name for p in path.iterdir() if p.is_file()}
    with zipfile.ZipFile(path) as archive:
        return {Path(name).name for name in archive.namelist() if not name.endswith("/")}


TODS_V1_TABLES = ("deadheads.txt", "deadhead_times.txt")


def reject_tods_v1(path: Path) -> None:
    """Stop when a TODS input holds TODS v1 deadhead tables.

    This script reads TODS 2.1 supplements (pull-outs, pull-ins and deadheads
    as ``trips_supplement.txt`` rows). A v1 folder would otherwise load without
    its pull-outs and pull-ins and report a plausible but wrong PVR.

    Raises:
        ValueError: If *path* contains ``deadheads.txt`` or ``deadhead_times.txt``.
    """
    found = sorted(set(TODS_V1_TABLES) & feed_members(path))
    if found:
        raise ValueError(
            f"'{path}' contains TODS v1 deadhead tables ({', '.join(found)}). This script "
            "expects TODS 2.1 supplements (trips_supplement.txt, stop_times_supplement.txt); "
            "convert the files to TODS 2.1 first."
        )


def load_tables(path: Path, wanted: Sequence[str]) -> dict[str, pd.DataFrame]:
    """Load the files of *wanted* that exist in the feed, as all-text DataFrames.

    Raises:
        OSError: If *path* does not exist.
    """
    if not path.exists():
        raise OSError(f"The path '{path}' does not exist.")
    present = [name for name in wanted if name in feed_members(path)]
    if not present:
        return {}
    tables = load_gtfs_data(str(path), files=present)
    return {name: table.fillna("") for name, table in tables.items()}


def _seconds(value: object) -> Optional[int]:
    """Parse a GTFS ``H:MM:SS`` time into seconds; blank or malformed gives None."""
    parts = str(value).strip().split(":")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    h, m, s = (int(p) for p in parts)
    return h * 3600 + m * 60 + s


def _stop_seconds(rows: pd.DataFrame, prefer: str, pick: str) -> pd.Series:
    """Return each row's stop time in seconds, NaN when it has none.

    Args:
        rows: Stop-time rows with ``arrival_time`` and ``departure_time``.
        prefer: ``"arrival_time"`` or ``"departure_time"``: the time to use,
            falling back to the other when it is blank (with *pick* ``"prefer"``).
        pick: ``"prefer"``, or ``"min"`` / ``"max"`` for the earlier / later of the two.
    """
    times = pd.concat(
        [rows["arrival_time"].map(_seconds), rows["departure_time"].map(_seconds)],
        axis=1,
        keys=["arrival_time", "departure_time"],
    ).astype(float)
    if pick == "min":
        return times.min(axis=1)
    if pick == "max":
        return times.max(axis=1)
    other = "arrival_time" if prefer == "departure_time" else "departure_time"
    return times[prefer].fillna(times[other])


def build_movements(trips: pd.DataFrame, stop_times: pd.DataFrame) -> pd.DataFrame:
    """Return one row per trip: block, route, category, end stops and times (seconds).

    ``start`` / ``end`` are the scheduled trip times (first stop's departure to
    last stop's arrival); they order a block's trips and find overlaps and gaps.
    ``hold_start`` / ``hold_end`` widen them to the first stop's arrival and the
    last stop's departure: a vehicle waiting at its first stop is already out.

    Raises:
        ValueError: If a trip has no stop_times, no time at its first or last
            stop, or ends before it starts.
    """
    st = stop_times.loc[stop_times["trip_id"].isin(set(trips["trip_id"]))].copy()
    st["_seq"] = pd.to_numeric(st["stop_sequence"], errors="raise")
    st = st.sort_values(["trip_id", "_seq"])
    first = st.groupby("trip_id").first()
    last = st.groupby("trip_id").last()
    tods_type = trips["TODS_trip_type"] if "TODS_trip_type" in trips.columns else ""
    out = pd.DataFrame(
        {
            "trip_id": trips["trip_id"].astype(str),
            "service_id": trips["service_id"].astype(str),
            "block_id": trips["block_id"].astype(str) if "block_id" in trips.columns else "",
            "route_id": trips["route_id"].astype(str),
            "tods_trip_type": tods_type,
        }
    )
    out["block_id"] = out["block_id"].str.strip()
    out["tods_trip_type"] = out["tods_trip_type"].astype(str).str.strip()
    missing = sorted(set(out["trip_id"]) - set(first.index))
    if missing:
        raise ValueError(f"{len(missing)} trip(s) have no stop_times, e.g. {missing[:3]}.")
    out["first_stop"] = out["trip_id"].map(first["stop_id"])
    out["last_stop"] = out["trip_id"].map(last["stop_id"])
    out["start"] = out["trip_id"].map(_stop_seconds(first, "departure_time", "prefer"))
    out["end"] = out["trip_id"].map(_stop_seconds(last, "arrival_time", "prefer"))
    out["hold_start"] = out["trip_id"].map(_stop_seconds(first, "arrival_time", "min"))
    out["hold_end"] = out["trip_id"].map(_stop_seconds(last, "departure_time", "max"))
    bad = out.loc[out["start"].isna() | out["end"].isna(), "trip_id"].tolist()
    if bad:
        raise ValueError(f"{len(bad)} trip(s) lack a first/last stop time, e.g. {bad[:3]}.")
    backwards = out.loc[out["end"] < out["start"], "trip_id"].tolist()
    if backwards:
        raise ValueError(
            f"{len(backwards)} trip(s) end before they start, e.g. {backwards[:3]}. GTFS writes "
            "times after midnight as 24:00:00 and later; fix the stop times and rerun."
        )
    for column in ("start", "end", "hold_start", "hold_end"):
        out[column] = out[column].astype(int)
    out["category"] = [
        "revenue" if not t else NONREVENUE_CATEGORIES.get(t.lower(), "other_nonrevenue")
        for t in out["tods_trip_type"]
    ]
    return out.reset_index(drop=True)


class Feed(NamedTuple):
    """Supplemented movements, calendar, routes and stop names of one feed."""

    movements: pd.DataFrame
    active_dates: Dict[str, set]
    routes: pd.DataFrame
    stop_names: Dict[str, str]
    tods_supplied: bool


def load_feed(gtfs_path: Path, tods_path: Optional[Path]) -> Feed:
    """Load GTFS (and TODS), apply the TODS 2.1 supplements and time every trip.

    Raises:
        OSError: If an input path is missing.
        ValueError: If required GTFS tables are missing or inconsistent, the
            feed has frequency-based trips, the TODS input holds TODS v1
            deadhead tables, or the supplements leave no trips.
    """
    gtfs = load_tables(
        gtfs_path,
        (
            "trips.txt",
            "stop_times.txt",
            "stops.txt",
            "routes.txt",
            "calendar.txt",
            "calendar_dates.txt",
            "frequencies.txt",
        ),
    )
    for name in ("trips", "stop_times", "routes"):
        if name not in gtfs:
            raise ValueError(f"GTFS feed '{gtfs_path}' has no {name}.txt.")
    frequencies = gtfs.get("frequencies")
    if frequencies is not None and not frequencies.empty:
        # Each frequencies.txt row repeats a template trip; counting the template
        # once would undercount vehicles, so stop rather than guess.
        ids = sorted(set(frequencies.get("trip_id", pd.Series(dtype=str))))
        listed = ", ".join(ids[:5]) + (", ..." if len(ids) > 5 else "")
        raise ValueError(
            f"GTFS feed '{gtfs_path}' has frequency-based trips ({listed}) in frequencies.txt, "
            "which this script does not expand. Expand them into individually scheduled trips "
            "with block_ids in trips.txt and stop_times.txt, then rerun."
        )
    tods: dict[str, pd.DataFrame] = {}
    if tods_path is not None:
        tods = load_tables(
            tods_path,
            (
                "trips_supplement.txt",
                "stop_times_supplement.txt",
                "stops_supplement.txt",
                "routes_supplement.txt",
                "calendar_supplement.txt",
                "calendar_dates_supplement.txt",
            ),
        )
        reject_tods_v1(tods_path)
        if not tods:
            raise ValueError(f"No TODS supplement files found in '{tods_path}'.")
    trips = apply_supplement(gtfs["trips"], tods.get("trips_supplement"), ["trip_id"])
    routes = apply_supplement(gtfs["routes"], tods.get("routes_supplement"), ["route_id"])
    trips = drop_trips_on_deleted_routes(trips, gtfs["routes"], routes)
    if trips.empty:
        raise ValueError("The feed has no trips (after applying any TODS supplements).")
    stop_times = apply_supplement(
        gtfs["stop_times"], tods.get("stop_times_supplement"), ["trip_id", "stop_sequence"]
    )
    stops = apply_supplement(gtfs.get("stops"), tods.get("stops_supplement"), ["stop_id"])
    calendar = apply_supplement(
        gtfs.get("calendar"), tods.get("calendar_supplement"), ["service_id"]
    )
    calendar_dates = apply_supplement(
        gtfs.get("calendar_dates"), tods.get("calendar_dates_supplement"), ["service_id", "date"]
    )
    if calendar.empty and calendar_dates.empty:
        raise ValueError(f"GTFS feed '{gtfs_path}' has no calendar.txt or calendar_dates.txt.")
    active = expand_service_active_dates(
        calendar if not calendar.empty else None,
        calendar_dates if not calendar_dates.empty else None,
    )
    names = {
        str(r["stop_id"]): str(r.get("stop_name", "")).strip() for r in stops.to_dict("records")
    }
    return Feed(build_movements(trips, stop_times), active, routes, names, tods_path is not None)


def text_column(table: pd.DataFrame, column: str) -> pd.Series:
    """Return *column* as stripped text, or blanks when *table* lacks it."""
    if column not in table.columns:
        return pd.Series("", index=table.index, dtype=str)
    return table[column].astype(str).str.strip()


def filter_routes(
    movements: pd.DataFrame,
    routes: pd.DataFrame,
    route_types: Sequence[str],
    exclude: Sequence[str],
) -> pd.DataFrame:
    """Drop revenue trips of excluded routes, and every block left without revenue trips.

    Nonrevenue (TODS) movements are kept with their block whatever their route,
    since pull-outs and deadheads often sit on a placeholder route.

    Raises:
        ConfigurationError: If a ROUTE_TYPES or ROUTES_TO_EXCLUDE entry matches no route.
    """
    route_type = dict(zip(routes["route_id"], text_column(routes, "route_type")))
    short_name = dict(zip(routes["route_id"], text_column(routes, "route_short_name")))
    keep_types = {str(t).strip() for t in route_types if str(t).strip()}
    unknown_types = sorted(keep_types - set(route_type.values()))
    if unknown_types:
        raise ConfigurationError(f"ROUTE_TYPES {unknown_types} match no route in routes.txt.")
    excluded = {str(r).strip() for r in exclude if str(r).strip()}
    known = set(route_type) | set(short_name.values())
    unknown = sorted(excluded - known)
    if unknown:
        raise ConfigurationError(
            f"ROUTES_TO_EXCLUDE {unknown} match no route_id or route_short_name in routes.txt."
        )
    dropped_routes = {
        rid
        for rid in route_type
        if (keep_types and route_type[rid] not in keep_types)
        or rid in excluded
        or short_name[rid] in excluded
    }
    revenue = movements["category"] == "revenue"
    drop = revenue & movements["route_id"].isin(dropped_routes)
    if not drop.any():
        return movements
    kept = movements.loc[~drop]
    mixed = sorted(
        set(movements.loc[drop & (movements["block_id"] != ""), "block_id"])
        & set(kept.loc[kept["category"] == "revenue", "block_id"])
    )
    if mixed:
        logging.warning(
            "%d block(s) run both counted and excluded routes (e.g. %s); only their counted "
            "trips are kept, so check these blocks' vehicles.",
            len(mixed),
            ", ".join(mixed[:5]),
        )
    with_revenue = set(kept.loc[kept["category"] == "revenue", "block_id"])
    orphan = (kept["category"] != "revenue") & ~kept["block_id"].isin(with_revenue)
    logging.info(
        "Route filters left out %d revenue trip(s) on %d route(s) and %d nonrevenue "
        "movement(s) of blocks with no counted trips.",
        int(drop.sum()),
        len(dropped_routes & set(movements.loc[drop, "route_id"])),
        int(orphan.sum()),
    )
    return kept.loc[~orphan].reset_index(drop=True)


def load_garage_assignments(path: Path, routes: pd.DataFrame) -> Dict[str, str]:
    """Read GARAGE_ASSIGNMENT_PATH into route_id -> garage.

    Raises:
        OSError: If the file cannot be read.
        ConfigurationError: If it lacks the columns or names a route twice with
            different garages.
    """
    try:
        table = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except (OSError, UnicodeError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise OSError(f"Could not read GARAGE_ASSIGNMENT_PATH '{path}': {exc}") from exc
    table.columns = [str(c).strip() for c in table.columns]
    key = next((c for c in ("route_id", "route_short_name") if c in table.columns), None)
    if key is None or "garage" not in table.columns:
        raise ConfigurationError(
            f"GARAGE_ASSIGNMENT_PATH '{path}' needs a 'garage' column and a 'route_id' or "
            f"'route_short_name' column; it has {list(table.columns)}."
        )
    lookup: Dict[str, str] = {}
    for row in table.to_dict("records"):
        route, garage = str(row[key]).strip(), str(row["garage"]).strip()
        if not route or not garage:
            continue
        if lookup.get(route, garage) != garage:
            raise ConfigurationError(f"GARAGE_ASSIGNMENT_PATH lists {key} {route!r} twice.")
        lookup[route] = garage
    keys = dict(zip(routes["route_id"], text_column(routes, key)))
    by_route = {rid: lookup[name] for rid, name in keys.items() if name in lookup}
    unmatched = sorted(set(lookup) - set(keys.values()))
    if unmatched:
        logging.warning(
            "GARAGE_ASSIGNMENT_PATH lists %d route(s) not in the feed: %s",
            len(unmatched),
            ", ".join(unmatched[:10]),
        )
    logging.info("Garage assignments read for %d route(s) from %s.", len(by_route), path)
    return by_route


# =============================================================================
# SERVICE DAYS
# =============================================================================


def parse_date(value: str, setting: str) -> dt.date:
    """Parse a ``YYYYMMDD`` or ``YYYY-MM-DD`` date.

    Raises:
        ConfigurationError: If *value* is neither.
    """
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ConfigurationError(f"{setting}: {text!r} is not a YYYYMMDD or YYYY-MM-DD date.")


def service_calendar(
    active: Mapping[str, set],
    revenue_services: set[str],
    all_services: set[str],
    settings: Settings,
) -> pd.DataFrame:
    """Return one row per analysed date: its day type and the services running.

    Args:
        active: service_id -> active dates.
        revenue_services: service_ids with counted revenue trips.
        all_services: service_ids with any counted movement (revenue or TODS).
        settings: Resolved settings (dates and holidays).

    Returns:
        Columns ``date``, ``day_type`` and ``service_set`` (the running services
        joined by ``|``; blank when no revenue service runs).

    Raises:
        ConfigurationError: If the dates to analyse cannot be worked out.
    """
    if settings.service_dates:
        if settings.start_date or settings.end_date:
            logging.info("SERVICE_DATES is set, so START_DATE and END_DATE are ignored.")
        dates = sorted(set(settings.service_dates))
    else:
        feed_dates = [d for sid in revenue_services for d in active.get(sid, ())]
        if not feed_dates:
            raise ConfigurationError(
                "No service with counted trips has an active date in calendar.txt / "
                "calendar_dates.txt."
            )
        start = settings.start_date or min(feed_dates)
        end = settings.end_date or max(feed_dates)
        if end < start:
            first = "START_DATE" if settings.start_date else "the feed's first service date"
            last = "END_DATE" if settings.end_date else "the feed's last service date"
            raise ConfigurationError(f"{first} ({start}) is after {last} ({end}).")
        dates = [start + dt.timedelta(days=n) for n in range((end - start).days + 1)]
    holidays = set(settings.holiday_dates)
    if settings.use_federal_holidays:
        for year in range(dates[0].year, dates[-1].year + 1):
            holidays |= federal_holidays_observed(year)
    rows = []
    for day in dates:
        running = service_ids_active_on(active, day) & all_services
        has_revenue = bool(running & revenue_services)
        rows.append(
            {
                "date": day,
                "day_type": "Holiday" if day in holidays else WEEKDAY_LABELS[day.weekday()],
                "service_set": "|".join(sorted(running)) if has_revenue else "",
            }
        )
    days = pd.DataFrame(rows, columns=["date", "day_type", "service_set"])
    idle = int((days["service_set"] == "").sum())
    if idle:
        logging.info("%d of %d analysed date(s) run no counted service.", idle, len(days))
    if not (days["service_set"] != "").any():
        raise ConfigurationError(
            f"No counted service runs on any analysed date ({dates[0]} to {dates[-1]}); "
            "check START_DATE, END_DATE and SERVICE_DATES against the feed's calendar."
        )
    return days


def describe_day_types(dates: pd.DataFrame) -> str:
    """Describe the day types of *dates* as ``Weekday (61); Holiday (2)``."""
    counts = Counter(dates["day_type"])
    return "; ".join(f"{label} ({counts[label]})" for label in DAY_TYPES if counts[label])


def median_date(dates: Iterable[dt.date]) -> str:
    """Return the middle date of *dates* as ``YYYY-MM-DD`` (blank when empty)."""
    ordered = sorted(dates)
    return ordered[len(ordered) // 2].isoformat() if ordered else ""


# =============================================================================
# VEHICLE PIECES
# =============================================================================


class Piece(NamedTuple):
    """One vehicle's time out of the garage, from pull-out to pull-in (seconds)."""

    block_id: str
    first_trip_id: str
    vehicle: int
    piece: int
    start: int
    end: int
    start_basis: str
    end_basis: str
    garage_id: str
    garage_source: str
    segments: Tuple[Tuple[int, int, str], ...]
    routes: Tuple[str, ...]
    revenue_trips: int


def split_vehicles(legs: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Split one block's movements into the vehicles they need.

    A block normally needs one vehicle. When movements overlap in time (usually
    a block_id reused by more than one vehicle on the same date), each overlap
    needs another vehicle: a movement joins the vehicle that came free latest
    before it starts, or a new vehicle when none is free.

    Args:
        legs: The block's movements, sorted by start then end.

    Returns:
        One list of movements per vehicle, in time order.
    """
    vehicles: List[List[Dict[str, Any]]] = []
    for leg in legs:
        free = [v for v in vehicles if v[-1]["end"] <= leg["start"]]
        if free:
            max(free, key=lambda v: v[-1]["end"]).append(leg)
        else:
            vehicles.append([leg])
    return vehicles


def split_pieces(
    legs: List[Dict[str, Any]], uses_tods: bool, release_gap_s: Optional[int]
) -> List[List[Dict[str, Any]]]:
    """Split one vehicle's movements where it returns to the garage.

    With TODS pull movements, the vehicle is back in the garage after each
    pull-in and before each pull-out. Without them, a gap between movements of
    at least *release_gap_s* seconds returns it (never when that is None).

    Args:
        legs: One vehicle's movements in time order.
        uses_tods: Whether the block has any TODS pull-out or pull-in.
        release_gap_s: GARAGE_RELEASE_GAP_MIN in seconds, or None.

    Returns:
        The movements of each piece, in time order.
    """
    pieces: List[List[Dict[str, Any]]] = [[legs[0]]]
    for before, after in zip(legs, legs[1:]):
        if uses_tods:
            release = before["category"] == "pull_in" or after["category"] == "pull_out"
        else:
            gap = after["start"] - before["end"]
            release = release_gap_s is not None and gap >= release_gap_s
        if release:
            pieces.append([after])
        else:
            pieces[-1].append(after)
    return pieces


def route_segments(
    legs: List[Dict[str, Any]], start: int, end: int
) -> Tuple[Tuple[int, int, str], ...]:
    """Assign every second of a piece to a route.

    Pull-out, layover and deadhead time before a revenue trip belong to that
    trip's route; time after the last revenue trip belongs to the last route. A
    piece with no revenue trip belongs to NONREVENUE_ROUTE.
    """
    revenue = [leg for leg in legs if leg["category"] == "revenue"]
    if not revenue:
        return ((start, end, NONREVENUE_ROUTE),) if end > start else ()
    segments: List[Tuple[int, int, str]] = []
    boundary = start
    for leg in revenue:
        if leg["end"] > boundary:
            segments.append((boundary, leg["end"], leg["route_id"]))
            boundary = leg["end"]
    if end > boundary:
        segments.append((boundary, end, revenue[-1]["route_id"]))
    return tuple(segments)


def build_pieces(
    movements: pd.DataFrame,
    settings: Settings,
    garage_by_route: Mapping[str, str],
) -> Tuple[List[Piece], Dict[str, Any]]:
    """Rebuild every vehicle piece of one service set.

    Trips are grouped by block_id across the set's services, since GTFS defines a
    block by its block_id and the days its trips share. A trip without a
    block_id is its own block. Blocks without a revenue trip are left out.

    Args:
        movements: The counted movements of the services in one service set.
        settings: Resolved settings (allowances and release gap).
        garage_by_route: route_id -> garage from GARAGE_ASSIGNMENT_PATH.

    Returns:
        The pieces, and QA counts: ``blocks``, ``revenue_trips``,
        ``trips_without_block``, ``blocks_with_tods``, ``multi_vehicle_blocks``
        (with their block_ids in ``multi_vehicle_block_ids``) and
        ``garage_conflicts`` (pieces pulling out of one garage and into another).
    """
    keyed = movements.assign(
        _block=movements["block_id"].where(
            movements["block_id"] != "", "trip:" + movements["trip_id"]
        )
    )
    pieces: List[Piece] = []
    qa: Counter[str] = Counter()
    multi: List[str] = []
    for block_key, group in keyed.groupby("_block", sort=True):
        legs = group.sort_values(["start", "end", "trip_id"]).to_dict("records")
        revenue_count = sum(1 for leg in legs if leg["category"] == "revenue")
        if not revenue_count:
            qa["blocks_without_revenue"] += 1
            continue
        block_id = "" if str(block_key).startswith("trip:") else str(block_key)
        qa["blocks"] += 1
        qa["revenue_trips"] += revenue_count
        qa["trips_without_block"] += 0 if block_id else 1
        uses_tods = any(leg["category"] in ("pull_out", "pull_in") for leg in legs)
        qa["blocks_with_tods"] += int(uses_tods)
        vehicles = split_vehicles(legs)
        if len(vehicles) > 1:
            multi.append(block_id)
        for vehicle_no, vehicle_legs in enumerate(vehicles, start=1):
            parts = split_pieces(vehicle_legs, uses_tods, settings.release_gap_s)
            for piece_no, part in enumerate(parts, start=1):
                piece = make_piece(
                    part, block_id, vehicle_no, piece_no, settings, garage_by_route, qa
                )
                pieces.append(piece)
    return pieces, {**qa, "multi_vehicle_blocks": len(multi), "multi_vehicle_block_ids": multi}


def make_piece(
    legs: List[Dict[str, Any]],
    block_id: str,
    vehicle: int,
    piece: int,
    settings: Settings,
    garage_by_route: Mapping[str, str],
    qa: Counter[str],
) -> Piece:
    """Build one :class:`Piece` from its movements, allowances and garage."""
    first, last = legs[0], legs[-1]
    pulls_out = first["category"] == "pull_out"
    pulls_in = last["category"] == "pull_in"
    start = first["hold_start"] - (0 if pulls_out else settings.pull_out_allowance_s)
    end = max(leg["hold_end"] for leg in legs) + (0 if pulls_in else settings.pull_in_allowance_s)
    revenue = [leg for leg in legs if leg["category"] == "revenue"]
    garage, source = "", ""
    if pulls_out:
        garage, source = str(first["first_stop"]), "TODS pull-out"
        if pulls_in and str(last["last_stop"]) != garage:
            qa["garage_conflicts"] += 1
    elif pulls_in:
        garage, source = str(last["last_stop"]), "TODS pull-in"
    elif revenue and revenue[0]["route_id"] in garage_by_route:
        garage, source = garage_by_route[revenue[0]["route_id"]], "assignment file"
    basis = "allowance" if settings.pull_out_allowance_s else "first trip"
    end_basis = "allowance" if settings.pull_in_allowance_s else "last trip"
    return Piece(
        block_id=block_id,
        first_trip_id=str(first["trip_id"]),
        vehicle=vehicle,
        piece=piece,
        start=int(start),
        end=int(end),
        start_basis="TODS pull-out" if pulls_out else basis,
        end_basis="TODS pull-in" if pulls_in else end_basis,
        garage_id=garage,
        garage_source=source,
        segments=route_segments(legs, int(start), int(end)),
        routes=tuple(dict.fromkeys(leg["route_id"] for leg in revenue)),
        revenue_trips=len(revenue),
    )


# =============================================================================
# COUNTING VEHICLES
# =============================================================================


def count_out(intervals: Iterable[Tuple[int, int]], base: int, length: int) -> np.ndarray:
    """Count the intervals covering each second ``base .. base + length - 1``.

    Intervals are half-open ``[start, end)``: a vehicle that pulls in at 08:00:00
    is not counted alongside one that pulls out at 08:00:00.
    """
    steps = np.zeros(length + 1, dtype=np.int32)
    for start, end in intervals:
        if end > start:
            steps[start - base] += 1
            steps[end - base] -= 1
    return np.cumsum(steps[:length])


def peak_windows(counts: np.ndarray, base: int, value: int) -> List[Tuple[int, int]]:
    """Return the ``[start, end)`` stretches (seconds) where *counts* equals *value*."""
    if value <= 0:
        return []
    at = np.concatenate(([0], (counts == value).astype(np.int8), [0]))
    edges = np.diff(at)
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1)
    return [(base + int(s), base + int(e)) for s, e in zip(starts, ends)]


def format_clock(seconds: int) -> str:
    """Format service-day seconds as ``HH:MM`` (``HH:MM:SS`` off the minute).

    Hours run past 24 for service after midnight, as in GTFS; a time before the
    service day's midnight (an allowance before a 00:05 trip) starts with ``-``.
    """
    sign = "-" if seconds < 0 else ""
    total = abs(int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    tail = f":{secs:02d}" if secs else ""
    return f"{sign}{hours:02d}:{minutes:02d}{tail}"


def format_windows(windows: Sequence[Tuple[int, int]]) -> str:
    """Format peak windows as ``07:12-07:40; 16:05-16:30``."""
    return "; ".join(f"{format_clock(s)}-{format_clock(e)}" for s, e in windows)


def window_minutes(windows: Sequence[Tuple[int, int]]) -> float:
    """Total length of *windows* in minutes."""
    return round(sum(e - s for s, e in windows) / 60.0, 2)


def period_masks(
    base: int, length: int, periods: Sequence[TimePeriod]
) -> List[Tuple[str, np.ndarray]]:
    """Return each time period's name and which seconds ``base ..`` fall in it.

    Service-day times past 24:00 fall in the period of their clock time, so
    25:30 counts as 01:30.
    """
    minute = ((base + np.arange(length)) // 60) % MINUTES_PER_DAY
    names = period_lookup(periods)[minute]
    return [(p.name, names == p.name) for p in periods]


def period_maxima(counts: np.ndarray, masks: Sequence[Tuple[str, np.ndarray]]) -> Dict[str, int]:
    """Return the most vehicles out at any second of each time period."""
    return {name: int(counts[mask].max()) if mask.any() else 0 for name, mask in masks}


def binned_maxima(counts: np.ndarray, base: int, bin_min: int) -> Tuple[np.ndarray, np.ndarray]:
    """Return each bin's start (seconds) and the most vehicles out at any second in it."""
    width = bin_min * 60
    first = (base // width) * width
    lead = base - first
    padded = np.concatenate((np.zeros(lead, dtype=counts.dtype), counts))
    tail = (-len(padded)) % width
    padded = np.concatenate((padded, np.zeros(tail, dtype=counts.dtype)))
    maxima = padded.reshape(-1, width).max(axis=1)
    starts = first + width * np.arange(len(maxima))
    return starts, maxima


class SetResult(NamedTuple):
    """Everything counted for one service set."""

    summary: Dict[str, Any]
    routes: List[Dict[str, Any]]
    garages: List[Dict[str, Any]]
    periods: List[Dict[str, Any]]
    profile: pd.DataFrame
    vehicles: List[Dict[str, Any]]


def garage_label(garage_id: str, stop_names: Mapping[str, str]) -> str:
    """Name a garage: its stop_name when it is a stop, else the id as given."""
    if not garage_id:
        return UNASSIGNED_GARAGE
    name = stop_names.get(garage_id, "")
    return name or garage_id


def analyze_service_set(
    service_set: str,
    dates: pd.DataFrame,
    movements: pd.DataFrame,
    settings: Settings,
    garage_by_route: Mapping[str, str],
    route_names: Mapping[str, Tuple[str, str]],
    stop_names: Mapping[str, str],
) -> SetResult:
    """Count the vehicles out over one service set's day and summarize the peak.

    Args:
        service_set: The running service_ids joined by ``|``.
        dates: The analysed dates that run this set (``date``, ``day_type``).
        movements: Every counted movement of the feed.
        settings: Resolved settings.
        garage_by_route: route_id -> garage from GARAGE_ASSIGNMENT_PATH.
        route_names: route_id -> (route_short_name, display name).
        stop_names: stop_id -> stop_name (for TODS garage stops).

    Returns:
        The set's summary row and its route, garage, time-period, profile and
        vehicle rows.
    """
    members = service_set.split("|")
    pieces, qa = build_pieces(
        movements.loc[movements["service_id"].isin(members)], settings, garage_by_route
    )
    base = min(p.start for p in pieces)
    length = max(p.end for p in pieces) - base + 1
    system = count_out(((p.start, p.end) for p in pieces), base, length)
    pvr = int(system.max())
    windows = peak_windows(system, base, pvr)
    peak_at = windows[0][0] if windows else base
    label = describe_day_types(dates)
    context = {"service_ids": service_set, "day_types": label}

    masks = period_masks(base, length, settings.periods)
    starts, maxima = binned_maxima(system, base, settings.profile_bin_min)
    profile = pd.DataFrame(
        {
            "service_ids": service_set,
            "day_types": label,
            "bin_start": [format_clock(int(s)) for s in starts],
            "vehicles": maxima,
        }
    )
    period_rows = [
        {
            **context,
            "level": SYSTEM_LEVEL,
            "id": "",
            "name": "All vehicles",
            **period_maxima(system, masks),
        }
    ]

    # One route or garage at a time, so only one per-second array is held at once.
    garage_rows = []
    for garage in sorted({p.garage_id for p in pieces}):
        mine = [p for p in pieces if p.garage_id == garage]
        counts = count_out(((p.start, p.end) for p in mine), base, length)
        own_peak = int(counts.max())
        name = garage_label(garage, stop_names)
        garage_rows.append(
            {
                **context,
                "garage_id": garage,
                "garage_name": name,
                "garage_source": "; ".join(
                    sorted({p.garage_source for p in mine if p.garage_source})
                ),
                "peak_vehicles": own_peak,
                "peak_windows": format_windows(peak_windows(counts, base, own_peak)),
                "vehicles_at_system_peak": int(counts[peak_at - base]),
                "vehicle_pieces": len(mine),
                "blocks": len({p.block_id or p.first_trip_id for p in mine}),
            }
        )
        period_rows.append(
            {
                **context,
                "level": "garage",
                "id": garage,
                "name": name,
                **period_maxima(counts, masks),
            }
        )
        profile[f"garage: {name}"] = binned_maxima(counts, base, settings.profile_bin_min)[1]

    segments: Dict[str, List[Tuple[int, int]]] = {}
    blocks: Dict[str, set] = {}
    shared: Dict[str, set] = {}
    for p in pieces:
        for s, e, rid in p.segments:
            segments.setdefault(rid, []).append((s, e))
        for rid in p.routes:
            blocks.setdefault(rid, set()).add(p.block_id or p.first_trip_id)
            if len(p.routes) > 1:
                shared.setdefault(rid, set()).add(p.block_id or p.first_trip_id)
    in_set = movements.loc[
        movements["service_id"].isin(members) & (movements["category"] == "revenue")
    ]
    trip_counts = in_set["route_id"].value_counts().to_dict()
    route_rows = []
    route_period_rows = []
    for rid in sorted(segments):
        counts = count_out(segments[rid], base, length)
        own_peak = int(counts.max())
        short, name = route_names.get(rid, ("", rid))
        route_id = "" if rid == NONREVENUE_ROUTE else rid
        route_rows.append(
            {
                **context,
                "route_id": route_id,
                "route_short_name": short,
                "route_name": name,
                "peak_vehicles": own_peak,
                "peak_windows": format_windows(peak_windows(counts, base, own_peak)),
                "vehicles_at_system_peak": int(counts[peak_at - base]),
                "blocks": len(blocks.get(rid, ())),
                "interlined_blocks": len(shared.get(rid, ())),
                "revenue_trips": int(trip_counts.get(rid, 0)),
            }
        )
        route_period_rows.append(
            {
                **context,
                "level": "route",
                "id": route_id,
                "name": name,
                **period_maxima(counts, masks),
            }
        )
    period_rows.extend(route_period_rows)

    vehicle_rows = [
        {
            **context,
            "block_id": p.block_id,
            "first_trip_id": p.first_trip_id,
            "vehicle": p.vehicle,
            "piece": p.piece,
            "garage_id": p.garage_id,
            "garage_name": garage_label(p.garage_id, stop_names),
            "pull_out": format_clock(p.start),
            "pull_in": format_clock(p.end),
            "start_basis": p.start_basis,
            "end_basis": p.end_basis,
            "hours_out": round((p.end - p.start) / 3600.0, 2),
            "routes": "; ".join(route_names.get(r, ("", r))[1] for r in p.routes),
            "revenue_trips": p.revenue_trips,
            "out_at_system_peak": p.start <= peak_at < p.end,
        }
        for p in sorted(pieces, key=lambda p: (p.start, p.end, p.block_id, p.vehicle))
    ]

    dated = [d for d in dates["date"]]
    summary = {
        **context,
        "dates": len(dated),
        "first_date": min(dated).isoformat(),
        "last_date": max(dated).isoformat(),
        "example_date": median_date(dated),
        "pvr": pvr,
        "system_peak_time": format_clock(peak_at),
        "peak_windows": format_windows(windows),
        "peak_minutes": window_minutes(windows),
        "blocks": int(qa.get("blocks", 0)),
        "vehicle_pieces": len(pieces),
        "revenue_trips": int(qa.get("revenue_trips", 0)),
        "trips_without_block": int(qa.get("trips_without_block", 0)),
        "blocks_with_tods": int(qa.get("blocks_with_tods", 0)),
        "pieces_without_garage": sum(1 for p in pieces if not p.garage_id),
        "multi_vehicle_blocks": int(qa.get("multi_vehicle_blocks", 0)),
        "garage_conflicts": int(qa.get("garage_conflicts", 0)),
    }
    if qa.get("trips_without_block"):
        logging.warning(
            "%s: %d trip(s) have no block_id; each counts as its own vehicle.",
            service_set,
            qa["trips_without_block"],
        )
    if qa.get("multi_vehicle_blocks"):
        ids = qa["multi_vehicle_block_ids"]
        logging.warning(
            "%s: %d block(s) have trips that overlap in time, so each needs more than one "
            "vehicle (e.g. %s); usually a block_id reused by several vehicles on one date.",
            service_set,
            len(ids),
            ", ".join(ids[:5]),
        )
    if qa.get("garage_conflicts"):
        logging.warning(
            "%s: %d vehicle piece(s) pull out of one garage and into another; each is counted "
            "at its pull-out garage.",
            service_set,
            qa["garage_conflicts"],
        )
    return SetResult(summary, route_rows, garage_rows, period_rows, profile, vehicle_rows)


def day_type_table(services: pd.DataFrame, days: pd.DataFrame) -> pd.DataFrame:
    """Report each day type's typical and highest-PVR service set.

    A day type's schedules are the sets that run on more of its dates than on
    any other day type's, so a holiday that runs the weekday schedule does not
    make it a holiday schedule (when no set qualifies, every set run on that day
    type counts). Of these, the typical set runs on the most dates of that day
    type (ties: earliest first date); the highest has the largest PVR (ties:
    more dates).

    Args:
        services: The ``pvr_by_service_set`` table.
        days: Output of :func:`service_calendar`.

    Returns:
        One row per day type with service.
    """
    pvr = dict(zip(services["service_ids"], services["pvr"]))
    windows = dict(zip(services["service_ids"], services["peak_windows"]))
    served = days.loc[days["service_set"] != ""]
    totals = {s: Counter(g["day_type"]) for s, g in served.groupby("service_set")}
    rows = []
    for label in DAY_TYPES:
        sub = served.loc[served["day_type"] == label]
        if sub.empty:
            continue
        by_set = {s: list(g["date"]) for s, g in sub.groupby("service_set", sort=True)}
        mostly = {s: d for s, d in by_set.items() if totals[s][label] == max(totals[s].values())}
        if not mostly:
            logging.info(
                "%s dates run only schedules that run mostly on other day types: %s.",
                label,
                ", ".join(by_set),
            )
        candidates = mostly or by_set
        typical = max(candidates, key=lambda s: (len(by_set[s]), -min(by_set[s]).toordinal()))
        highest = max(candidates, key=lambda s: (pvr[s], len(by_set[s])))
        rows.append(
            {
                "day_type": label,
                "days_with_service": len(sub),
                "service_sets": len(candidates),
                "typical_service_ids": typical,
                "typical_days": len(by_set[typical]),
                "typical_example_date": median_date(by_set[typical]),
                "typical_pvr": int(pvr[typical]),
                "typical_peak_windows": windows[typical],
                "highest_service_ids": highest,
                "highest_days": len(by_set[highest]),
                "highest_example_date": median_date(by_set[highest]),
                "highest_pvr": int(pvr[highest]),
                "highest_peak_windows": windows[highest],
            }
        )
    return pd.DataFrame(rows)


# =============================================================================
# RUN LOG
# =============================================================================


def resolve_source_file() -> Optional[Path]:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


def write_run_log(output_dir: Path, summary_lines: List[str]) -> bool:
    """Write the verbatim config block plus a run summary into *output_dir*.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = output_dir / RUN_LOG_FILENAME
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
        "PEAK VEHICLE REQUIREMENT RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {output_dir}",
        f"Source script:    {source_display}",
        "",
        "-" * 72,
        "RUN SUMMARY",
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


def run(settings: Settings) -> Dict[str, pd.DataFrame]:
    """Count the PVR of every service set and write the CSVs and run log.

    Args:
        settings: Resolved settings.

    Returns:
        The ``day_type``, ``service_set``, ``route``, ``garage``,
        ``time_period``, ``profile`` and ``vehicle`` tables.

    Raises:
        ConfigurationError: If a setting does not fit the feed.
        RuntimeError: If the run log is required and could not be written.
        ValueError: If the feed cannot be used.
    """
    feed = load_feed(settings.gtfs_path, settings.tods_path)
    movements = filter_routes(
        feed.movements, feed.routes, settings.route_types, settings.routes_to_exclude
    )
    revenue_services = set(movements.loc[movements["category"] == "revenue", "service_id"])
    if not revenue_services:
        raise ConfigurationError("No revenue trips are left to count after the route filters.")
    garage_by_route: Dict[str, str] = {}
    if settings.garage_assignment_path is not None:
        garage_by_route = load_garage_assignments(settings.garage_assignment_path, feed.routes)
    days = service_calendar(
        feed.active_dates, revenue_services, set(movements["service_id"]), settings
    )
    route_names = {
        str(r["route_id"]): (
            str(r.get("route_short_name", "")).strip(),
            route_display_name(r.get("route_short_name"), r.get("route_long_name"), r["route_id"]),
        )
        for r in feed.routes.to_dict("records")
    }
    route_names[NONREVENUE_ROUTE] = ("", NONREVENUE_ROUTE)

    results = []
    for service_set, dates in days.loc[days["service_set"] != ""].groupby("service_set"):
        results.append(
            analyze_service_set(
                str(service_set),
                dates,
                movements,
                settings,
                garage_by_route,
                route_names,
                feed.stop_names,
            )
        )
    tables = {
        "service_set": pd.DataFrame([r.summary for r in results]),
        "route": pd.DataFrame([row for r in results for row in r.routes]),
        "garage": pd.DataFrame([row for r in results for row in r.garages]),
        "time_period": pd.DataFrame([row for r in results for row in r.periods]),
        "profile": pd.concat([r.profile for r in results], ignore_index=True),
        "vehicle": pd.DataFrame([row for r in results for row in r.vehicles]),
    }
    # A garage with no vehicles out under one service set has 0 there, not blank.
    garage_columns = [c for c in tables["profile"].columns if c.startswith("garage: ")]
    tables["profile"][garage_columns] = tables["profile"][garage_columns].fillna(0).astype(int)
    tables["day_type"] = day_type_table(tables["service_set"], days)
    if feed.tods_supplied:
        missing = int(tables["vehicle"]["start_basis"].ne("TODS pull-out").sum())
        if missing:
            logging.warning(
                "%d vehicle piece(s) have no TODS pull-out; they start at their first trip%s.",
                missing,
                " less PULL_OUT_ALLOWANCE_MIN" if settings.pull_out_allowance_s else "",
            )

    settings.output_dir.mkdir(parents=True, exist_ok=True)
    for key, filename in (
        ("day_type", DAY_TYPE_FILENAME),
        ("service_set", SERVICE_SET_FILENAME),
        ("route", ROUTE_FILENAME),
        ("garage", GARAGE_FILENAME),
        ("time_period", TIME_PERIOD_FILENAME),
        ("profile", PROFILE_FILENAME),
        ("vehicle", VEHICLE_FILENAME),
    ):
        tables[key].to_csv(settings.output_dir / filename, index=False)
        logging.info("Wrote %s", settings.output_dir / filename)

    summary = [
        f"GTFS input:        {settings.gtfs_path}",
        f"TODS input:        {settings.tods_path or '(none)'}",
        f"Garage file:       {settings.garage_assignment_path or '(none)'}",
        f"Dates analysed:    {days['date'].min()} to {days['date'].max()} ({len(days)})",
        f"Service dates:     {', '.join(map(str, settings.service_dates)) or '(range)'}",
        f"Holiday dates:     {', '.join(map(str, settings.holiday_dates)) or '(none)'}"
        f"{' + federal holidays' if settings.use_federal_holidays else ''}",
        f"Route types kept:  {', '.join(settings.route_types) or '(all)'}",
        f"Routes excluded:   {', '.join(settings.routes_to_exclude) or '(none)'}",
        f"Allowances (min):  pull-out {settings.pull_out_allowance_s // 60}, "
        f"pull-in {settings.pull_in_allowance_s // 60}",
        "Release gap (min): "
        + (str(settings.release_gap_s // 60) if settings.release_gap_s is not None else "(none)"),
        f"Profile bin (min): {settings.profile_bin_min}",
        f"Service sets:      {len(tables['service_set'])}",
        f"Time periods:      {settings.period_source}",
        *(f"  {format_period(p)}" for p in settings.periods),
    ]
    for row in tables["day_type"].to_dict("records"):
        summary.append(
            f"{row['day_type']:<9} typical PVR {row['typical_pvr']:>5} "
            f"({row['typical_peak_windows']}); highest {row['highest_pvr']:>5} "
            f"({row['highest_service_ids']})"
        )
    if not write_run_log(settings.output_dir, summary) and REQUIRE_RUN_LOG:
        raise RuntimeError(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to suppress this "
            "error when a sidecar file is genuinely impossible."
        )
    return tables


# =============================================================================
# CLI / MAIN
# =============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the command-line parser; every default is a CONFIGURATION constant."""
    p = argparse.ArgumentParser(
        description="Peak vehicle requirement (PVR) from GTFS blocks and optional TODS.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--gtfs", default=GTFS_PATH, help="GTFS folder or .zip.")
    p.add_argument("--tods", default=TODS_PATH, help="TODS 2.1 supplement folder or .zip.")
    p.add_argument("--no-tods", action="store_true", help="Ignore TODS (GTFS blocks only).")
    p.add_argument("--output-dir", default=OUTPUT_DIR, help="Folder for the outputs.")
    p.add_argument("--start-date", default=START_DATE, help="First date (YYYYMMDD).")
    p.add_argument("--end-date", default=END_DATE, help="Last date (YYYYMMDD).")
    p.add_argument(
        "--service-date",
        action="append",
        help="Analyse only this date (YYYYMMDD); repeat for several. Default: SERVICE_DATES.",
    )
    p.add_argument(
        "--holiday",
        action="append",
        help="Holiday date (YYYYMMDD); repeat for several. Default: HOLIDAY_DATES.",
    )
    p.add_argument(
        "--federal-holidays",
        action=argparse.BooleanOptionalAction,
        default=USE_FEDERAL_HOLIDAYS,
        help="Label the observed U.S. federal holidays as Holiday.",
    )
    p.add_argument(
        "--route-type",
        action="append",
        help="GTFS route_type to keep; repeat for several. Default: ROUTE_TYPES.",
    )
    p.add_argument(
        "--exclude-route",
        action="append",
        help="route_id or route_short_name to leave out; repeat. Default: ROUTES_TO_EXCLUDE.",
    )
    p.add_argument(
        "--pull-out-allowance",
        type=int,
        default=PULL_OUT_ALLOWANCE_MIN,
        help="Minutes before the first trip of a vehicle without a TODS pull-out.",
    )
    p.add_argument(
        "--pull-in-allowance",
        type=int,
        default=PULL_IN_ALLOWANCE_MIN,
        help="Minutes after the last trip of a vehicle without a TODS pull-in.",
    )
    p.add_argument(
        "--release-gap",
        type=int,
        default=GARAGE_RELEASE_GAP_MIN,
        help="Minutes between trips that return a vehicle without TODS to the garage.",
    )
    p.add_argument(
        "--garage-assignment",
        default=GARAGE_ASSIGNMENT_PATH,
        help="CSV of route_id (or route_short_name) and garage.",
    )
    p.add_argument(
        "--time-period",
        action="append",
        metavar="NAME=HH:MM-HH:MM",
        help="Time period; repeat to cover the day. Default: TIME_PERIODS.",
    )
    p.add_argument(
        "--time-periods-file",
        default=TIME_PERIODS_FILE,
        help="Text file of NAME = HH:MM - HH:MM lines.",
    )
    p.add_argument(
        "--profile-bin",
        type=int,
        default=PROFILE_BIN_MIN,
        help="Minutes per pvr_profile.csv row.",
    )
    return p


def is_placeholder_path(path: object) -> bool:
    """Return True if *path* still points at a default placeholder location."""
    text = str(path).lower()
    return any(marker in text for marker in _PLACEHOLDER_MARKERS)


def resolve_settings(args: argparse.Namespace) -> Settings:
    """Check the parsed arguments and turn them into :class:`Settings`.

    Raises:
        ConfigurationError: If a date, allowance, gap or bin setting is unusable.
        TimePeriodError: If the time periods do not cover the day exactly once.
    """
    for name, value in (
        ("PULL_OUT_ALLOWANCE_MIN", args.pull_out_allowance),
        ("PULL_IN_ALLOWANCE_MIN", args.pull_in_allowance),
    ):
        if value < 0:
            raise ConfigurationError(f"{name} must not be negative.")
    gap = args.release_gap
    if gap is not None and gap < args.pull_out_allowance + args.pull_in_allowance:
        raise ConfigurationError(
            "GARAGE_RELEASE_GAP_MIN must be at least PULL_OUT_ALLOWANCE_MIN + "
            "PULL_IN_ALLOWANCE_MIN, or a vehicle would be counted twice while it returns."
        )
    if gap is not None and gap <= 0:
        raise ConfigurationError("GARAGE_RELEASE_GAP_MIN must be positive, or None.")
    if args.profile_bin <= 0:
        raise ConfigurationError("PROFILE_BIN_MIN must be positive.")
    periods, source = resolve_time_periods(args.time_period, args.time_periods_file, TIME_PERIODS)
    tods = None if args.no_tods or not args.tods else args.tods
    service_dates = args.service_date if args.service_date else SERVICE_DATES
    holidays = args.holiday if args.holiday else HOLIDAY_DATES
    return Settings(
        gtfs_path=Path(args.gtfs).expanduser(),
        tods_path=Path(tods).expanduser() if tods else None,
        output_dir=Path(args.output_dir).expanduser(),
        start_date=parse_date(args.start_date, "START_DATE") if args.start_date else None,
        end_date=parse_date(args.end_date, "END_DATE") if args.end_date else None,
        service_dates=[parse_date(d, "SERVICE_DATES") for d in service_dates],
        holiday_dates=[parse_date(d, "HOLIDAY_DATES") for d in holidays],
        use_federal_holidays=args.federal_holidays,
        route_types=list(args.route_type if args.route_type else ROUTE_TYPES),
        routes_to_exclude=list(args.exclude_route if args.exclude_route else ROUTES_TO_EXCLUDE),
        pull_out_allowance_s=args.pull_out_allowance * 60,
        pull_in_allowance_s=args.pull_in_allowance * 60,
        release_gap_s=gap * 60 if gap is not None else None,
        garage_assignment_path=(
            Path(args.garage_assignment).expanduser() if args.garage_assignment else None
        ),
        periods=periods,
        period_source=source,
        profile_bin_min=args.profile_bin,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point. Validates placeholder paths before doing any work.

    Args:
        argv: Optional argument list; ``None`` reads ``sys.argv`` (or uses the
            CONFIGURATION constants inside a notebook).

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders or a setting is unusable.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    tods = None if args.no_tods or not args.tods else args.tods
    placeholders = [
        name
        for name, value in (
            ("GTFS_PATH", args.gtfs),
            ("TODS_PATH", tods),
            ("OUTPUT_DIR", args.output_dir),
            ("GARAGE_ASSIGNMENT_PATH", args.garage_assignment),
        )
        if value is not None and is_placeholder_path(value)
    ]
    if placeholders:
        logging.warning(
            "%s still placeholder(s). Update the CONFIGURATION section or pass --gtfs, "
            "--tods / --no-tods and --output-dir before running.",
            ", ".join(placeholders),
        )
        return 2
    try:
        settings = resolve_settings(args)
        tables = run(settings)
    except (ConfigurationError, TimePeriodError) as exc:
        logging.error("%s", exc)
        return 2
    except (OSError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile) as exc:
        logging.error("%s", exc)
        return 1
    for row in tables["day_type"].to_dict("records"):
        extra = (
            f"; highest {row['highest_pvr']} on {row['highest_service_ids']}"
            if row["highest_service_ids"] != row["typical_service_ids"]
            else ""
        )
        logging.info(
            "%s PVR: %d vehicles at %s (typical schedule %s, e.g. %s)%s.",
            row["day_type"],
            row["typical_pvr"],
            row["typical_peak_windows"],
            row["typical_service_ids"],
            row["typical_example_date"],
            extra,
        )
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
