"""Summarize NTD monthly ridership for every route and chart trends for selected routes.

Workbooks are found by scanning DATA_ROOT: each file's month and year come from its
name (full or 3-letter month, 4-digit year, in any order or separator). The run stops
rather than guess when two files name the same month, a workbook has several sheets
and WORKBOOK_SHEET is unset, a workbook lacks a required column, or its MTH_YR column
names another month. Files whose names give no month are skipped with a warning.

Blank, partly blank, zero and negative entries are flagged and left out of the route
summaries, the decline flags and the year-over-year (YoY) math. PROMPT_FOR_FIXES can
prompt for corrections to the ROUTES entries.

Inputs:
    - DATA_ROOT: monthly NTD workbooks with ROUTE_NAME, SERVICE_PERIOD, MTH_BOARD and
      DAYS. MTH_REV_HOURS, MTH_PASS_MILES, ASCH_TRIPS and REV_MILES fill the service
      and productivity columns when every workbook has them.
    - ROUTES_FILE and HOLIDAYS_FILE (optional): .txt lists, one entry per line.
    - SERVICE_CHANGES_CSV (optional): the service_changes.csv written by
      scripts/field_tools/gtfs_service_change_dates.py, marked on the route charts.

Outputs:
    Every route (OUTPUT_ROOT/):
    - DetailedAllPeriods_for_plotting.csv and MonthlySheets.xlsx: every workbook row,
      with derived columns and the row's flags in DATA_FLAGS.
    - RouteLevelSummary_{Combined,Weekday,Saturday,Sunday}.xlsx: one row per route.
    - outage_flags.csv: flagged entries, and months a route skipped between months
      it reported.
    - NegativeTrendFlags.txt: routes (and SYSTEMWIDE) whose latest month fell at least
      DECLINE_THRESHOLD_PCT below their trailing average.
    - <label>/ for each TIME_WINDOWS entry: that span's detailed CSV and summaries.
    Each route in ROUTES (OUTPUT_ROOT/route_<ROUTE>/):
    - monthly_long.csv, monthly_wide.csv, outage_flags.csv, yoy_percent_change.csv.
    - plots/monthly_totals.png, plots/daily_averages.png and
      plots/yoy_percent_change.png: one YoY panel per service period, with a rolling
      line and an optional systemwide comparison band.
    - OUTPUT_ROOT/_combined/: those route tables stacked across ROUTES.
    Plus ntd_route_trends_runlog.txt: the CONFIGURATION block, the workbooks read and
    skipped, and each month's service days.

Typical usage:
    Update the CONFIGURATION section and run from a shell, ArcGIS Pro's Python
    window, or a Jupyter notebook.

Notes:
    Service change markers are the dates gtfs_service_change_dates.py found in the GTFS
    calendars, when the weekly service pattern changes across the system. They are not
    confirmed changes to the plotted route. A lasting change shows in the YoY points
    for about 12 months, until both years compared fall after it. Corrections typed at
    the PROMPT_FOR_FIXES prompts reach the ROUTES folders and the systemwide line, not
    the all-route tables.
"""

from __future__ import annotations

import calendar
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final, NamedTuple

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.axes import Axes

# Sentinel markers used by extract_config_block / write_run_log to identify
# the configuration block within this file's source. Each string must appear
# exactly once in this file as a stand-alone comment line (other than these
# constant definitions themselves). Edit with care.
CONFIG_BEGIN_MARKER: str = "# === BEGIN CONFIG ==="
CONFIG_END_MARKER: str = "# === END CONFIG ==="

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

DATA_ROOT: Final[Path] = Path(r"Path\To\Your\Input_Folder")  # monthly workbooks
OUTPUT_ROOT: Final[Path] = Path(r"Path\To\Your\Output_Folder")

# Glob used to discover workbooks under DATA_ROOT (non-recursive). Switch to
# DATA_ROOT.rglob if the monthly files live in dated subfolders.
WORKBOOK_GLOB: Final[str] = "*.xlsx"

# Sheet to read in every workbook. None reads each workbook's only sheet, and the run
# stops at a workbook with more than one rather than guess which holds the data.
WORKBOOK_SHEET: Final[str | None] = None

# Requested overall date range (inclusive month starts), as "Mon-YYYY".
#
# Leave either bound BLANK ("") to make it dynamic: an empty START_MONTH starts
# at the earliest workbook on disk, an empty END_MONTH ends at the latest, and
# leaving both blank uses whatever is in DATA_ROOT with no clamping. Set a bound
# explicitly whenever you need control over the window (e.g. to flag a month
# whose workbook has not landed yet).
START_MONTH: Final[str] = ""
END_MONTH: Final[str] = ""

# Routes that get their own folder of monthly tables and charts (route_<ROUTE>/).
# Every route in the workbooks is in the all-route tables either way. ROUTES_FILE
# adds the routes in a .txt file, one per line ("#" starts a comment). Leave both
# empty to write no route folders.
ROUTES: Final[list[str]] = ["101", "202", "303"]
ROUTES_FILE: Final[str | None] = None  # e.g. r"C:\Data\trend_routes.txt"

# Service periods expected.
SERVICE_PERIODS: Final[list[str]] = ["Weekday", "Saturday", "Sunday"]

# Prompt users to manually override missing/zero values.
PROMPT_FOR_FIXES: Final[bool] = False

# -----------------------------------------------------------------------------
#  Percent-change ("trend") charts
# -----------------------------------------------------------------------------

# Export the per-route percent-change chart in addition to the totals/averages
# plots. The chart is a stack of small multiples, one panel per service period
# (Weekday / Saturday / Sunday), so routes that run only part of the week simply
# show fewer panels. Within each panel:
#   - points: raw month-over-same-month-last-year (YoY) % change
#   - line:   rolling mean of that YoY series (see ROLLING_WINDOW_MONTHS); it
#             starts equal to the first YoY point and smooths as data accrues
#   - optionally a dashed systemwide rolling line + shaded band for comparison
# All percent changes are computed on per-day averages (boardings / service
# days), which controls for differing service-day counts month to month. Months
# carrying any outage flag are excluded from the YoY math.
EXPORT_CHANGE_CHARTS: Final[bool] = True

# Trailing window (in months) over which the YoY series is averaged to draw the
# rolling line. MIN_ROLLING_MONTHS is the rolling mean's min_periods: with the
# default of 1 the window expands from a single month up to ROLLING_WINDOW_MONTHS
# as data accrues (raise it to suppress the noisy earliest points).
ROLLING_WINDOW_MONTHS: Final[int] = 12
MIN_ROLLING_MONTHS: Final[int] = 1

# Overlay a systemwide rolling YoY line (aggregated over EVERY route discovered
# on disk, not just ROUTES) as a point of comparison in each panel. Route entries
# the route flags would exclude (blank, partly blank, negative, or zero boardings
# on service days) are left out of the systemwide total too. The month is still
# drawn, but a warning names those routes, plus any route missing from a month
# between months where it reports that service period, since the total likely
# understates that month. A seasonal route's off-season months are reported this
# way too; add the route to SYSTEMWIDE_EXCLUDE_ROUTES_REGEX to silence them.
INCLUDE_SYSTEMWIDE_COMPARISON: Final[bool] = True

# Log an additional warning when the routes missing from a systemwide month
# carried at least this percent of that service period's systemwide boardings in
# the nearest months they reported. Missing routes carrying s% of boardings put
# that month's systemwide YoY about s points low and the same month a year later
# about s points high. Once the rolling window is full, each moves the rolling
# line about s / ROLLING_WINDOW_MONTHS points for the months after it (more while
# the window is still filling at the start of the data).
SYSTEMWIDE_MISSING_SHARE_WARN_PCT: Final[float] = 5.0

# Half-width, in percentage points, of the shaded band drawn around the
# systemwide rolling line. A route trending outside systemwide +/- this band is
# notably over/under-performing. Set to 0 to draw the line with no band.
SYSTEMWIDE_BAND_PCT: Final[float] = 10.0

# Routes whose normalised name matches this (case-insensitive) regex are dropped
# before the systemwide aggregation (the comparison line and the SYSTEMWIDE decline
# flags), guarding against subtotal / grand-total / non-fixed-route rows that would
# otherwise double-count. The route tables are unaffected. Set to "" to disable.
SYSTEMWIDE_EXCLUDE_ROUTES_REGEX: Final[str] = r"^(TOTAL|TOTALS|SYSTEM|SYSTEMWIDE|ALL|GRANDTOTAL)$"

# Weekday holidays to subtract from the WEEKDAY service-day count: in the weekday YoY
# math, and in the DAYS_EX_HOLIDAYS and DAILY_AVG_EX_HOLIDAYS columns the weekday
# route summaries gain. NTD counts a holiday weekday as an
# ordinary weekday service day even though ridership is atypically low, biasing
# the weekday average. Only the day count is adjusted: the holidays' own
# boardings stay in MTH_BOARD, so the result is the month's boardings per
# non-holiday weekday, which overstates a true holiday-free average by about
# (holiday boardings) / (non-holiday weekdays). Leave the list EMPTY unless
# MTH_BOARD already excludes holiday boardings. Year-over-year already cancels
# holidays that fall in the same month both years, so this mainly matters when a
# holiday's weekday count differs across years (a fixed-date holiday landing on a
# weekend one year, Election Day in even years, etc.). Only holidays falling on a
# weekday count; Saturday/Sunday panels are never adjusted. When used, populate
# it across EVERY year you load, e.g.:
#     datetime(2024, 1, 1),    # New Year's Day
#     datetime(2024, 7, 4),    # Independence Day
# HOLIDAYS_FILE adds the dates in a .txt file, one YYYY-MM-DD per line ("#" starts a
# comment), such as planning_settings_example/holidays.txt. A date in both counts once.
HOLIDAYS: Final[list[datetime]] = []
HOLIDAYS_FILE: Final[str | None] = None  # e.g. r"C:\Data\holidays.txt"

# -----------------------------------------------------------------------------
#  All-route summaries
# -----------------------------------------------------------------------------

# Spans to summarize in their own OUTPUT_ROOT/<label>/ folder, as label -> (first
# day, last day) in YYYY-MM-DD, covering whole months. Labels use letters, digits,
# "_" and "-", and may not start with "route_". Leave empty for no window folders.
TIME_WINDOWS: Final[Mapping[str, tuple[str, str]]] = {
    # "FY2025": ("2024-07-01", "2025-06-30"),
}

# NegativeTrendFlags.txt lists each route (and SYSTEMWIDE) whose latest month fell at
# least DECLINE_THRESHOLD_PCT below its mean over the DECLINE_BASELINE_MONTHS before,
# in weekday average boardings or boardings per revenue hour, trip or revenue mile.
# At least DECLINE_MIN_COVERAGE (a fraction) of the baseline months need data, and
# with DECLINE_REQUIRE_TWO_MONTHS the month before the latest must also be below it.
DECLINE_BASELINE_MONTHS: Final[int] = 12
DECLINE_MIN_COVERAGE: Final[float] = 0.75
DECLINE_THRESHOLD_PCT: Final[float] = 10.0
DECLINE_REQUIRE_TWO_MONTHS: Final[bool] = True

# Months to leave out of the decline flags, as "Mon-YYYY" -> "*" for every route or a
# list of routes (a detour, a strike, a fare-free month).
EXCLUDE_FROM_DECLINE_FLAGS: Final[Mapping[str, str | Sequence[str]]] = {
    # "Mar-2025": "*",
    # "Jun-2025": ["101", "202"],
}

# -----------------------------------------------------------------------------
#  Service change markers
# -----------------------------------------------------------------------------

# The service_changes.csv written by scripts/field_tools/gtfs_service_change_dates.py
# (that script's CHANGES_CSV_FILENAME). Run it on your GTFS feed archive first,
# then point this at its output to draw a dotted vertical line at each change
# date on every route's plots. Only the change_date column (YYYY-MM-DD) is read,
# and every date within the plotted months is drawn, so delete a row from the
# file to drop its marker. Leave as None to draw no markers.
SERVICE_CHANGES_CSV: Final[Path | None] = None  # e.g. Path(r"C:\Data\service_changes.csv")

# Logging level (INFO recommended; DEBUG if troubleshooting).
LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write aborts the script so the analyst is never
# left with an output directory that lacks a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

# Required columns for this simplified workflow.
REQUIRED_COLS: Final[list[str]] = ["ROUTE_NAME", "SERVICE_PERIOD", "MTH_BOARD", "DAYS"]
# Columns that fill the service and productivity columns of the all-route tables.
# A workbook without one leaves those columns blank for its month.
OPTIONAL_COLS: Final[list[str]] = ["MTH_REV_HOURS", "MTH_PASS_MILES", "ASCH_TRIPS", "REV_MILES"]

# Data-quality flags: the all-route outage_flags.csv shares the route tables' columns.
FLAGS_FILENAME: Final[str] = "outage_flags.csv"
FLAG_COLUMNS: Final[list[str]] = ["route", "period", "service_period", "flag", "mth_board", "days"]
# Flag for a route with no entry in a month between months it reported.
MISSING_FLAG: Final[str] = "missing_service_period"
# Column added to the detailed outputs: the row's entry flags, blank when clean.
DATA_FLAGS_COLUMN: Final[str] = "DATA_FLAGS"
# Flagged entries listed per flag in the log; the rest are counted.
MAX_LOGGED_ENTRIES: Final[int] = 10
# Folder names Windows reserves, refused as TIME_WINDOWS labels.
_RESERVED_NAMES: Final[frozenset[str]] = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10))}
    | {f"LPT{i}" for i in range(1, 10)}
)

# Month-token lookup (full names and 3-letter abbreviations -> month number),
# plus a regex that finds any of them as a whole word, longest-first.
_MONTH_LOOKUP: Final[dict[str, int]] = {
    name.lower(): num
    for num in range(1, 13)
    for name in (calendar.month_name[num], calendar.month_abbr[num])
}
_MONTH_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(" + "|".join(sorted(_MONTH_LOOKUP, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)
_YEAR_RE: Final[re.Pattern[str]] = re.compile(r"\b(20\d{2})\b")

PLOT_STYLE: Final[dict[str, Any]] = {
    "figsize": (10, 5),
    "marker": "o",
    "linestyle": "-",
    "grid": True,
    "rotation": 45,
    "dpi": 150,
    # Per-panel height for the stacked small-multiples change chart.
    "panel_height": 3.0,
}

# Per-service-period plot styling for the change chart (marker + line colour).
_SP_STYLE: Final[dict[str, dict[str, str]]] = {
    "Weekday": {"marker": "o", "color": "tab:blue"},
    "Saturday": {"marker": "s", "color": "tab:orange"},
    "Sunday": {"marker": "^", "color": "tab:green"},
}


class SettingsError(ValueError):
    """A CONFIGURATION value the run cannot use."""


class WorkbookError(ValueError):
    """A workbook the run would have to guess about to use."""


class WorkbookScan(NamedTuple):
    """Workbooks found under DATA_ROOT, and the files skipped for unparseable names."""

    workbooks: dict[str, Path]
    skipped: list[Path]


class TimeWindow(NamedTuple):
    """One TIME_WINDOWS entry: an inclusive span of whole months."""

    label: str
    start: datetime
    end: datetime


# =============================================================================
# HELPERS
# =============================================================================


def parse_month(value: str) -> datetime:
    """Parse 'Mon-YYYY' into a month-start datetime."""
    dt = datetime.strptime(value.strip(), "%b-%Y")
    return datetime(dt.year, dt.month, 1)


def format_month(dt: datetime) -> str:
    """Format a month-start datetime as 'Mon-YYYY'."""
    return dt.strftime("%b-%Y")


def month_range(start: datetime, end: datetime) -> list[datetime]:
    """Return inclusive list of month-start datetimes from start to end."""
    if start > end:
        return []
    months = pd.date_range(start=start, end=end, freq="MS").to_pydatetime().tolist()
    return [datetime(m.year, m.month, 1) for m in months]


def safe_float(value: Any) -> float | None:
    """Return float if value looks numeric; else None."""
    if pd.isna(value):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def normalise_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Upper-case, trim, and replace spaces with underscores in columns."""
    out = df.copy()
    out.columns = out.columns.astype(str).str.strip().str.upper().str.replace(" ", "_", regex=False)
    return out


def normalise_route(value: Any) -> str:
    """Normalize route values to a compact token (e.g., 610.0 -> '610')."""
    s = str(value).strip().upper().replace(" ", "")
    s = re.sub(r"\.0$", "", s)
    return s


def normalise_service_period(value: Any) -> str:
    """Normalize service period values to {Weekday, Saturday, Sunday} where possible."""
    s = str(value).strip().lower()
    mapping = {
        "weekday": "Weekday",
        "week day": "Weekday",
        "wkday": "Weekday",
        "wkdy": "Weekday",
        "sat": "Saturday",
        "saturday": "Saturday",
        "sun": "Sunday",
        "sunday": "Sunday",
    }
    return mapping.get(s, str(value).strip())


def parse_month_bound(value: str) -> datetime | None:
    """Parse a range bound, treating a blank string as "unbounded" (``None``).

    Lets START_MONTH / END_MONTH be left empty to mean "use whatever is on disk"
    on that side of the range. A non-blank value is parsed as ``Mon-YYYY``.
    """
    return parse_month(value) if value.strip() else None


def parse_filename_period(filename: str) -> str | None:
    """Extract a ``Mon-YYYY`` period key from a workbook filename.

    Looks for exactly one month token (full or 3-letter, any case) and exactly
    one 4-digit year anywhere in the name, in any order or separator. Returns
    ``None`` if either is missing or the name is ambiguous (multiple candidate
    months or years), so the caller can warn and skip rather than guess.

    Args:
        filename: The workbook's filename (extension is ignored).

    Returns:
        A ``Mon-YYYY`` key (e.g. ``"Jul-2024"``), or ``None``.
    """
    # Underscores are regex word characters, so a name like "MONTH_DECEMBER"
    # or "_2024" hides the token from \b boundaries. Collapse every run of
    # non-alphanumeric characters to a single space before matching.
    stem = re.sub(r"[^0-9A-Za-z]+", " ", Path(filename).stem)
    months = _MONTH_RE.findall(stem)
    years = _YEAR_RE.findall(stem)
    if len(months) != 1 or len(years) != 1:
        return None
    month_num = _MONTH_LOOKUP[months[0].lower()]
    return datetime(int(years[0]), month_num, 1).strftime("%b-%Y")


def discover_workbooks(data_root: Path) -> WorkbookScan:
    """Scan ``data_root`` and map each ``Mon-YYYY`` period to its workbook.

    Skips Excel lock files (``~$*``) and warns on filenames whose month/year cannot
    be parsed. Two files naming the same month stop the run, since either could be
    the revised one.

    Args:
        data_root: Folder to scan using :data:`WORKBOOK_GLOB`.

    Returns:
        The period key -> workbook path mapping, and the files skipped.

    Raises:
        WorkbookError: If two or more files name the same month.
    """
    claims: dict[str, list[Path]] = {}
    skipped: list[Path] = []
    for path in sorted(data_root.glob(WORKBOOK_GLOB)):
        if path.name.startswith("~$"):
            continue
        period = parse_filename_period(path.name)
        if period is None:
            logging.warning("Could not parse month/year from filename; skipping: %s", path.name)
            skipped.append(path)
            continue
        claims.setdefault(period, []).append(path)
    duplicates = {p: paths for p, paths in claims.items() if len(paths) > 1}
    if duplicates:
        listed = "; ".join(
            f"{p}: {', '.join(path.name for path in paths)}"
            for p, paths in sorted(duplicates.items(), key=lambda item: parse_month(item[0]))
        )
        raise WorkbookError(
            f"More than one workbook names the same month ({listed}). Move or rename all "
            f"but one per month in {data_root}."
        )
    return WorkbookScan({p: paths[0] for p, paths in claims.items()}, skipped)


def periods_in_range(
    workbooks: dict[str, Path],
    start: datetime | None,
    end: datetime | None,
) -> list[str]:
    """Return discovered period keys within ``[start, end]``, chronologically.

    A ``None`` bound is treated as open-ended on that side, so passing both as
    ``None`` returns every discovered period.
    """
    return sorted(
        (
            k
            for k in workbooks
            if (start is None or parse_month(k) >= start) and (end is None or parse_month(k) <= end)
        ),
        key=parse_month,
    )


# =============================================================================
# SETTINGS
# =============================================================================


def read_list_file(path_text: str | None, setting: str) -> list[str]:
    """Return the entries of a .txt list: one per line, ``#`` starts a comment.

    Blank lines are skipped. ``None`` or a blank path returns no entries.

    Raises:
        SettingsError: If the path is set but the file cannot be read. A missing
            list would change the results without saying so.
    """
    if not path_text or not str(path_text).strip():
        return []
    path = Path(str(path_text).strip())
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise SettingsError(f"{setting} '{path}' cannot be read: {exc}") from exc
    entries = [line.split("#", 1)[0].strip() for line in lines]
    entries = [entry for entry in entries if entry]
    logging.info(
        "Read %d entr%s from %s '%s'.",
        len(entries),
        "y" if len(entries) == 1 else "ies",
        setting,
        path,
    )
    return entries


def resolve_routes() -> list[str]:
    """ROUTES and the routes in ROUTES_FILE, normalised, in order, without repeats."""
    routes = (normalise_route(r) for r in [*ROUTES, *read_list_file(ROUTES_FILE, "ROUTES_FILE")])
    return list(dict.fromkeys(r for r in routes if r))


def parse_iso_date(value: str, context: str) -> datetime:
    """Parse a strict ``YYYY-MM-DD`` date, naming the setting on failure."""
    text = str(value).strip()
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError("not YYYY-MM-DD")
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise SettingsError(f"{context}: invalid date {text!r}; use YYYY-MM-DD.") from exc


def resolve_holidays() -> list[datetime]:
    """HOLIDAYS and the dates in HOLIDAYS_FILE, each once, oldest first."""
    from_file = [
        parse_iso_date(entry, f"HOLIDAYS_FILE '{HOLIDAYS_FILE}'")
        for entry in read_list_file(HOLIDAYS_FILE, "HOLIDAYS_FILE")
    ]
    days = {datetime(d.year, d.month, d.day) for d in [*HOLIDAYS, *from_file]}
    return sorted(days)


def parse_time_windows(windows: Mapping[str, tuple[str, str]]) -> list[TimeWindow]:
    """Validate TIME_WINDOWS: safe, distinct folder labels spanning whole months."""
    parsed: list[TimeWindow] = []
    seen: set[str] = set()
    for label, span in windows.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", label)
            or label.upper() in _RESERVED_NAMES
            or label.casefold().startswith("route_")
            or label.casefold() in seen
        ):
            raise SettingsError(
                f"TIME_WINDOWS: label {label!r} is not a safe folder name, is reserved, starts "
                "with 'route_', or repeats another label."
            )
        seen.add(label.casefold())
        try:
            start_text, end_text = span
        except (TypeError, ValueError) as exc:
            raise SettingsError(
                f"TIME_WINDOWS {label}: use (first day, last day), e.g. ('2024-07-01', "
                "'2025-06-30')."
            ) from exc
        start = parse_iso_date(start_text, f"TIME_WINDOWS {label}")
        end = parse_iso_date(end_text, f"TIME_WINDOWS {label}")
        if start > end:
            raise SettingsError(f"TIME_WINDOWS {label}: the first day is after the last.")
        if start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1]:
            raise SettingsError(
                f"TIME_WINDOWS {label}: use whole months (a month's first day to a month's "
                "last day)."
            )
        parsed.append(TimeWindow(label, start, end))
    return parsed


def parse_decline_exclusions(
    exclusions: Mapping[str, str | Sequence[str]],
) -> dict[str, str | frozenset[str]]:
    """Validate EXCLUDE_FROM_DECLINE_FLAGS: ``Mon-YYYY`` -> ``"*"`` or normalised routes."""
    parsed: dict[str, str | frozenset[str]] = {}
    for month, routes in exclusions.items():
        try:
            key = format_month(parse_month(month))
        except ValueError as exc:
            raise SettingsError(
                f"EXCLUDE_FROM_DECLINE_FLAGS: {month!r} is not a 'Mon-YYYY' month."
            ) from exc
        if isinstance(routes, str):
            if routes.strip() != "*":
                raise SettingsError(
                    f"EXCLUDE_FROM_DECLINE_FLAGS {month}: use '*' or a list of routes, e.g. "
                    "['101']."
                )
            parsed[key] = "*"
            continue
        normalised = frozenset(r for r in (normalise_route(x) for x in routes) if r)
        if not normalised:
            raise SettingsError(f"EXCLUDE_FROM_DECLINE_FLAGS {month}: list at least one route.")
        parsed[key] = normalised
    return parsed


def check_decline_settings() -> None:
    """Raise SettingsError when a DECLINE_* value is out of range."""
    if (
        DECLINE_BASELINE_MONTHS < 1
        or not 0 < DECLINE_MIN_COVERAGE <= 1
        or not 0 < DECLINE_THRESHOLD_PCT <= 100
    ):
        raise SettingsError(
            "Decline flags need DECLINE_BASELINE_MONTHS >= 1, 0 < DECLINE_MIN_COVERAGE <= 1 "
            "and 0 < DECLINE_THRESHOLD_PCT <= 100."
        )


# =============================================================================
# IO + TRANSFORM
# =============================================================================


def mth_yr_periods(values: pd.Series) -> tuple[set[str], list[str]]:
    """Read the months named in a workbook's MTH_YR column.

    A date cell gives its month; text gives a month when it holds one month name
    and one 4-digit year (e.g. ``"January 2024"``). Numeric dates such as
    ``"01/02/2024"`` are not read, since day and month order vary.

    Returns:
        The ``Mon-YYYY`` keys found, and the distinct values that named no month.
    """
    found: set[str] = set()
    unread: list[str] = []
    for value in values.dropna().unique():
        if isinstance(value, datetime):  # also pd.Timestamp
            found.add(format_month(value))
            continue
        text = str(value).strip()
        if not text:
            continue
        key = parse_filename_period(text)
        if key is None:
            unread.append(text)
        else:
            found.add(key)
    return found, unread


def read_month_workbook(period: str, path: Path) -> pd.DataFrame:
    """Read one month's workbook and return its normalized rows (unfiltered).

    Reads WORKBOOK_SHEET, or the workbook's only sheet when that is ``None``. Rows
    with a blank ROUTE_NAME are dropped with a warning. MTH_BOARD, DAYS and any
    :data:`OPTIONAL_COLS` present are converted to numbers.

    Raises:
        WorkbookError: If the file cannot be read, WORKBOOK_SHEET is ``None`` and it
            has more than one sheet, the named sheet is missing, a required column is
            missing, or its MTH_YR column names a month other than ``period``.
    """
    try:
        with pd.ExcelFile(path) as book:
            sheets = [str(s) for s in book.sheet_names]
            if WORKBOOK_SHEET is None and len(sheets) != 1:
                raise WorkbookError(
                    f"{path.name} has {len(sheets)} sheets ({', '.join(sheets)}); set "
                    "WORKBOOK_SHEET to the one with the ridership."
                )
            sheet = sheets[0] if WORKBOOK_SHEET is None else WORKBOOK_SHEET
            if sheet not in sheets:
                raise WorkbookError(
                    f"{path.name} has no sheet {sheet!r} (it has {', '.join(sheets)})."
                )
            df = book.parse(sheet)
    except WorkbookError:
        raise
    except Exception as exc:  # any read failure stops the run the same way
        raise WorkbookError(f"{path.name} ({period}) could not be read: {exc}") from exc

    df = normalise_columns(df)

    missing = [c for c in REQUIRED_COLS if c not in df.columns]
    if missing:
        raise WorkbookError(
            f"{path.name} ({period}) lacks required column(s): {', '.join(missing)}."
        )

    if "MTH_YR" in df.columns:
        named, unread = mth_yr_periods(df["MTH_YR"])
        if named - {period}:
            raise WorkbookError(
                f"{path.name}: its name says {period} but its MTH_YR column says "
                f"{', '.join(sorted(named, key=parse_month))}. Rename the file or check its "
                "contents."
            )
        if unread:
            logging.warning(
                "%s: MTH_YR value(s) %s name no month; the month check used the filename only.",
                path.name,
                ", ".join(repr(v) for v in unread[:3]),
            )

    blank_route = df["ROUTE_NAME"].isna() | df["ROUTE_NAME"].astype(str).str.strip().eq("")
    if blank_route.any():
        logging.warning(
            "%s: dropped %d row(s) with a blank ROUTE_NAME (totals or notes rows?).",
            path.name,
            int(blank_route.sum()),
        )
    out = df[~blank_route].copy()
    out["ROUTE_NAME"] = out["ROUTE_NAME"].apply(normalise_route)
    out["SERVICE_PERIOD"] = out["SERVICE_PERIOD"].apply(normalise_service_period)
    # Converted after normalise_columns so a "Mth Board" header is caught too;
    # text such as "1,234" becomes a number and anything unparseable is blank.
    for col in ("MTH_BOARD", "DAYS", *(c for c in OPTIONAL_COLS if c in out.columns)):
        out[col] = out[col].map(safe_float).astype(float)

    out["period"] = period
    out["period_dt"] = parse_month(period)
    return out


def load_raw(workbooks: dict[str, Path], periods: list[str]) -> pd.DataFrame:
    """Load all months in `periods`, filtered to configured service periods.

    Every route is retained (not just ROUTES) for the all-route tables and the
    systemwide comparison; the route subset is filtered downstream. Each of
    :data:`OPTIONAL_COLS` is always present, blank for the months whose workbook
    lacks it, after one warning per column naming those months.
    """
    frames: list[pd.DataFrame] = []
    sp_set = set(SERVICE_PERIODS)
    lacking: dict[str, list[str]] = {}

    for period in periods:
        path = workbooks.get(period)
        if path is None:
            continue
        df = read_month_workbook(period, path)
        if df.empty:
            continue
        for col in OPTIONAL_COLS:
            if col not in df.columns:
                lacking.setdefault(col, []).append(period)

        df = df[df["SERVICE_PERIOD"].isin(sp_set)].copy()

        frames.append(df)
        logging.info("Loaded %s: %d rows kept", period, len(df))

    for col, months in lacking.items():
        logging.warning(
            "%s is missing from %d workbook(s) (%s); the all-route columns built from it "
            "are blank for those months.",
            col,
            len(months),
            ", ".join(months[:6]) + (", ..." if len(months) > 6 else ""),
        )

    if not frames:
        return pd.DataFrame(columns=[*REQUIRED_COLS, *OPTIONAL_COLS, "period", "period_dt"])

    raw = pd.concat(frames, ignore_index=True)
    for col in OPTIONAL_COLS:
        if col not in raw.columns:
            raw[col] = float("nan")
    return raw


def load_service_change_dates(
    path: Path | None, first_month: datetime, last_month: datetime
) -> list[datetime]:
    """Read change dates from the service_changes.csv of gtfs_service_change_dates.py.

    Args:
        path: SERVICE_CHANGES_CSV, or ``None`` to draw no markers.
        first_month: First plotted month (month start).
        last_month: Last plotted month (month start); dates through the end of
            this month are kept.

    Returns:
        The distinct ``change_date`` values within the plotted months, oldest
        first. Empty, after a warning, when the file cannot be read or has no
        ``change_date`` column, so the plots are still drawn.
    """
    if path is None:
        return []
    try:
        changes = pd.read_csv(path, dtype=str)
    except (OSError, ValueError) as exc:
        logging.warning(
            "Could not read SERVICE_CHANGES_CSV '%s'; plots will have no service change "
            "markers: %s",
            path,
            exc,
        )
        return []
    if "change_date" not in changes.columns:
        logging.warning(
            "SERVICE_CHANGES_CSV '%s' has no change_date column; expected the "
            "service_changes.csv written by scripts/field_tools/gtfs_service_change_dates.py. "
            "Plots will have no service change markers.",
            path,
        )
        return []

    raw_dates = changes["change_date"].dropna().str.strip()
    dates = pd.to_datetime(raw_dates, format="%Y-%m-%d", errors="coerce")
    unparsed = raw_dates[dates.isna()]
    if not unparsed.empty:
        logging.warning(
            "Ignoring %d change_date value(s) in '%s' that are not YYYY-MM-DD: %s",
            len(unparsed),
            path,
            ", ".join(unparsed.head(5)),
        )
    window_end = pd.Timestamp(last_month) + pd.offsets.MonthBegin(1)
    in_window = dates[(dates >= pd.Timestamp(first_month)) & (dates < window_end)]
    kept = sorted({d.to_pydatetime() for d in in_window})
    logging.info(
        "Marking %d of %d service change date(s) from '%s' that fall within %s..%s.",
        len(kept),
        int(dates.notna().sum()),
        path,
        format_month(first_month),
        format_month(last_month),
    )
    return kept


def aggregate_entries(raw: pd.DataFrame) -> pd.DataFrame:
    """Sum raw rows to one entry per (route, period_dt, service_period).

    A workbook can hold several rows for one route and service period (e.g. one
    per schedule when a pick falls mid-month), so boardings and days are summed.
    ``min_count=1`` keeps an entry whose rows are all blank as NaN rather than
    0, and ``missing_value_rows`` counts the rows lacking MTH_BOARD or DAYS so a
    partly blank entry, whose sums understate the month, can be flagged.
    """
    keys = ["ROUTE_NAME", "period_dt", "SERVICE_PERIOD"]
    d = raw[keys].copy()
    d["mth_board"] = pd.to_numeric(raw["MTH_BOARD"], errors="coerce")
    d["days"] = pd.to_numeric(raw["DAYS"], errors="coerce")
    d["missing_value_rows"] = (d["mth_board"].isna() | d["days"].isna()).astype(int)
    grouped = d.groupby(keys)
    agg = pd.DataFrame(
        {
            "mth_board": grouped["mth_board"].sum(min_count=1),
            "days": grouped["days"].sum(min_count=1),
            "missing_value_rows": grouped["missing_value_rows"].sum(),
        }
    ).reset_index()
    return agg.rename(columns={"ROUTE_NAME": "route", "SERVICE_PERIOD": "service_period"})


def entry_flags(board: Any, days: Any, missing_value_rows: Any) -> list[str]:
    """Return the data-quality flags for one aggregated entry (empty if clean).

    Shared by :func:`flag_outages`, :func:`flag_entries` and the systemwide
    baseline, so the route tables, the all-route tables and the comparison line
    leave out the same entries.
    """
    has_board = not pd.isna(board)
    has_days = not pd.isna(days)
    if not has_board and not has_days:
        return ["missing_entry"]

    flags: list[str] = []
    partly_blank = not pd.isna(missing_value_rows) and missing_value_rows > 0
    if partly_blank or not has_board or not has_days:
        flags.append("incomplete_entry")
    if has_days and days == 0:
        flags.append("zero_days")
    if has_board and has_days and board == 0 and days > 0:
        flags.append("zero_ridership_nonzero_days")
    if has_board and board < 0:
        flags.append("negative_boardings")
    if has_days and days < 0:
        flags.append("negative_days")
    return flags


def aggregate_monthly_long(
    raw: pd.DataFrame,
    expected_months: list[datetime],
    routes: Sequence[str] | None = None,
) -> tuple[pd.DataFrame, set[tuple[str, datetime, str]]]:
    """Aggregate raw rows to monthly-long and reindex to a full grid.

    ``routes`` are the grid's routes; ``None`` uses ROUTES.

    Returns:
        monthly_long: one row per (route, period_dt, service_period)
        observed_keys: set of (route, period_dt, service_period) observed in raw aggregates
    """
    routes = list(ROUTES if routes is None else routes)
    if raw.empty:
        idx = pd.MultiIndex.from_product(
            [routes, expected_months, SERVICE_PERIODS],
            names=["route", "period_dt", "service_period"],
        )
        monthly_long = idx.to_frame(index=False)
        monthly_long["period"] = monthly_long["period_dt"].apply(format_month)
        monthly_long["mth_board"] = pd.NA
        monthly_long["days"] = pd.NA
        monthly_long["missing_value_rows"] = pd.NA
        monthly_long["daily_avg"] = pd.NA
        return monthly_long, set()

    agg = aggregate_entries(raw)

    observed_keys = set(
        (str(r), dt, str(sp))
        for r, dt, sp in zip(agg["route"], agg["period_dt"], agg["service_period"])
    )

    idx = pd.MultiIndex.from_product(
        [routes, expected_months, SERVICE_PERIODS],
        names=["route", "period_dt", "service_period"],
    )
    monthly_long = (
        agg.set_index(["route", "period_dt", "service_period"]).reindex(idx).reset_index()
    )
    monthly_long["missing_value_rows"] = monthly_long["missing_value_rows"].astype("Int64")
    monthly_long["period"] = monthly_long["period_dt"].apply(format_month)

    monthly_long["daily_avg"] = pd.NA
    has_days = pd.to_numeric(monthly_long["days"], errors="coerce") > 0
    monthly_long.loc[has_days, "daily_avg"] = pd.to_numeric(
        monthly_long.loc[has_days, "mth_board"], errors="coerce"
    ) / pd.to_numeric(monthly_long.loc[has_days, "days"], errors="coerce")

    return monthly_long, observed_keys


def flag_outages(
    monthly_long: pd.DataFrame,
    expected_months: list[datetime],
    observed_keys: set[tuple[str, datetime, str]],
    available_months: set[datetime],
) -> pd.DataFrame:
    """Flag missing/zero/suspicious values, and log warnings.

    Args:
        monthly_long: The reindexed monthly-long grid.
        expected_months: Every month-start in the requested range.
        observed_keys: (route, period_dt, service_period) tuples seen in the data.
        available_months: Month-starts for which a workbook was discovered on
            disk; an expected month not in this set is flagged as having no
            workbook.
    """
    flags: list[dict[str, Any]] = []

    expected_month_set = set(expected_months)

    # Expected months with no discovered workbook on disk.
    for m in sorted(expected_month_set):
        if m not in available_months:
            logging.warning("No workbook discovered for expected month: %s", format_month(m))

    # Row-level flags
    for _, r in monthly_long.iterrows():
        route = str(r["route"])
        period_dt = r["period_dt"]
        period = str(r["period"])
        sp = str(r["service_period"])

        key = (route, period_dt, sp)
        was_observed = key in observed_keys

        b_num = pd.to_numeric(r["mth_board"], errors="coerce")
        d_num = pd.to_numeric(r["days"], errors="coerce")

        if not was_observed:
            flags.append(
                {
                    "route": route,
                    "period": period,
                    "service_period": sp,
                    "flag": "missing_service_period",
                    "mth_board": pd.NA,
                    "days": pd.NA,
                }
            )
            continue

        for flag in entry_flags(b_num, d_num, r.get("missing_value_rows", 0)):
            flags.append(
                {
                    "route": route,
                    "period": period,
                    "service_period": sp,
                    "flag": flag,
                    "mth_board": b_num,
                    "days": d_num,
                }
            )

    if not flags:
        out = pd.DataFrame(
            columns=["route", "period", "service_period", "flag", "mth_board", "days"]
        )
    else:
        out = pd.DataFrame(flags).drop_duplicates(ignore_index=True)

    for _, f in out.iterrows():
        logging.warning(
            "Flag: route=%s period=%s service_period=%s flag=%s boards=%s days=%s",
            f["route"],
            f["period"],
            f["service_period"],
            f["flag"],
            f["mth_board"],
            f["days"],
        )

    return out


def apply_manual_fixes(
    monthly_long: pd.DataFrame, flags: pd.DataFrame
) -> tuple[pd.DataFrame, set[tuple[str, datetime, str]]]:
    """Prompt user to manually override missing/zero/negative values (if enabled).

    Returns:
        updated: monthly_long with the entered values applied.
        fixed_keys: (route, period_dt, service_period) entries the user changed
            that now have both boardings and days. Callers add these to the
            observed keys before re-flagging, so a filled-in missing entry is
            checked like any other rather than flagged missing again.
    """
    fixed_keys: set[tuple[str, datetime, str]] = set()
    if not PROMPT_FOR_FIXES or flags.empty:
        return monthly_long, fixed_keys

    updated = monthly_long.copy()
    stop = False

    def prompt_float(msg: str) -> float | None | str:
        raw = input(msg).strip()
        if raw.lower() == "q":
            return "q"
        if raw == "":
            return None
        try:
            return float(raw.replace(",", ""))
        except ValueError:
            logging.warning("Invalid numeric input %r; keeping existing value.", raw)
            return None

    # Flags that prompt for both values, and flags that prompt for boardings only.
    # An entry carrying several fixable flags is prompted once, for both values
    # if any of its flags calls for them.
    both_value_flags = {
        "missing_service_period",
        "missing_entry",
        "incomplete_entry",
        "negative_days",
    }
    board_only_flags = {"zero_ridership_nonzero_days", "negative_boardings"}
    fixable = flags[flags["flag"].isin(both_value_flags | board_only_flags)].copy()
    fixable["_both"] = fixable["flag"].isin(both_value_flags)
    fixable = fixable.sort_values(
        ["route", "period", "service_period", "_both", "flag"],
        ascending=[True, True, True, False, True],
    ).drop_duplicates(["route", "period", "service_period"])

    for _, f in fixable.iterrows():
        if stop:
            break

        route = str(f["route"])
        period = str(f["period"])
        sp = str(f["service_period"])
        flag = str(f["flag"])

        mask = (
            (updated["route"] == route)
            & (updated["period"] == period)
            & (updated["service_period"] == sp)
        )
        if mask.sum() != 1:
            logging.warning(
                "Fix skipped; could not uniquely locate row: %s %s %s", route, period, sp
            )
            continue

        cur_board = updated.loc[mask, "mth_board"].iloc[0]
        cur_days = updated.loc[mask, "days"].iloc[0]

        logging.warning("Interactive fix candidate: %s %s %s (%s)", route, period, sp, flag)

        b_in: float | None | str = None
        d_in: float | None | str = None
        if flag in both_value_flags:
            if flag in {"missing_service_period", "missing_entry"}:
                state, keep = "Missing", "skip"
            else:
                state, keep = f"{flag}: boards={cur_board} days={cur_days}", "keep"
            b_in = prompt_float(
                f"[{route} | {period} | {sp}] {state}. Enter MTH_BOARD (Enter={keep}, q=quit): "
            )
            if b_in == "q":
                stop = True
                break
            d_in = prompt_float(
                f"[{route} | {period} | {sp}] {state}. Enter DAYS (Enter={keep}, q=quit): "
            )
            if d_in == "q":
                stop = True
                break

            if b_in is not None:
                updated.loc[mask, "mth_board"] = b_in
            if d_in is not None:
                updated.loc[mask, "days"] = d_in

        else:
            b_in = prompt_float(
                f"[{route} | {period} | {sp}] boards={cur_board} days={cur_days}. Enter corrected "
                f"MTH_BOARD (Enter=keep {cur_board}, q=quit): "
            )
            if b_in == "q":
                stop = True
                break
            if b_in is not None:
                updated.loc[mask, "mth_board"] = b_in

        entered = b_in is not None or d_in is not None
        complete = not pd.isna(updated.loc[mask, "mth_board"].iloc[0]) and not pd.isna(
            updated.loc[mask, "days"].iloc[0]
        )
        if entered and complete:
            fixed_keys.add((route, updated.loc[mask, "period_dt"].iloc[0], sp))
            if "missing_value_rows" in updated.columns:
                updated.loc[mask, "missing_value_rows"] = 0

    # Recompute daily_avg after edits
    updated["daily_avg"] = pd.NA
    has_days = pd.to_numeric(updated["days"], errors="coerce") > 0
    updated.loc[has_days, "daily_avg"] = pd.to_numeric(
        updated.loc[has_days, "mth_board"], errors="coerce"
    ) / pd.to_numeric(updated.loc[has_days, "days"], errors="coerce")

    return updated, fixed_keys


def to_wide(monthly_long: pd.DataFrame) -> pd.DataFrame:
    """Pivot monthly-long into a single row per month with totals and averages."""
    base = monthly_long[
        ["route", "period_dt", "period", "service_period", "mth_board", "daily_avg"]
    ].copy()

    totals = base.pivot_table(
        index=["route", "period_dt", "period"],
        columns="service_period",
        values="mth_board",
        aggfunc="first",
    )
    avgs = base.pivot_table(
        index=["route", "period_dt", "period"],
        columns="service_period",
        values="daily_avg",
        aggfunc="first",
    )

    totals.columns = [f"{c.lower()}_total" for c in totals.columns]
    avgs.columns = [f"{c.lower()}_avg" for c in avgs.columns]

    # pivot_table drops a route-month whose values are all blank; reindex to the
    # full grid so a missing month stays as a NaN row and the plots show a gap
    # instead of drawing a line across it.
    grid = pd.MultiIndex.from_frame(base[["route", "period_dt", "period"]].drop_duplicates())
    out = pd.concat([totals, avgs], axis=1).reindex(grid).reset_index()
    out = out.sort_values(["route", "period_dt"], ignore_index=True)
    return out


# =============================================================================
# PERCENT-CHANGE ANALYTICS
# =============================================================================


def weekday_holiday_counts(holidays: list[datetime]) -> dict[str, int]:
    """Count weekday holidays per ``Mon-YYYY`` month.

    Holidays falling on a Saturday or Sunday are ignored, since the adjustment
    only applies to the weekday service-day denominator.
    """
    counts: dict[str, int] = {}
    for holiday in holidays:
        if holiday.weekday() >= 5:  # Saturday=5, Sunday=6
            continue
        period = holiday.strftime("%b-%Y")
        counts[period] = counts.get(period, 0) + 1
    return counts


def weekday_holiday_free_level(df_sp: pd.DataFrame, holiday_counts: dict[str, int]) -> pd.Series:
    """Weekday boardings per non-holiday weekday, indexed by ``period_dt``.

    ``df_sp`` is one route's Weekday rows (indexed by ``period_dt``). Boardings
    are divided by ``days - weekday_holidays_in_month`` instead of raw days.
    The holidays' own boardings stay in the numerator, so this overstates a
    true holiday-free average unless MTH_BOARD already excludes them. The
    result is NaN wherever the cleaned ``daily_avg`` is NaN (a missing or
    outage-flagged month) so the holiday adjustment never resurrects an excluded
    month, and wherever the holiday-free day count is non-positive.
    """
    board = pd.to_numeric(df_sp["mth_board"], errors="coerce")
    days = pd.to_numeric(df_sp["days"], errors="coerce")
    holidays = df_sp["period"].map(holiday_counts).fillna(0).astype(float)
    adj_days = days - holidays
    level = board / adj_days.where(adj_days > 0)
    return level.where(pd.to_numeric(df_sp["daily_avg"], errors="coerce").notna())


def clean_daily_avg(monthly_long: pd.DataFrame, flags: pd.DataFrame) -> pd.DataFrame:
    """Return monthly_long with daily_avg blanked on any outage-flagged month.

    The change math runs on per-day averages, so every (route, period, service
    period) carrying a flag - missing, zero-days, or zero-ridership-with-days -
    has its daily_avg set to NaN here so it is excluded from the YoY series and
    its rolling mean.
    """
    out = monthly_long.copy()
    if flags.empty:
        return out
    flagged = set(
        zip(
            flags["route"].astype(str),
            flags["period"].astype(str),
            flags["service_period"].astype(str),
        )
    )
    keys = zip(
        out["route"].astype(str), out["period"].astype(str), out["service_period"].astype(str)
    )
    mask = pd.Series([k in flagged for k in keys], index=out.index)
    out.loc[mask, "daily_avg"] = pd.NA
    return out


def monthly_yoy_pct(level: pd.Series, expected_months: list[datetime]) -> pd.Series:
    """Year-over-year % change of a per-day series on the continuous month grid.

    Reindexing onto the full grid makes a 12-row shift exactly 12 calendar
    months, so a missing month yields NaN on both sides rather than comparing
    adjacent observations.
    """
    idx = pd.DatetimeIndex(expected_months)
    s = pd.to_numeric(pd.Series(level), errors="coerce").reindex(idx)
    return (s / s.shift(12) - 1.0) * 100.0


def rolling_mean_yoy(yoy: pd.Series) -> pd.Series:
    """Trailing rolling mean of a YoY series (the smoothed line on the chart).

    With MIN_ROLLING_MONTHS == 1 the window expands from a single month up to
    ROLLING_WINDOW_MONTHS, so the line starts equal to the first YoY point and
    smooths as more months become available. NaN (missing/outage) months are
    skipped within each window.
    """
    return yoy.rolling(ROLLING_WINDOW_MONTHS, min_periods=MIN_ROLLING_MONTHS).mean()


def month_service_days(days: pd.Series) -> float:
    """The month's service days for one service period: the most common ``DAYS``.

    Also used by :func:`summarize_service_days`. The most
    frequently reported count ignores routes with partial-month service, and a
    tie goes to the larger (full-month) count rather than to whichever route
    happens to be listed first.
    """
    counts = days.value_counts()
    return float(counts[counts == counts.max()].index.max())


def _nearby_share(history: pd.Series | None, month: datetime) -> float | None:
    """Mean of a route's systemwide share in the nearest clean month on each side.

    ``history`` is the route's share of its service period's systemwide
    boardings, indexed by month. Returns ``None`` when the route has no clean
    month before or after ``month``.
    """
    if history is None:
        return None
    before = history[history.index < month]
    after = history[history.index > month]
    near = [*before.iloc[-1:], *after.iloc[:1]]
    return float(sum(near) / len(near)) if near else None


def find_reporting_gaps(entries: pd.DataFrame) -> pd.DataFrame:
    """Return the months a route skipped between months it reported a service period.

    ``entries`` is the output of :func:`aggregate_entries`. A route with entries
    for a service period in earlier and later months but none in a month between
    them is missing that month; a route that started or ended is not. Only months
    with at least one entry are checked.

    Returns:
        One row per gap: ``route``, ``service_period`` and ``period_dt``.
    """
    present = pd.crosstab([entries["route"], entries["service_period"]], entries["period_dt"]) > 0
    seen_before = present.cummax(axis=1)
    seen_after = present.iloc[:, ::-1].cummax(axis=1).iloc[:, ::-1]
    gaps = (
        (~present & seen_before & seen_after)
        .reset_index()
        .melt(id_vars=["route", "service_period"], var_name="period_dt", value_name="gap")
    )
    return gaps.loc[gaps["gap"], ["route", "service_period", "period_dt"]]


def compute_systemwide_perday_by_sp(
    raw_all: pd.DataFrame,
    holiday_counts: dict[str, int],
    fixed_entries: pd.DataFrame | None = None,
) -> dict[str, pd.Series]:
    """Per-service-period systemwide per-day average over all routes on disk.

    Rows are first summed to one entry per route, month, and service period, as
    for the route tables (:func:`aggregate_entries`), and ``fixed_entries`` (rows
    of the route table the user corrected in :func:`apply_manual_fixes`) replace
    the matching entries. For each service period and month, the entries'
    boardings are summed across every route (after dropping subtotal/aggregate
    rows per SYSTEMWIDE_EXCLUDE_ROUTES_REGEX) and divided by the month's service
    days from :func:`month_service_days`. Summing ``DAYS`` across routes would
    instead give boardings per route-day, because every route reports the same
    calendar days. A route with partial-month service counts in proportion to
    the days it ran, and an entry with no service days and no boardings is
    skipped.

    An entry carrying an :func:`entry_flags` flag is left out of the total, as
    it is from the route YoY math. The month is still computed, but a warning
    names those routes, plus any route that has entries for that service period
    in earlier and later months but none in this one, since the total likely
    understates that month. A second warning follows when those routes carried
    at least SYSTEMWIDE_MISSING_SHARE_WARN_PCT of the service period's
    boardings in the nearest months they reported (see :func:`_nearby_share`).
    When ``holiday_counts`` is non-empty, the month's weekday holidays are
    subtracted once from the Weekday service days, matching the route series.
    Returns ``{service_period: Series indexed by month-start}``.
    """
    if raw_all.empty:
        return {}
    keys = ["route", "period_dt", "service_period"]
    entries = aggregate_entries(raw_all)
    if fixed_entries is not None and not fixed_entries.empty:
        fixes = fixed_entries[[*keys, "mth_board", "days"]].assign(missing_value_rows=0)
        entries = pd.concat([entries, fixes], ignore_index=True).drop_duplicates(keys, keep="last")
    for col in ("mth_board", "days"):
        entries[col] = pd.to_numeric(entries[col], errors="coerce")
    excluded = excluded_from_systemwide(entries["route"])
    if excluded.any():
        logging.info(
            "Systemwide guard excluded %d row(s) for routes: %s",
            int(excluded.sum()),
            ", ".join(sorted(entries.loc[excluded, "route"].astype(str).unique())),
        )
    entries = entries[~excluded]
    if entries.empty:
        return {}

    no_service = (entries["days"] == 0) & entries["mth_board"].fillna(0).eq(0)
    reasons = pd.Series(
        [
            ", ".join(entry_flags(b, d, n))
            for b, d, n in zip(entries["mth_board"], entries["days"], entries["missing_value_rows"])
        ],
        index=entries.index,
    )
    is_problem = reasons.ne("") & ~no_service
    flagged = entries.loc[is_problem, keys].assign(reason=reasons[is_problem])

    gaps = find_reporting_gaps(entries).assign(reason="missing_service_period")

    valid = entries[reasons.eq("")]

    # Each route's share of its service period's systemwide boardings in the
    # months it reported cleanly, to size what a missing route leaves out.
    share = valid["mth_board"] / valid.groupby(["service_period", "period_dt"])[
        "mth_board"
    ].transform("sum")
    share_history: dict[tuple[str, str], pd.Series] = {
        key: grp.set_index("period_dt")["share"].sort_index()
        for key, grp in valid.assign(share=share).groupby(["route", "service_period"])
    }

    # (service_period, period_dt) -> (route, reason) for every route not counted.
    missing: dict[tuple[str, datetime], list[tuple[str, str]]] = {}
    for frame in (flagged, gaps):
        for r, sp, dt, why in zip(
            frame["route"], frame["service_period"], frame["period_dt"], frame["reason"]
        ):
            missing.setdefault((sp, dt), []).append((r, why))
    for (sp, dt), routes in sorted(missing.items()):
        logging.warning(
            "Systemwide %s %s may understate ridership; routes missing from the total: %s",
            sp,
            format_month(dt),
            "; ".join(f"{r} ({why})" for r, why in sorted(routes)),
        )
        shares = {r: _nearby_share(share_history.get((r, sp)), dt) for r, _ in sorted(routes)}
        known = {r: s for r, s in shares.items() if s is not None}
        pct = 100 * sum(known.values())
        if known and pct >= SYSTEMWIDE_MISSING_SHARE_WARN_PCT:
            logging.warning(
                "Systemwide %s %s: the missing routes carried about %.1f%% of systemwide "
                "boardings in nearby months (%s). Expect that month's YoY about %.0f points low "
                "and the same month next year about as high; with a full %d-month window, the "
                "rolling line shifts about %.1f points for the months after each.",
                sp,
                format_month(dt),
                pct,
                ", ".join(f"{r} {100 * s:.1f}%" for r, s in known.items()),
                pct,
                ROLLING_WINDOW_MONTHS,
                pct / ROLLING_WINDOW_MONTHS,
            )

    g = valid.groupby(["service_period", "period_dt"]).agg(
        b=("mth_board", "sum"), dd=("days", month_service_days)
    )
    if holiday_counts:
        holidays = [
            holiday_counts.get(format_month(dt), 0) if sp == "Weekday" else 0 for sp, dt in g.index
        ]
        g["dd"] = g["dd"] - holidays
    perday = g["b"] / g["dd"].where(g["dd"] > 0)
    return {
        sp: perday.xs(sp, level="service_period")
        for sp in perday.index.get_level_values("service_period").unique()
    }


def compute_route_change(
    route: str,
    cleaned_long: pd.DataFrame,
    systemwide_by_sp: dict[str, pd.Series] | None,
    expected_months: list[datetime],
    holiday_counts: dict[str, int],
) -> pd.DataFrame:
    """Assemble the per-route, per-service-period percent-change table.

    Columns per service period <sp>:
        <sp>_yoy_pct          raw monthly YoY % of that period's per-day average
        <sp>_yoy_rolling_pct  rolling mean of that YoY series (the route line)
        <sp>_sys_rolling_pct  systemwide rolling YoY % (when supplied)

    When ``holiday_counts`` is non-empty the Weekday level divides by
    non-holiday weekdays (see :func:`weekday_holiday_free_level`); other
    periods always use daily_avg.
    """
    idx = pd.DatetimeIndex(expected_months)
    out = pd.DataFrame(index=idx)

    sub = cleaned_long[cleaned_long["route"] == route]
    for sp in SERVICE_PERIODS:
        spl = sp.lower()
        df_sp = sub[sub["service_period"] == sp].set_index("period_dt")
        if sp == "Weekday" and holiday_counts:
            level = weekday_holiday_free_level(df_sp, holiday_counts)
        else:
            level = df_sp["daily_avg"]
        yoy = monthly_yoy_pct(level, expected_months)
        out[f"{spl}_yoy_pct"] = yoy
        out[f"{spl}_yoy_rolling_pct"] = rolling_mean_yoy(yoy)

        if systemwide_by_sp and sp in systemwide_by_sp:
            sys_yoy = monthly_yoy_pct(systemwide_by_sp[sp], expected_months)
            out[f"{spl}_sys_rolling_pct"] = rolling_mean_yoy(sys_yoy)

    out = out.reset_index(names="period_dt")
    out.insert(0, "route", route)
    out.insert(2, "period", out["period_dt"].apply(format_month))
    return out


# =============================================================================
# ALL-ROUTE TABLES
# =============================================================================


def safe_div(
    numerator: float | int,
    denominator: float | int,
    precision: int = 1,
) -> float | None:
    """Divide with protective zero handling."""
    try:
        # NumPy scalars divide by zero without raising ZeroDivisionError
        # (they warn and yield nan/inf), so guard the denominator explicitly.
        if pd.isna(numerator) or pd.isna(denominator) or denominator == 0:
            return None
        result = round(numerator / denominator, precision)
    except (ZeroDivisionError, TypeError):
        return None
    return result if math.isfinite(result) else None


def safe_div_vec(a: pd.Series, b: pd.Series, precision: int = 1) -> pd.Series:
    """Vectorised safe_div for Series."""
    result = a.astype(float) / b.astype(float)
    result = result.replace([float("inf"), float("-inf")], float("nan"))
    return result.round(precision)


def calculate_derived_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Append trip- and mileage-based indicators to *df*."""
    df = df.copy()
    df["TOTAL_TRIPS"] = df["ASCH_TRIPS"] * df["DAYS"]
    df["BOARDS_PER_HOUR"] = safe_div_vec(df["MTH_BOARD"], df["MTH_REV_HOURS"])
    df["MTH_REV_MILES"] = df["REV_MILES"] * df["DAYS"]
    df["PASSENGERS_PER_TRIP"] = safe_div_vec(df["MTH_BOARD"], df["TOTAL_TRIPS"])
    df["PASSENGERS_PER_MILE"] = safe_div_vec(df["MTH_BOARD"], df["MTH_REV_MILES"], 3)

    df["TOTAL_TRIPS"] = df["TOTAL_TRIPS"].round(1)
    df["BOARDS_PER_HOUR"] = df["BOARDS_PER_HOUR"].round(1)
    df["PASSENGERS_PER_TRIP"] = df["PASSENGERS_PER_TRIP"].round(1)
    df["PASSENGERS_PER_MILE"] = df["PASSENGERS_PER_MILE"].round(3)
    return df


def flag_entries(all_data: pd.DataFrame) -> pd.DataFrame:
    """List the flagged route-month-service period entries, one row per flag.

    Rows are summed to entries with :func:`aggregate_entries` and checked with
    :func:`entry_flags`. Months a route skipped between months it reported
    (:func:`find_reporting_gaps`) are added as ``missing_service_period`` with
    blank values. ``mth_board`` and ``days`` are the entry's sums. Rows are
    sorted by route, month and service period.
    """
    if all_data.empty:
        return pd.DataFrame(columns=FLAG_COLUMNS)
    entries = aggregate_entries(all_data)
    rows = [
        {
            "route": route,
            "period_dt": period_dt,
            "service_period": service_period,
            "flag": flag,
            "mth_board": board,
            "days": days,
        }
        for route, period_dt, service_period, board, days, missing_rows in zip(
            entries["route"],
            entries["period_dt"],
            entries["service_period"],
            entries["mth_board"],
            entries["days"],
            entries["missing_value_rows"],
        )
        for flag in entry_flags(board, days, missing_rows)
    ]
    gaps = find_reporting_gaps(entries)
    rows += [
        {
            "route": route,
            "period_dt": period_dt,
            "service_period": service_period,
            "flag": MISSING_FLAG,
            "mth_board": float("nan"),
            "days": float("nan"),
        }
        for route, service_period, period_dt in zip(
            gaps["route"], gaps["service_period"], gaps["period_dt"]
        )
    ]
    if not rows:
        return pd.DataFrame(columns=FLAG_COLUMNS)
    flags = pd.DataFrame(rows).sort_values(
        ["route", "period_dt", "service_period"], kind="stable", ignore_index=True
    )
    flags["period"] = flags["period_dt"].map(format_month)
    return flags[FLAG_COLUMNS]


def mark_flagged_rows(all_data: pd.DataFrame, flags: pd.DataFrame) -> pd.DataFrame:
    """Add a DATA_FLAGS column: the row's entry flags joined by ", ", blank if clean.

    Every row of a flagged entry is marked, because the summaries leave out the
    whole entry, as the route tables' YoY math does.
    """
    if flags.empty:
        return all_data.assign(**{DATA_FLAGS_COLUMN: ""})
    keys = ["ROUTE_NAME", "period", "SERVICE_PERIOD"]
    joined = (
        flags.groupby(["route", "period", "service_period"], sort=False)["flag"]
        .agg(", ".join)
        .rename(DATA_FLAGS_COLUMN)
        .rename_axis(keys)
        .reset_index()
    )
    out = all_data.merge(joined, on=keys, how="left", validate="many_to_one")
    out[DATA_FLAGS_COLUMN] = out[DATA_FLAGS_COLUMN].fillna("")
    return out


def is_no_service(flags: pd.DataFrame) -> pd.Series:
    """Mark flag rows whose entry has zero DAYS and no boardings (no service).

    The systemwide comparison leaves these entries out without a warning, since
    they usually mean the route did not run that day type.
    """
    return flags["days"].eq(0) & flags["mth_board"].fillna(0).eq(0)


def count_flagged_entries(flags: pd.DataFrame, periods: Iterable[str]) -> tuple[int, int]:
    """Count the flagged entries in *periods*, other than no-service entries.

    Returns:
        The entries left out of the summaries, and the entries missing between
        months the route reported (``missing_service_period``).
    """
    if flags.empty:
        return 0, 0
    keys = ["route", "period", "service_period"]
    in_periods = flags[flags["period"].isin(set(periods)) & ~is_no_service(flags)]
    missing = in_periods["flag"].eq(MISSING_FLAG)
    left_out = len(in_periods.loc[~missing, keys].drop_duplicates())
    return left_out, len(in_periods.loc[missing, keys].drop_duplicates())


def log_flags(flags: pd.DataFrame) -> None:
    """Log the flagged entries, one warning per flag.

    No-service entries (see :func:`is_no_service`) are counted in one INFO line.
    """
    if flags.empty:
        logging.info("No data-quality flags in the all-route tables.")
        return
    keys = ["route", "period", "service_period"]
    no_service = is_no_service(flags)
    idle = len(flags.loc[no_service, keys].drop_duplicates())
    if idle:
        logging.info(
            "No-service entries (zero DAYS, no boardings) left out of the summaries: %d.", idle
        )
    problems = flags[~no_service]
    for flag, grp in problems.groupby("flag", sort=False):
        listed = [" ".join(map(str, key)) for key in grp[keys].itertuples(index=False)]
        more = len(listed) - MAX_LOGGED_ENTRIES
        what = (
            "absent between months the route reported"
            if flag == MISSING_FLAG
            else "left out of the summaries"
        )
        logging.warning(
            "%s entries %s: %d (%s%s).",
            flag,
            what,
            len(listed),
            "; ".join(listed[:MAX_LOGGED_ENTRIES]),
            f"; and {more} more" if more > 0 else "",
        )
    if not problems.empty:
        logging.warning("Each flagged entry's boardings and days are in %s.", FLAGS_FILENAME)


def route_level_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Create a per-route performance table.

    Sums skip blanks, and a column with no values for a route stays blank rather
    than 0 (e.g. MTH_REV_HOURS when no workbook has it).
    """
    sum_cols = [
        "MTH_BOARD",
        "DAYS",
        "MTH_REV_HOURS",
        "MTH_PASS_MILES",
        "MTH_REV_MILES",
        "TOTAL_TRIPS",
    ]
    totals = df.groupby("ROUTE_NAME")[sum_cols].sum(min_count=1).reset_index()

    totals["BOARDS_PER_HOUR"] = safe_div_vec(totals["MTH_BOARD"], totals["MTH_REV_HOURS"])
    totals["PASSENGERS_PER_TRIP"] = safe_div_vec(totals["MTH_BOARD"], totals["TOTAL_TRIPS"])
    totals["PASSENGERS_PER_MILE"] = safe_div_vec(totals["MTH_BOARD"], totals["MTH_REV_MILES"], 3)
    totals["DAILY_AVG"] = safe_div_vec(totals["MTH_BOARD"], totals["DAYS"])

    return totals.sort_values("ROUTE_NAME", ignore_index=True)


def with_weekday_ex_holiday_columns(
    weekday_summary: pd.DataFrame,
    weekday_df: pd.DataFrame,
    holiday_counts: dict[str, int],
) -> pd.DataFrame:
    """Append holiday-free weekday columns to a weekday route summary.

    *weekday_summary* is the output of :func:`route_level_summary` for the
    weekday subset; *weekday_df* is that same subset (filtered to
    ``SERVICE_PERIOD == "Weekday"``). Adds two columns:

    * ``DAYS_EX_HOLIDAYS`` — weekday service days minus the weekday holidays that
      fell in the months each route operated.
    * ``DAILY_AVG_EX_HOLIDAYS`` — boardings over those holiday-free days.

    The summary is returned unchanged when no weekday holiday falls inside the
    covered months, so the extra columns appear only when they carry information.
    """
    if weekday_df.empty or not holiday_counts:
        return weekday_summary

    # Holidays removed per route: sum over each route's distinct service months.
    removed = (
        weekday_df.drop_duplicates(["ROUTE_NAME", "period"])
        .assign(_hol=lambda d: d["period"].map(holiday_counts).fillna(0).astype(float))
        .groupby("ROUTE_NAME")["_hol"]
        .sum()
    )
    if removed.sum() == 0:
        return weekday_summary

    out = weekday_summary.merge(
        removed.rename("_removed").reset_index(), on="ROUTE_NAME", how="left"
    )
    out["_removed"] = out["_removed"].fillna(0)
    out["DAYS_EX_HOLIDAYS"] = (out["DAYS"] - out["_removed"]).clip(lower=0)
    out["DAILY_AVG_EX_HOLIDAYS"] = safe_div_vec(out["MTH_BOARD"], out["DAYS_EX_HOLIDAYS"])
    return out.drop(columns="_removed")


def write_route_summaries(
    data: pd.DataFrame, out_dir: Path, holiday_counts: dict[str, int]
) -> None:
    """Write RouteLevelSummary_{Combined,Weekday,Saturday,Sunday}.xlsx into *out_dir*.

    The weekday file also gets the holiday-free columns of
    :func:`with_weekday_ex_holiday_columns`.
    """
    subsets = {"Combined": data} | {
        sp: data[data["SERVICE_PERIOD"] == sp] for sp in ("Weekday", "Saturday", "Sunday")
    }
    for label, subset in subsets.items():
        out = route_level_summary(subset)
        if label == "Weekday":
            out = with_weekday_ex_holiday_columns(out, subset, holiday_counts)
        with pd.ExcelWriter(out_dir / f"RouteLevelSummary_{label}.xlsx") as xw:
            out.to_excel(xw, sheet_name=f"{label}_Route_Level", index=False)


def excluded_from_systemwide(routes: pd.Series) -> pd.Series:
    """Mark the routes SYSTEMWIDE_EXCLUDE_ROUTES_REGEX drops from systemwide figures."""
    if not SYSTEMWIDE_EXCLUDE_ROUTES_REGEX.strip():
        return pd.Series(False, index=routes.index)
    pat = re.compile(SYSTEMWIDE_EXCLUDE_ROUTES_REGEX, re.IGNORECASE)
    return routes.astype(str).str.fullmatch(pat).fillna(False).astype(bool)


def summarize_service_days(
    all_data: pd.DataFrame,
    periods: Sequence[str],
    holiday_counts: dict[str, int] | None = None,
) -> pd.DataFrame:
    """Build one systemwide row per month of reported service-day counts.

    The Weekday/Saturday/Sunday columns hold :func:`month_service_days` of the
    reported ``DAYS`` for that service period, the number of service days filed
    for the month (0 when none). They are also the denominators of the
    SYSTEMWIDE daily averages in :func:`build_monthly_timeseries`. ``Holidays``
    is the number of weekday holidays configured for that month.
    """
    rows: list[dict[str, Any]] = []
    for period in periods:
        dfp = all_data[all_data["period"] == period]
        row: dict[str, Any] = {"period": period}
        for service_period in SERVICE_PERIODS:
            days = dfp.loc[dfp["SERVICE_PERIOD"] == service_period, "DAYS"].dropna()
            row[service_period] = int(month_service_days(days)) if not days.empty else 0
        row["Holidays"] = int((holiday_counts or {}).get(period, 0))
        rows.append(row)
    return pd.DataFrame(rows, columns=pd.Index(["period", *SERVICE_PERIODS, "Holidays"]))


_TIMESERIES_COLUMNS: Final[list[str]] = [
    "period",
    "route",
    "total_ridership",
    "weekday_avg",
    "saturday_avg",
    "sunday_avg",
    "revenue_hours",
    "trips",
    "revenue_miles",
    "pph",
    "ppt",
    "ppm",
]


def build_monthly_timeseries(all_data: pd.DataFrame, periods: Sequence[str]) -> pd.DataFrame:
    """Convert the unflagged rows into the monthly time series used for decline flags.

    The result has one row per (period, route) plus a *SYSTEMWIDE* row per
    period, with the columns of :data:`_TIMESERIES_COLUMNS`.

    SYSTEMWIDE leaves out the routes matching SYSTEMWIDE_EXCLUDE_ROUTES_REGEX. Its
    daily averages divide each day type's total boardings by the month's service
    days from :func:`summarize_service_days`. Summing ``DAYS`` across routes would
    instead give boardings per route-day, because every route reports the same
    calendar days.
    """
    # 1. Aggregate to (period, route, service_period)
    group_cols = ["period", "ROUTE_NAME", "SERVICE_PERIOD"]
    agg = all_data.groupby(group_cols, as_index=False).agg(
        {
            "MTH_BOARD": "sum",
            "DAYS": "sum",
            "MTH_REV_HOURS": "sum",
            "TOTAL_TRIPS": "sum",
            "MTH_REV_MILES": "sum",
        }
    )

    def _sum_pair(dfsub: pd.DataFrame, daytype: str) -> tuple[float, float]:
        row = dfsub.loc[dfsub["SERVICE_PERIOD"] == daytype]
        if not row.empty:
            return float(row["MTH_BOARD"].iloc[0]), float(row["DAYS"].iloc[0])
        return 0.0, 0.0

    rows: list[dict[str, Any]] = []
    for (period, route), grp in agg.groupby(["period", "ROUTE_NAME"]):
        tr = grp["MTH_BOARD"].sum()
        hrs = grp["MTH_REV_HOURS"].sum()
        trips = grp["TOTAL_TRIPS"].sum()
        miles = grp["MTH_REV_MILES"].sum()

        wd_b, wd_d = _sum_pair(grp, "Weekday")
        sa_b, sa_d = _sum_pair(grp, "Saturday")
        su_b, su_d = _sum_pair(grp, "Sunday")

        rows.append(
            {
                "period": period,
                "route": route,
                "total_ridership": tr,
                "weekday_avg": safe_div(wd_b, wd_d),
                "saturday_avg": safe_div(sa_b, sa_d),
                "sunday_avg": safe_div(su_b, su_d),
                "revenue_hours": hrs,
                "trips": trips,
                "revenue_miles": miles,
                "pph": safe_div(tr, hrs),
                "ppt": safe_div(tr, trips),
                "ppm": safe_div(tr, miles, 3),
            }
        )

    df_time = pd.DataFrame(rows, columns=pd.Index(_TIMESERIES_COLUMNS))

    # 2. Add systemwide rows
    sys_data = all_data[~excluded_from_systemwide(all_data["ROUTE_NAME"])]
    sys_agg = agg[~excluded_from_systemwide(agg["ROUTE_NAME"])]
    sys_time = df_time[~excluded_from_systemwide(df_time["route"])]
    service_days = summarize_service_days(sys_data, periods).set_index("period").to_dict("index")
    sys_rows: list[dict[str, Any]] = []
    for period in periods:
        dfp = sys_time[sys_time["period"] == period]
        tr = dfp["total_ridership"].sum()
        hrs = dfp["revenue_hours"].sum()
        trips = dfp["trips"].sum()
        miles = dfp["revenue_miles"].sum()
        days = service_days[period]

        in_period = sys_agg["period"] == period
        sys_rows.append(
            {
                "period": period,
                "route": "SYSTEMWIDE",
                "total_ridership": tr,
                **{
                    f"{sp.lower()}_avg": safe_div(
                        sys_agg.loc[
                            in_period & (sys_agg["SERVICE_PERIOD"] == sp), "MTH_BOARD"
                        ].sum(),
                        days[sp],
                    )
                    for sp in ("Weekday", "Saturday", "Sunday")
                },
                "revenue_hours": hrs,
                "trips": trips,
                "revenue_miles": miles,
                "pph": safe_div(tr, hrs),
                "ppt": safe_div(tr, trips),
                "ppm": safe_div(tr, miles, 3),
            }
        )

    return pd.concat([df_time, pd.DataFrame(sys_rows)], ignore_index=True)


def _is_excluded(period: str, route: str, exclusions: Mapping[str, str | frozenset[str]]) -> bool:
    """Return True if (*period*, *route*) is in EXCLUDE_FROM_DECLINE_FLAGS."""
    spec = exclusions.get(period)
    if spec is None:  # period not excluded
        return False
    if spec == "*":  # whole system excluded
        return True
    return route in spec  # route-specific exclusion


def detect_negative_trends(
    df_time: pd.DataFrame,
    timeline: Sequence[str],
    exclusions: Mapping[str, str | frozenset[str]],
) -> pd.DataFrame:
    """Flag routes whose latest month fell below their trailing baseline.

    ``timeline`` is every month from the first to the last with data, so a
    missing month is a gap rather than compressed time. The baseline is the
    DECLINE_BASELINE_MONTHS before the latest month (see the CONFIGURATION
    notes). ``exclusions`` is the parsed EXCLUDE_FROM_DECLINE_FLAGS.

    Returns one row per flagged route and metric.
    """
    window = DECLINE_BASELINE_MONTHS
    flags: list[dict[str, Any]] = []

    metrics = ["weekday_avg", "pph", "ppt", "ppm"]
    periods = list(timeline)

    for route, grp in df_time.groupby("route"):
        grp = grp.set_index("period").reindex(periods)  # align to master timeline
        excl_mask = pd.Series(
            [_is_excluded(p, str(route), exclusions) for p in periods], index=grp.index
        )

        for metric in metrics:
            vals = pd.to_numeric(grp[metric], errors="coerce").mask(excl_mask)

            if vals.notna().sum() < window + 1:
                continue  # not enough data overall

            latest = vals.iloc[-1]
            prev = vals.iloc[-2]

            # Rolling baseline excludes latest month
            baseline_window = vals.iloc[-(window + 1) : -1]
            valid_fraction = baseline_window.notna().mean()

            if pd.isna(latest) or valid_fraction < DECLINE_MIN_COVERAGE:
                continue  # insufficient baseline

            baseline_mean = baseline_window.mean(skipna=True)
            pct_change = 100 * (latest - baseline_mean) / baseline_mean

            # Optionally require previous month below baseline too
            prev_ok = not DECLINE_REQUIRE_TWO_MONTHS or (not pd.isna(prev) and prev < baseline_mean)

            if pct_change <= -DECLINE_THRESHOLD_PCT and prev_ok:
                flags.append(
                    {
                        "route": route,
                        "metric": metric,
                        "latest_value": latest,
                        "baseline_mean": baseline_mean,
                        "pct_change": pct_change,
                        "window_months": int(baseline_window.notna().sum()),
                    }
                )

    return pd.DataFrame(flags)


def write_trend_log(df_flags: pd.DataFrame, output_dir: Path) -> Path:
    """Write a plain-text summary of flagged routes. Return the file path."""
    out_path = output_dir / "NegativeTrendFlags.txt"

    if df_flags.empty:
        logging.info("No negative trends detected.")
        # create/overwrite an empty file to avoid downstream errors
        out_path.write_text("# No negative trends detected.\n", encoding="utf-8")
        return out_path

    lines: list[str] = []
    header = (
        f"# Routes flagged for negative trends\n# Generated {datetime.now():%Y-%m-%d %H:%M}\n\n"
    )
    lines.append(header)

    for route, grp in df_flags.groupby("route"):
        lines.append(f"Route {route}:")
        for _, row in grp.iterrows():
            lines.append(
                f"  • {row['metric']} ↓ {abs(row['pct_change']):.1f}% "
                f"(latest = {row['latest_value']:.1f}, "
                f"baseline = {row['baseline_mean']:.1f})"
            )
        lines.append("")  # blank line between routes

    out_path.write_text("\n".join(lines), encoding="utf-8")
    logging.info("Trend log written → %s", out_path)
    return out_path


def slice_for_window(df: pd.DataFrame, window: TimeWindow) -> pd.DataFrame:
    """Return rows in *df* whose month-start date falls inside *window*."""
    if "period_dt" not in df.columns:
        df = df.assign(period_dt=pd.to_datetime(df["period"].map(parse_month), errors="coerce"))
    mask = (df["period_dt"] >= window.start) & (df["period_dt"] <= window.end)
    return df.loc[mask].copy()


def export_time_window(
    tw: TimeWindow,
    all_data: pd.DataFrame,
    outage_flags: pd.DataFrame,
    holiday_counts: dict[str, int],
) -> None:
    """Write one TIME_WINDOWS folder: the span's detailed CSV and route summaries."""
    subset = slice_for_window(all_data, tw)
    if subset.empty:
        logging.info(
            "%s: no rows inside %s → %s",
            tw.label,
            tw.start.strftime("%Y-%m-%d"),
            tw.end.strftime("%Y-%m-%d"),
        )
        return

    w_dir = OUTPUT_ROOT / tw.label
    w_dir.mkdir(parents=True, exist_ok=True)
    expected = (tw.end.year - tw.start.year) * 12 + tw.end.month - tw.start.month + 1
    available = subset["period"].nunique()
    if available < expected:
        logging.warning("%s is partial: %d of %d months available.", tw.label, available, expected)

    # Raw slice, flagged rows included.
    detail_name = f"detailed_{tw.label}_for_plotting.csv"
    subset.drop(columns="period_dt").to_csv(w_dir / detail_name, index=False)
    left_out, missing = count_flagged_entries(outage_flags, subset["period"].unique())
    if left_out:
        logging.warning(
            "%s: flagged entries left out of the summaries: %d; see %s in %s.",
            tw.label,
            left_out,
            DATA_FLAGS_COLUMN,
            detail_name,
        )
    if missing:
        logging.warning(
            "%s: entries absent between months the route reported: %d; those routes' "
            "totals understate the window. See %s.",
            tw.label,
            missing,
            FLAGS_FILENAME,
        )

    write_route_summaries(subset[subset[DATA_FLAGS_COLUMN] == ""], w_dir, holiday_counts)
    logging.info("%s: %d rows → %s", tw.label, len(subset), w_dir)


def export_all_routes(
    raw_all: pd.DataFrame,
    periods: Sequence[str],
    holiday_counts: dict[str, int],
    windows: Sequence[TimeWindow],
    exclusions: Mapping[str, str | frozenset[str]],
) -> pd.DataFrame | None:
    """Write the all-route tables into OUTPUT_ROOT (see the module docstring).

    Flagged entries stay in the detailed outputs, named in DATA_FLAGS, and are
    left out of the route summaries, the decline flags and the service-day counts.
    Manual fixes from PROMPT_FOR_FIXES do not reach these tables.

    Returns:
        The service-day counts of :func:`summarize_service_days` for the run log,
        or ``None`` when there were no rows to summarize.
    """
    if raw_all.empty:
        logging.warning("No workbook rows to summarize; the all-route tables were not written.")
        return None

    all_data = calculate_derived_columns(raw_all)
    outage_flags = flag_entries(all_data)
    outage_flags.to_csv(OUTPUT_ROOT / FLAGS_FILENAME, index=False)
    log_flags(outage_flags)
    all_data = mark_flagged_rows(all_data, outage_flags)
    summary_data = all_data[all_data[DATA_FLAGS_COLUMN] == ""]

    present = [p for p in periods if p in set(all_data["period"])]
    detailed = all_data.drop(columns="period_dt")
    detailed.to_csv(OUTPUT_ROOT / "DetailedAllPeriods_for_plotting.csv", index=False)
    with pd.ExcelWriter(OUTPUT_ROOT / "MonthlySheets.xlsx") as xw:
        for period in present:
            detailed[detailed["period"] == period].to_excel(xw, sheet_name=period, index=False)
    logging.info("Detailed CSV and monthly workbook exported.")

    if summary_data.empty:
        logging.warning(
            "Every entry is flagged (see %s); no route summaries or decline flags were written.",
            FLAGS_FILENAME,
        )
    else:
        write_route_summaries(summary_data, OUTPUT_ROOT, holiday_counts)
        logging.info("Route-level summaries exported.")
        timeline = [
            format_month(m) for m in month_range(parse_month(present[0]), parse_month(present[-1]))
        ]
        ts = build_monthly_timeseries(summary_data, present)
        write_trend_log(detect_negative_trends(ts, timeline, exclusions), OUTPUT_ROOT)

    for tw in windows:
        export_time_window(tw, all_data, outage_flags, holiday_counts)

    return summarize_service_days(summary_data, present, holiday_counts)


# =============================================================================
# PLOTTING + EXPORT
# =============================================================================


def draw_service_changes(ax: Axes, change_dates: Sequence[datetime]) -> None:
    """Draw a dotted vertical line at each service change date (one legend entry)."""
    for i, date in enumerate(change_dates):
        ax.axvline(
            date,
            color="0.4",
            linestyle=":",
            linewidth=1.2,
            zorder=1,
            label="GTFS service change" if i == 0 else "_nolegend_",
        )


def plot_route_totals(
    route_dir: Path, route: str, wide: pd.DataFrame, change_dates: Sequence[datetime] = ()
) -> None:
    """Plot monthly totals for a single route."""
    df = wide[wide["route"] == route].copy()
    out_path = route_dir / "plots" / "monthly_totals.png"
    if df.empty:
        out_path.unlink(missing_ok=True)  # don't leave a previous run's plot behind
        return

    out_path.parent.mkdir(parents=True, exist_ok=True)

    plt.figure(figsize=PLOT_STYLE["figsize"])
    x = df["period_dt"]

    for col in ["weekday_total", "saturday_total", "sunday_total"]:
        if col in df.columns:
            plt.plot(
                x,
                df[col],
                marker=PLOT_STYLE["marker"],
                linestyle=PLOT_STYLE["linestyle"],
                label=col,
            )

    draw_service_changes(plt.gca(), change_dates)

    plt.title(f"Monthly Ridership Totals – Route {route}")
    plt.xlabel("Month")
    plt.ylabel("Boardings (Monthly Total)")
    plt.grid(PLOT_STYLE["grid"])
    plt.gca().xaxis.set_major_formatter(mdates.DateFormatter("%b-%y"))
    plt.gca().xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    plt.xticks(rotation=PLOT_STYLE["rotation"])
    plt.legend()
    plt.tight_layout()
    plt.savefig(out_path, dpi=PLOT_STYLE["dpi"])
    plt.close()


def plot_route_avgs(
    route_dir: Path, route: str, wide: pd.DataFrame, change_dates: Sequence[datetime] = ()
) -> None:
    """Plot per-day averages for a single route."""
    df = wide[wide["route"] == route].copy()
    out_path = route_dir / "plots" / "daily_averages.png"
    if df.empty:
        out_path.unlink(missing_ok=True)  # don't leave a previous run's plot behind
        return

    out_path.parent.mkdir(parents=True, exist_ok=True)

    plt.figure(figsize=PLOT_STYLE["figsize"])
    x = df["period_dt"]

    for col in ["weekday_avg", "saturday_avg", "sunday_avg"]:
        if col in df.columns:
            plt.plot(
                x,
                df[col],
                marker=PLOT_STYLE["marker"],
                linestyle=PLOT_STYLE["linestyle"],
                label=col,
            )

    draw_service_changes(plt.gca(), change_dates)

    plt.title(f"Per-Day Ridership Averages – Route {route}")
    plt.xlabel("Month")
    plt.ylabel("Boardings (Per Day Average)")
    plt.grid(PLOT_STYLE["grid"])
    plt.gca().xaxis.set_major_formatter(mdates.DateFormatter("%b-%y"))
    plt.gca().xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    plt.xticks(rotation=PLOT_STYLE["rotation"])
    plt.legend()
    plt.tight_layout()
    plt.savefig(out_path, dpi=PLOT_STYLE["dpi"])
    plt.close()


def _panels_with_data(change: pd.DataFrame) -> list[str]:
    """Service periods that have any YoY value to draw (others are skipped)."""
    panels: list[str] = []
    for sp in SERVICE_PERIODS:
        candidates = (f"{sp.lower()}_yoy_pct", f"{sp.lower()}_yoy_rolling_pct")
        cols = [c for c in candidates if c in change]
        if cols and change[cols].notna().to_numpy().sum() > 0:
            panels.append(sp)
    return panels


def plot_route_change(
    route_dir: Path, route: str, change: pd.DataFrame, change_dates: Sequence[datetime] = ()
) -> None:
    """Plot the per-route YoY percent-change chart as stacked small multiples.

    One panel per service period that has data (so partial-week routes show only
    the panels they run), sharing the month axis. Each panel draws the raw YoY
    points, the rolling-mean YoY line, and - when present - the systemwide
    rolling line with a +/- SYSTEMWIDE_BAND_PCT shaded band. Skips quietly when
    there is nothing to draw (e.g. under a year of data), removing any chart a
    previous run left behind.
    """
    out_path = route_dir / "plots" / "yoy_percent_change.png"
    panels = _panels_with_data(change)
    if not panels:
        logging.info("No YoY data to plot for route %s; skipping change chart.", route)
        out_path.unlink(missing_ok=True)
        return

    out_path.parent.mkdir(parents=True, exist_ok=True)

    x = change["period_dt"]
    width = PLOT_STYLE["figsize"][0]
    fig, axes = plt.subplots(
        len(panels),
        1,
        figsize=(width, PLOT_STYLE["panel_height"] * len(panels) + 1.0),
        sharex=True,
        squeeze=False,
    )

    for ax, sp in zip(axes[:, 0], panels):
        spl = sp.lower()
        style = _SP_STYLE.get(sp, {"marker": "o", "color": "tab:blue"})
        ax.axhline(0, color="0.6", linewidth=1, zorder=1)

        # Systemwide rolling line + comparison band.
        sys_col = f"{spl}_sys_rolling_pct"
        if sys_col in change.columns and change[sys_col].notna().any():
            sys = change[sys_col]
            if SYSTEMWIDE_BAND_PCT > 0:
                ax.fill_between(
                    x,
                    sys - SYSTEMWIDE_BAND_PCT,
                    sys + SYSTEMWIDE_BAND_PCT,
                    color="0.85",
                    zorder=1,
                    label=f"Systemwide ±{SYSTEMWIDE_BAND_PCT:g} pp",
                )
            ax.plot(
                x,
                sys,
                linestyle="--",
                linewidth=1.5,
                color="black",
                label="Systemwide rolling YoY %",
                zorder=2,
            )

        # Raw YoY points then the rolling line, in the period's colour.
        ax.scatter(
            x,
            change[f"{spl}_yoy_pct"],
            marker=style["marker"],
            color=style["color"],
            s=28,
            label=f"{sp} YoY %",
            zorder=3,
        )
        ax.plot(
            x,
            change[f"{spl}_yoy_rolling_pct"],
            linestyle="-",
            linewidth=2.0,
            color=style["color"],
            label=f"{sp} rolling YoY %",
            zorder=2,
        )

        draw_service_changes(ax, change_dates)

        ax.set_title(sp, loc="left", fontsize=10, fontweight="bold")
        ax.set_ylabel("YoY %")
        ax.grid(PLOT_STYLE["grid"])
        ax.legend(fontsize="small", ncol=2, loc="best")

    bottom = axes[-1, 0]
    bottom.set_xlabel("Month")
    bottom.xaxis.set_major_formatter(mdates.DateFormatter("%b-%y"))
    bottom.xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    plt.setp(bottom.get_xticklabels(), rotation=PLOT_STYLE["rotation"], ha="right")

    fig.suptitle(f"Year-over-Year % Change – Route {route}")
    fig.tight_layout()
    fig.savefig(out_path, dpi=PLOT_STYLE["dpi"])
    plt.close(fig)


def export_route(
    route: str,
    monthly_long: pd.DataFrame,
    wide: pd.DataFrame,
    flags: pd.DataFrame,
    change: pd.DataFrame | None,
    change_dates: Sequence[datetime] = (),
) -> None:
    """Export CSVs and plots into a per-route folder.

    ``change_dates`` (from :func:`load_service_change_dates`) are marked on
    every plot.
    """
    route_dir = OUTPUT_ROOT / f"route_{route}"
    route_dir.mkdir(parents=True, exist_ok=True)

    monthly_long[monthly_long["route"] == route].to_csv(route_dir / "monthly_long.csv", index=False)
    wide[wide["route"] == route].to_csv(route_dir / "monthly_wide.csv", index=False)
    flags[flags["route"] == route].to_csv(route_dir / "outage_flags.csv", index=False)

    plot_route_totals(route_dir, route, wide, change_dates)
    plot_route_avgs(route_dir, route, wide, change_dates)

    if change is not None:
        change.to_csv(route_dir / "yoy_percent_change.csv", index=False)
        plot_route_change(route_dir, route, change, change_dates)
    else:
        # Change charts are disabled: remove a previous run's outputs.
        (route_dir / "yoy_percent_change.csv").unlink(missing_ok=True)
        (route_dir / "plots" / "yoy_percent_change.png").unlink(missing_ok=True)

    logging.info("Exported %s", route_dir)


# =============================================================================
# RUN LOG
# =============================================================================


# Canonical version lives in utils/run_log.py — keep this copy in sync.
def extract_config_block(source_file: Path) -> str:
    """Return the text between the CONFIG markers in *source_file*.

    Raises:
        ValueError: If either marker is missing or they appear out of order.
        OSError: If ``source_file`` cannot be read.
    """
    lines: list[str] = source_file.read_text(encoding="utf-8").splitlines()

    begin_idx: int | None = None
    end_idx: int | None = None
    for i, line in enumerate(lines):
        stripped: str = line.strip()
        if begin_idx is None and stripped == CONFIG_BEGIN_MARKER:
            begin_idx = i
        elif begin_idx is not None and stripped == CONFIG_END_MARKER:
            end_idx = i
            break

    if begin_idx is None or end_idx is None:
        raise ValueError(
            f"Config markers not found in '{source_file}'. "
            f"Expected '{CONFIG_BEGIN_MARKER}' and '{CONFIG_END_MARKER}'."
        )

    return "\n".join(lines[begin_idx + 1 : end_idx])


def resolve_source_file() -> Path | None:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


def run_details(
    scan: WorkbookScan,
    periods: Sequence[str],
    routes: Sequence[str],
    holidays: Sequence[datetime],
    service_days: pd.DataFrame | None,
) -> list[str]:
    """Run-log lines naming what this run read, for checking against another source."""
    rule = "-" * 72
    lines = [rule, "WORKBOOKS READ", rule]
    lines += [f"{period}: {scan.workbooks[period]}" for period in periods]
    if scan.skipped:
        lines += ["", "Skipped (no month and year in the name):"]
        lines += [f"  {path}" for path in scan.skipped]
    lines += [
        "",
        rule,
        "RESOLVED LISTS",
        rule,
        f"Routes with their own folder ({len(routes)}): {', '.join(routes) or '(none)'}",
        f"Holidays ({len(holidays)}): "
        + (", ".join(d.strftime("%Y-%m-%d") for d in holidays) or "(none)"),
    ]
    if service_days is not None and not service_days.empty:
        lines += [
            "",
            rule,
            "SERVICE-DAY COUNTS PER MONTH",
            rule,
            "Weekday/Saturday/Sunday = most commonly reported DAYS per month, unflagged rows.",
            "Holidays = holidays falling on a weekday in the month.",
            "",
            service_days.to_string(index=False),
        ]
    return lines


def write_run_log(output_dir: Path, details: Sequence[str] = ()) -> bool:
    """Write a run log of the configuration block into *output_dir*.

    ``details`` (see :func:`run_details`) are appended after the block.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = output_dir / "ntd_route_trends_runlog.txt"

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

    lines: list[str] = [
        "=" * 72,
        "NTD ROUTE TRENDS RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {output_dir}",
        f"Source script:    {source_display}",
        "",
        "-" * 72,
        "CONFIGURATION (verbatim from source)",
        "-" * 72,
        config_text,
        *details,
        "=" * 72,
    ]

    try:
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logging.info("Run log saved to '%s'.", log_path)
        return True
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False


def export_routes(
    routes: Sequence[str],
    raw_all: pd.DataFrame,
    expected_months: list[datetime],
    available_months: set[datetime],
    holiday_counts: dict[str, int],
    change_dates: Sequence[datetime],
) -> None:
    """Write the route_<ROUTE>/ folders and OUTPUT_ROOT/_combined/ for *routes*."""
    raw = raw_all[raw_all["ROUTE_NAME"].isin(set(routes))].copy()

    monthly_long, observed_keys = aggregate_monthly_long(raw, expected_months, routes)
    flags = flag_outages(monthly_long, expected_months, observed_keys, available_months)

    monthly_long, fixed_keys = apply_manual_fixes(monthly_long, flags)

    # Recompute flags after manual edits (so exports reflect final used values).
    # Entries the user filled in count as observed, so they are not flagged
    # missing again and excluded from the YoY math.
    flags = flag_outages(
        monthly_long, expected_months, observed_keys | fixed_keys, available_months
    )

    wide = to_wide(monthly_long)

    # Percent-change analytics (per-day-average basis, per service period).
    change_by_route: dict[str, pd.DataFrame] = {}
    if EXPORT_CHANGE_CHARTS:
        cleaned_long = clean_daily_avg(monthly_long, flags)
        systemwide_by_sp: dict[str, pd.Series] | None = None
        if INCLUDE_SYSTEMWIDE_COMPARISON:
            is_fixed = [
                key in fixed_keys
                for key in zip(
                    monthly_long["route"], monthly_long["period_dt"], monthly_long["service_period"]
                )
            ]
            systemwide_by_sp = compute_systemwide_perday_by_sp(
                raw_all, holiday_counts, monthly_long[is_fixed]
            )
        for route in routes:
            change_by_route[route] = compute_route_change(
                route, cleaned_long, systemwide_by_sp, expected_months, holiday_counts
            )

    for route in routes:
        export_route(route, monthly_long, wide, flags, change_by_route.get(route), change_dates)

    combined_dir = OUTPUT_ROOT / "_combined"
    combined_dir.mkdir(parents=True, exist_ok=True)
    monthly_long.to_csv(combined_dir / "all_routes_monthly_long.csv", index=False)
    wide.to_csv(combined_dir / "all_routes_monthly_wide.csv", index=False)
    flags.to_csv(combined_dir / "all_routes_outage_flags.csv", index=False)
    if change_by_route:
        pd.concat(change_by_route.values(), ignore_index=True).to_csv(
            combined_dir / "all_routes_yoy_percent_change.csv", index=False
        )
    else:
        (combined_dir / "all_routes_yoy_percent_change.csv").unlink(missing_ok=True)


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Run the end-to-end workflow.

    Returns:
        Process exit code: 0 on success, 1 on failure (including a workbook the
        run would have to guess about), 2 if a CONFIGURATION value is still a
        placeholder or cannot be used.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    _DEFAULT_DATA_ROOT = r"Path\To\Your\Input_Folder"
    _DEFAULT_OUTPUT_ROOT = r"Path\To\Your\Output_Folder"
    if str(DATA_ROOT) == _DEFAULT_DATA_ROOT or str(OUTPUT_ROOT) == _DEFAULT_OUTPUT_ROOT:
        logging.warning(
            "File paths are still set to their defaults. Update DATA_ROOT and "
            "OUTPUT_ROOT in the CONFIGURATION section before running."
        )
        return 2

    try:
        routes = resolve_routes()
        holidays = resolve_holidays()
        windows = parse_time_windows(TIME_WINDOWS)
        exclusions = parse_decline_exclusions(EXCLUDE_FROM_DECLINE_FLAGS)
        check_decline_settings()
    except SettingsError as exc:
        logging.error("Configuration error: %s", exc)
        return 2

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

    try:
        start_bound = parse_month_bound(START_MONTH)
        end_bound = parse_month_bound(END_MONTH)
    except ValueError as exc:
        logging.error(
            "START_MONTH / END_MONTH must be blank or 'Mon-YYYY' (e.g. 'Jan-2024'): %s", exc
        )
        return 1
    if start_bound is not None and end_bound is not None and start_bound > end_bound:
        logging.error("START_MONTH (%s) is after END_MONTH (%s).", START_MONTH, END_MONTH)
        return 1

    logging.info("Discovering workbooks under %s", DATA_ROOT)
    try:
        scan = discover_workbooks(DATA_ROOT)
    except WorkbookError as exc:
        logging.error("%s", exc)
        return 1
    workbooks = scan.workbooks
    if not workbooks:
        logging.warning("No workbooks matched '%s' under %s.", WORKBOOK_GLOB, DATA_ROOT)
    else:
        logging.info("Discovered %d workbook(s).", len(workbooks))

    available_months = {parse_month(k) for k in workbooks}

    # Resolve the requested window. A blank bound falls back to the earliest /
    # latest workbook on disk so the expected-month grid (and its missing-month
    # warnings) cover exactly the data that is available.
    start_dt = start_bound if start_bound is not None else min(available_months, default=None)
    end_dt = end_bound if end_bound is not None else max(available_months, default=None)
    if start_dt is None or end_dt is None:
        logging.warning("No workbooks available to define a date range; nothing to export.")
        return 1

    expected_months = month_range(start_dt, end_dt)
    change_dates = load_service_change_dates(SERVICE_CHANGES_CSV, start_dt, end_dt)

    periods = periods_in_range(workbooks, start_bound, end_bound)
    start_label = (
        START_MONTH if start_bound is not None else format_month(start_dt) + " (earliest on disk)"
    )
    end_label = END_MONTH if end_bound is not None else format_month(end_dt) + " (latest on disk)"
    if not periods:
        logging.warning("No discovered workbooks fall in %s..%s.", start_label, end_label)
    else:
        logging.info("Processing %d period(s): %s..%s", len(periods), start_label, end_label)

    # Read every route once; the all-route tables, the route subset and the
    # systemwide comparison are all derived from this single read.
    try:
        raw_all = load_raw(workbooks, periods)
    except WorkbookError as exc:
        logging.error("%s", exc)
        return 1

    holiday_counts = weekday_holiday_counts(holidays)
    if holiday_counts:
        logging.info(
            "Weekday holidays removed from the weekday day count for %d month(s); "
            "their boardings stay in the total.",
            len(holiday_counts),
        )

    service_days = export_all_routes(raw_all, periods, holiday_counts, windows, exclusions)
    details = run_details(scan, periods, routes, holidays, service_days)

    if not routes:
        logging.info("ROUTES and ROUTES_FILE list no routes; no route folders were written.")
    else:
        unmatched = sorted(set(routes) - set(raw_all["ROUTE_NAME"]))
        if unmatched:
            logging.warning(
                "Route(s) in ROUTES/ROUTES_FILE found in no workbook in range: %s",
                ", ".join(unmatched),
            )
        export_routes(
            routes, raw_all, expected_months, available_months, holiday_counts, change_dates
        )

    if not write_run_log(OUTPUT_ROOT, details) and REQUIRE_RUN_LOG:
        logging.error(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to "
            "suppress this error when a sidecar file is genuinely impossible."
        )
        return 1

    logging.info("Done. Outputs written to: %s", OUTPUT_ROOT)
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
