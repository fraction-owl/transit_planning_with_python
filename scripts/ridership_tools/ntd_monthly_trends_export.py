"""Summarize NTD monthly ridership for all or selected routes (config-driven).

The script exports monthly totals, per-day averages and trend plots by route and
service period. It reads the reporting month from each workbook's filename.

Prepare the input folder:
    1. Work on copies. Keep one approved .xlsx file per month in DATA_ROOT.
       Include one full or abbreviated month and a four-digit year in the name
       (for example, September 2031.xlsx or Sep 2031.xlsx).
    2. Paste the monthly detail as values into one worksheet. If the source has
       separate day types, stack their rows under one header. If it already has
       a combined table, use that table alone.
    3. Put column names in row 1. Rename equivalent fields to ROUTE_NAME (route
       ID), SERVICE_PERIOD (Weekday, Saturday or Sunday), MTH_BOARD (total
       boardings for the row) and DAYS (service days covered by the row).
    4. Remove report titles, repeated headers, footer calculations, subtotals,
       grand totals and duplicate records. Keep separate schedule rows covering
       different days. A route up to 0.05 service day over the calendar month
       triggers a warning. Larger overages and duplicate rows stop the run.
       Rows with only one populated cell or a ROUTE_NAME of Total, Subtotal
       or Grand Total are skipped with a warning. Blank rows are ignored.

The console summarizes reported problems and gaps between the first and last
months a route reports each service period. The flag CSVs retain every missing
combination, including day types a route never reports. Missing workbooks are
reported separately. Optional manual corrections use the same scope as warnings.

Inputs:
    - DATA_ROOT: monthly NTD ridership workbooks with ROUTE_NAME,
      SERVICE_PERIOD, MTH_BOARD, and DAYS columns.
    - SERVICE_CHANGES_CSV (optional): the service_changes.csv written by
      scripts/field_tools/gtfs_service_change_dates.py; run that script on your GTFS
      feed archive first to mark each change date on the plots.

Outputs:
    Per route (folder: OUTPUT_ROOT/route_<ROUTE>/):
    - monthly_long.csv (month x service_period rows)
    - monthly_wide.csv (one row per month; totals + averages columns)
    - outage_flags.csv
    - yoy_percent_change.csv (per-day-average YoY metrics; when enabled)
    - plots/monthly_totals.png and plots/daily_averages.png
    - plots/yoy_percent_change.png (when enabled): one panel per service period with
      raw YoY points, a rolling-mean line, and an optional systemwide comparison. The
      weekday series can drop holidays from its day count (see HOLIDAYS).

    Combined (folder: OUTPUT_ROOT/_combined/): all_routes_monthly_long.csv,
    all_routes_monthly_wide.csv, all_routes_outage_flags.csv and
    all_routes_yoy_percent_change.csv, the per-route tables stacked across routes.

    Systemwide (folder OUTPUT_ROOT/_combined/plots/): monthly_totals.png,
    daily_averages.png and, when enabled and comparable, yoy_percent_change.png.
    These use all eligible routes, even when ROUTES limits individual exports.

    Plus ntd_route_trends_runlog.txt in OUTPUT_ROOT: a run-log sidecar
    capturing the verbatim CONFIGURATION block.

Typical usage:
    Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
    Pro's Python window, or a Jupyter notebook.

Notes:
    Service change markers are the dates gtfs_service_change_dates.py found in the GTFS
    calendars, when the weekly service pattern changes across the system. They are not
    confirmed changes to the plotted route, and a pick that changes only trip times
    under the same service_ids is missed. A lasting change shows in the YoY points for
    about 12 months, until both years compared fall after it.
"""

from __future__ import annotations

import calendar
import logging
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.axes import Axes

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

DATA_ROOT: Final[Path] = Path(r"Path\To\Your\Input_Folder")  # monthly workbooks
OUTPUT_ROOT: Final[Path] = Path(r"Path\To\Your\Output_Folder")

# Glob used to discover workbooks under DATA_ROOT (non-recursive). Switch to
# DATA_ROOT.rglob if the monthly files live in dated subfolders.
WORKBOOK_GLOB: Final[str] = "*.xlsx"

# Requested overall date range (inclusive month starts), as "Mon-YYYY".
#
# Leave either bound BLANK ("") to make it dynamic: an empty START_MONTH starts
# at the earliest workbook on disk, an empty END_MONTH ends at the latest, and
# leaving both blank uses whatever is in DATA_ROOT with no clamping. Set a bound
# explicitly whenever you need control over the window (e.g. to flag a month
# whose workbook has not landed yet).
START_MONTH: Final[str] = ""
END_MONTH: Final[str] = ""

# Routes to export (empty exports every route found in the workbooks, except
# rows matching SYSTEMWIDE_EXCLUDE_ROUTES_REGEX and rows with no route name).
ROUTES: Final[list[str]] = []  # e.g. ["101", "202"]

# Service periods expected.
SERVICE_PERIODS: Final[list[str]] = ["Weekday", "Saturday", "Sunday"]

# Prompt users to manually override missing/zero values.
PROMPT_FOR_FIXES: Final[bool] = False

# -----------------------------------------------------------------------------
#  Percent-change ("trend") charts
# -----------------------------------------------------------------------------

# Export the route and systemwide percent-change charts in addition to the totals/averages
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
# before the systemwide aggregation, guarding against subtotal / grand-total /
# non-fixed-route rows that would otherwise double-count. When ROUTES is empty they
# get no per-route outputs either; a route listed in ROUTES is always exported.
# Set to "" to disable the guard.
SYSTEMWIDE_EXCLUDE_ROUTES_REGEX: Final[str] = r"^(TOTAL|TOTALS|SYSTEM|SYSTEMWIDE|ALL|GRANDTOTAL)$"

# Weekday holidays to subtract from the WEEKDAY service-day count before its YoY is
# computed (mirrors ntd_monthly_summary.py). NTD counts a holiday weekday as an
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
HOLIDAYS: Final[list[datetime]] = []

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
SERVICE_DAY_TOLERANCE: Final[float] = 0.05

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


def discover_workbooks(data_root: Path) -> dict[str, Path | None]:
    """Map each month to one workbook. Keep ambiguous months in the index as None."""
    candidates: dict[str, list[Path]] = {}
    for path in sorted(data_root.glob(WORKBOOK_GLOB)):
        if path.name.startswith("~$"):
            continue
        period = parse_filename_period(path.name)
        if period is None:
            logging.warning(
                "Skipping '%s'. Use one month and one four-digit year in the filename "
                "(for example, Sep 2031.xlsx).",
                path.name,
            )
            continue
        candidates.setdefault(period, []).append(path)

    found: dict[str, Path | None] = {}
    for period, paths in candidates.items():
        if len(paths) > 1:
            logging.warning(
                "Multiple workbooks for %s: %s. Keep only the approved copy in DATA_ROOT.",
                period,
                ", ".join(p.name for p in paths),
            )
            found[period] = None
        else:
            found[period] = paths[0]
    return found


def periods_in_range(
    workbooks: dict[str, Path | None],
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
# IO + TRANSFORM
# =============================================================================


def skip_report_rows(df: pd.DataFrame, source: str) -> pd.DataFrame:
    """Warn and skip one-cell rows and labeled totals before filtering route detail."""
    present = df.apply(lambda col: col.astype("string").str.contains(r"\S", na=False))
    populated = present.sum(axis=1)
    routes = df["ROUTE_NAME"].astype("string").str.replace(r"\s+", "", regex=True).str.upper()
    totals = routes.str.fullmatch(r"(?:SUB|GRAND)?TOTALS?:?", na=False)
    single = populated.eq(1) & ~totals
    for mask, reason in ((totals, "total or subtotal label"), (single, "only one populated cell")):
        if mask.any():
            rows = ", ".join(str(i + 2) for i in df.index[mask])
            logging.warning(
                "%s skipped Excel rows %s (%s). Remove report rows or complete missing detail "
                "and rerun.",
                source,
                rows,
                reason,
            )
    # Keep original indices for any later Excel row numbers. Blank rows are harmless.
    return df.loc[populated.gt(1) & ~totals]


def read_month_workbook(period: str, path: Path) -> pd.DataFrame:
    """Read the only worksheet and return normalized detail rows for all routes."""
    if not path.exists():
        logging.warning("Workbook missing on disk: %s (period=%s)", path, period)
        return pd.DataFrame()

    try:
        with pd.ExcelFile(path) as book:
            if len(book.sheet_names) != 1:
                logging.error(
                    "'%s' has %d worksheets. Copy the combined monthly detail into a "
                    "single-sheet .xlsx file. Leave out summaries and totals.",
                    path.name,
                    len(book.sheet_names),
                )
                return pd.DataFrame()
            df = pd.read_excel(book, sheet_name=0)
    except Exception:
        logging.exception(
            "Cannot read '%s' for %s. Check file access and save a readable .xlsx copy.",
            path.name,
            period,
        )
        return pd.DataFrame()

    df = normalise_columns(df)

    missing = [c for c in REQUIRED_COLS if c not in df.columns]
    if missing:
        logging.error(
            "'%s' is missing columns in row 1: %s. Remove report titles above the "
            "header and rename equivalent columns to the listed names.",
            path.name,
            ", ".join(missing),
        )
        return pd.DataFrame()
    df = skip_report_rows(df, f"{period}: {path.name!r}")
    if df.empty:
        logging.error("'%s' has no detail rows. Add route detail starting in row 2.", path.name)
        return pd.DataFrame()

    out = df.copy()
    out["ROUTE_NAME"] = out["ROUTE_NAME"].apply(normalise_route)
    out["SERVICE_PERIOD"] = out["SERVICE_PERIOD"].apply(normalise_service_period)
    # Compare all source columns before numeric conversion. Separate schedules can
    # legitimately have the same route, service period, boardings and days.
    detail = (
        df["ROUTE_NAME"].notna()
        & out["ROUTE_NAME"].ne("")
        & out["SERVICE_PERIOD"].isin(SERVICE_PERIODS)
    )
    repeated = df.duplicated(keep=False) & detail
    if repeated.any():
        # Row 1 contains the headers and the DataFrame index starts at zero.
        rows = ", ".join(str(i + 2) for i in df.index[repeated])
        logging.error(
            "'%s' has duplicate detail records in Excel rows %s. Check for a repeated "
            "paste and keep one copy of each record.",
            path.name,
            rows,
        )
        return pd.DataFrame()

    # Converted after normalise_columns so a "Mth Board" header is caught too;
    # text such as "1,234" becomes a number and anything unparseable is blank.
    for col in ("MTH_BOARD", "DAYS"):
        out[col] = out[col].map(safe_float).astype(float)

    # Count operating days per route across schedules and service periods.
    month = parse_month(period)
    limit = calendar.monthrange(month.year, month.month)[1]
    days = out.loc[detail].groupby("ROUTE_NAME")["DAYS"].sum(min_count=1)
    # Compare at fixed precision so floating-point noise cannot move the cutoff.
    overage = (days - limit).round(9)
    minor = days[(overage > 0) & (overage <= SERVICE_DAY_TOLERANCE)]
    if not minor.empty:
        details = ", ".join(f"{route} ({total:g} days)" for route, total in minor.items())
        logging.warning(
            "%s: %s has %d calendar days. Check DAYS for routes %s. "
            "Overage within %g day. Using reported DAYS unchanged.",
            path.name,
            period,
            limit,
            details,
            SERVICE_DAY_TOLERANCE,
        )
    excessive = days[overage > SERVICE_DAY_TOLERANCE]
    if not excessive.empty:
        for route, total in excessive.items():
            logging.error(
                "'%s': route %s has %g service days, but %s has only %d calendar days. "
                "Check DAYS for duplicate or overlapping schedules.",
                path.name,
                route,
                total,
                period,
                limit,
            )
        return pd.DataFrame()

    out["period"] = period
    out["period_dt"] = month
    return out


def load_raw(workbooks: dict[str, Path | None], periods: list[str]) -> pd.DataFrame:
    """Load all months in `periods`, filtered to configured service periods.

    Every route is retained (not just ROUTES) so the systemwide comparison can
    be derived from the same read; the route subset is filtered downstream.
    """
    frames: list[pd.DataFrame] = []
    sp_set = set(SERVICE_PERIODS)

    for period in periods:
        path = workbooks.get(period)
        if path is None:
            continue
        df = read_month_workbook(period, path)
        if df.empty:
            continue

        df = df[df["SERVICE_PERIOD"].isin(sp_set)].copy()
        if df.empty:
            logging.error(
                "'%s' has no matching rows. Check SERVICE_PERIOD against %s.",
                path.name,
                ", ".join(SERVICE_PERIODS),
            )
            continue

        frames.append(df)
        logging.info("Loaded %s: %d rows kept", period, len(df))

    if not frames:
        return pd.DataFrame(columns=[*REQUIRED_COLS, "period", "period_dt"])

    return pd.concat(frames, ignore_index=True)


def resolve_routes(raw: pd.DataFrame) -> list[str]:
    """Return the routes to export: ROUTES, or every route in ``raw`` if it is empty.

    When ROUTES is empty, names matching SYSTEMWIDE_EXCLUDE_ROUTES_REGEX and
    blank names (which :func:`normalise_route` turns into "" or "NAN") are left
    out, since they are not routes.
    """
    if ROUTES:
        return list(ROUTES)
    if raw.empty:
        return []
    names = set(raw["ROUTE_NAME"].dropna().astype(str)) - {"", "NAN"}
    if SYSTEMWIDE_EXCLUDE_ROUTES_REGEX.strip():
        pat = re.compile(SYSTEMWIDE_EXCLUDE_ROUTES_REGEX, re.IGNORECASE)
        names = {name for name in names if not pat.fullmatch(name)}
    return sorted(names)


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

    Shared by :func:`flag_outages` and the systemwide baseline so both apply
    the same rules. ntd_monthly_summary.py holds a copy, so both scripts flag
    the same entries. Change the two together.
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
) -> tuple[pd.DataFrame, set[tuple[str, datetime, str]]]:
    """Aggregate raw rows to monthly-long and reindex to a full grid.

    Returns:
        monthly_long: one row per (route, period_dt, service_period)
        observed_keys: set of (route, period_dt, service_period) observed in raw aggregates
    """
    routes = resolve_routes(raw)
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
    *,
    log_warnings: bool = True,
) -> pd.DataFrame:
    """Flag missing/zero/suspicious values, and log warnings.

    Args:
        monthly_long: The reindexed monthly-long grid.
        expected_months: Every month-start in the requested range.
        observed_keys: (route, period_dt, service_period) tuples seen in the data.
        available_months: Month-starts for which a workbook was discovered on
            disk; an expected month not in this set is flagged as having no
            workbook.
        log_warnings: Suppress preliminary output while collecting manual fixes.
    """
    flags: list[dict[str, Any]] = []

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

    if log_warnings:
        review = flags_for_review(out, observed_keys, available_months)
        log_outage_summary(review, expected_months, available_months)
    return out


def flags_for_review(
    flags: pd.DataFrame,
    observed_keys: set[tuple[str, datetime, str]],
    available_months: set[datetime],
) -> pd.DataFrame:
    """Keep reported problems and interior gaps, leaving the complete CSV intact."""
    bounds: dict[tuple[str, str], tuple[datetime, datetime]] = {}
    for route, dt, sp in observed_keys:
        first, last = bounds.get((route, sp), (dt, dt))
        bounds[route, sp] = min(first, dt), max(last, dt)

    # A missing workbook warrants a single warning, not one per route and day type.
    months = {format_month(dt): dt for dt in available_months}

    def interior(route: str, period: str, sp: str) -> bool:
        span = bounds.get((route, sp))
        return span is not None and period in months and span[0] < months[period] < span[1]

    keep = [
        flag != "missing_service_period" or interior(route, period, sp)
        for route, period, sp, flag in flags[
            ["route", "period", "service_period", "flag"]
        ].itertuples(index=False, name=None)
    ]
    return flags.loc[keep]


def log_outage_summary(
    review: pd.DataFrame, expected_months: list[datetime], available_months: set[datetime]
) -> None:
    """Summarize the final flags once, with a few examples and the full report location."""
    missing = [format_month(dt) for dt in expected_months if dt not in available_months]
    if missing:
        logging.warning("No workbook for expected months: %s", ", ".join(missing))
    for flag, group in review.groupby("flag", sort=False):
        examples = group[["route", "period", "service_period"]].head(3)
        logging.warning(
            "%s (entries=%d, routes=%d): %s%s. See _combined/all_routes_outage_flags.csv.",
            flag,
            len(group),
            group["route"].nunique(),
            ", ".join(f"{r} {m} {sp}" for r, m, sp in examples.itertuples(index=False)),
            " and more" if len(group) > len(examples) else "",
        )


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
    """Count weekday holidays per ``Mon-YYYY`` month (matches ntd_monthly_summary).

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

    Matches ``summarize_service_days`` in ntd_monthly_summary.py. The most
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
    with at least one entry are checked. ntd_monthly_summary.py holds a copy, so
    both scripts find the same gaps. Change the two together.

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


def systemwide_monthly(
    raw_all: pd.DataFrame, fixed_entries: pd.DataFrame | None = None
) -> pd.DataFrame:
    """Build totals and daily averages over all eligible routes, before holiday adjustments.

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
    it is from the route YoY math. A warning summarizes possible undercounts
    by service period, with examples of flagged entries and reporting gaps
    between observed months. A second warning follows when omitted routes carried
    at least SYSTEMWIDE_MISSING_SHARE_WARN_PCT of the service period's
    boardings in the nearest months they reported (see :func:`_nearby_share`).
    """
    if raw_all.empty:
        return pd.DataFrame()
    keys = ["route", "period_dt", "service_period"]
    entries = aggregate_entries(raw_all)
    # Match the blank names skipped by resolve_routes, independent of ROUTES.
    entries = entries[~entries["route"].isin(["", "NAN"])]
    if fixed_entries is not None and not fixed_entries.empty:
        fixes = fixed_entries[[*keys, "mth_board", "days"]].assign(missing_value_rows=0)
        entries = pd.concat([entries, fixes], ignore_index=True).drop_duplicates(keys, keep="last")
    for col in ("mth_board", "days"):
        entries[col] = pd.to_numeric(entries[col], errors="coerce")
    if SYSTEMWIDE_EXCLUDE_ROUTES_REGEX.strip():
        pat = re.compile(SYSTEMWIDE_EXCLUDE_ROUTES_REGEX, re.IGNORECASE)
        excluded = entries["route"].astype(str).str.fullmatch(pat)
        if excluded.any():
            logging.info(
                "Systemwide guard excluded %d row(s) for routes: %s",
                int(excluded.sum()),
                ", ".join(sorted(entries.loc[excluded, "route"].astype(str).unique())),
            )
        entries = entries[~excluded]
    if entries.empty:
        return pd.DataFrame()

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
    for sp in SERVICE_PERIODS:
        affected = sorted(dt for day, dt in missing if day == sp)
        if not affected:
            continue
        examples = []
        for dt in affected[:3]:
            omitted = sorted(missing[sp, dt])
            names = ", ".join(f"{r} ({why})" for r, why in omitted[:3])
            examples.append(f"{format_month(dt)}: {names}" + (", ..." if len(omitted) > 3 else ""))
        logging.warning(
            "Systemwide %s %s. Ridership may be understated in %d %s.",
            sp,
            "; ".join(examples),
            len(affected),
            "month" if len(affected) == 1 else "months",
        )
    for (sp, dt), routes in sorted(missing.items()):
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

    if valid.empty:
        return pd.DataFrame()
    totals = valid.groupby(["service_period", "period_dt"], as_index=False).agg(
        mth_board=("mth_board", "sum"), days=("days", month_service_days)
    )
    totals["daily_avg"] = totals["mth_board"] / totals["days"]
    totals["period"] = totals["period_dt"].map(format_month)
    totals["route"] = "SYSTEMWIDE"
    return totals


def daily_levels_by_sp(
    monthly: pd.DataFrame, holiday_counts: dict[str, int]
) -> dict[str, pd.Series]:
    """Return the daily levels used by both the systemwide chart and route comparisons."""
    if monthly.empty:
        return {}
    levels: dict[str, pd.Series] = {}
    for sp in SERVICE_PERIODS:
        part = monthly[monthly["service_period"] == sp].set_index("period_dt")
        if not part.empty:
            levels[sp] = (
                weekday_holiday_free_level(part, holiday_counts)
                if sp == "Weekday" and holiday_counts
                else part["daily_avg"]
            )
    return levels


def compute_systemwide_perday_by_sp(
    raw_all: pd.DataFrame,
    holiday_counts: dict[str, int],
    fixed_entries: pd.DataFrame | None = None,
) -> dict[str, pd.Series]:
    """Compute holiday-adjusted systemwide daily levels from raw workbooks."""
    return daily_levels_by_sp(systemwide_monthly(raw_all, fixed_entries), holiday_counts)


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

    levels = daily_levels_by_sp(cleaned_long[cleaned_long["route"] == route], holiday_counts)
    for sp in SERVICE_PERIODS:
        spl = sp.lower()
        yoy = monthly_yoy_pct(levels.get(sp, pd.Series(dtype=float)), expected_months)
        out[f"{spl}_yoy_pct"] = yoy
        out[f"{spl}_yoy_rolling_pct"] = rolling_mean_yoy(yoy)

        if systemwide_by_sp and sp in systemwide_by_sp:
            sys_yoy = monthly_yoy_pct(systemwide_by_sp[sp], expected_months)
            out[f"{spl}_sys_rolling_pct"] = rolling_mean_yoy(sys_yoy)

    # ArcGIS Pro can ship pandas versions older than 1.5, which lack reset_index(names=...).
    out = out.rename_axis("period_dt").reset_index()
    out.insert(0, "route", route)
    out.insert(2, "period", out["period_dt"].apply(format_month))
    return out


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


def chart_subject(route: str) -> str:
    """Label the whole system without presenting it as a route."""
    return "Systemwide" if route == "SYSTEMWIDE" else f"Route {route}"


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

    for sp in SERVICE_PERIODS:
        col = f"{sp.lower()}_total"
        if col in df.columns:
            plt.plot(
                x,
                df[col],
                marker=PLOT_STYLE["marker"],
                linestyle=PLOT_STYLE["linestyle"],
                label=sp,
                color=_SP_STYLE[sp]["color"],
            )

    draw_service_changes(plt.gca(), change_dates)

    plt.title(f"Monthly Ridership Totals – {chart_subject(route)}")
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

    for sp in SERVICE_PERIODS:
        col = f"{sp.lower()}_avg"
        if col in df.columns:
            plt.plot(
                x,
                df[col],
                marker=PLOT_STYLE["marker"],
                linestyle=PLOT_STYLE["linestyle"],
                label=sp,
                color=_SP_STYLE[sp]["color"],
            )

    draw_service_changes(plt.gca(), change_dates)

    plt.title(f"Per-Day Ridership Averages – {chart_subject(route)}")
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
        logging.info("No YoY data to plot for %s. Skipping change chart.", chart_subject(route))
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

    fig.suptitle(f"Year-over-Year % Change – {chart_subject(route)}")
    fig.tight_layout()
    fig.savefig(out_path, dpi=PLOT_STYLE["dpi"])
    plt.close(fig)


def plot_systemwide(
    combined_dir: Path,
    monthly: pd.DataFrame,
    expected_months: list[datetime],
    holiday_counts: dict[str, int],
    change_dates: Sequence[datetime],
) -> None:
    """Mirror route charts without a comparison band or gaps joined across missing months."""
    if monthly.empty:
        logging.warning("No eligible systemwide data. Skipping systemwide charts.")
        for name in ("monthly_totals", "daily_averages", "yoy_percent_change"):
            (combined_dir / "plots" / f"{name}.png").unlink(missing_ok=True)
        return

    # Keep absent months blank so a line cannot bridge a missing workbook.
    wide = to_wide(monthly).set_index("period_dt").reindex(expected_months).reset_index()
    wide["route"] = "SYSTEMWIDE"
    plot_route_totals(combined_dir, "SYSTEMWIDE", wide, change_dates)
    plot_route_avgs(combined_dir, "SYSTEMWIDE", wide, change_dates)
    if EXPORT_CHANGE_CHARTS:
        change = compute_route_change("SYSTEMWIDE", monthly, None, expected_months, holiday_counts)
        plot_route_change(combined_dir, "SYSTEMWIDE", change, change_dates)
    else:
        (combined_dir / "plots" / "yoy_percent_change.png").unlink(missing_ok=True)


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


def resolve_source_file() -> Path | None:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


def write_run_log(output_dir: Path) -> bool:
    """Write a run log of the configuration block into *output_dir*.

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
# MAIN
# =============================================================================


def main() -> int:
    """Run the end-to-end subset workflow.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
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
    workbooks = discover_workbooks(DATA_ROOT)
    if not workbooks:
        logging.warning("No workbooks matched '%s' under %s.", WORKBOOK_GLOB, DATA_ROOT)
    else:
        logging.info("Discovered %d month(s).", len(workbooks))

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

    # Read every route once; the route subset and the systemwide comparison are
    # both derived from this single read.
    raw_all = load_raw(workbooks, periods)
    loaded = set(raw_all["period"])
    rejected = [period for period in periods if period not in loaded]
    if rejected or not loaded:
        logging.error(
            "No new trends written. Unloaded months: %s. Fix the issues above and rerun. "
            "See 'Prepare the input folder' at the top of this script.",
            ", ".join(rejected) or "no files in range",
        )
        return 1
    routes = resolve_routes(raw_all)
    if not routes:
        logging.error("ROUTES is empty and no routes were found in the workbooks.")
        return 1
    logging.info("Exporting %d route(s).", len(routes))
    raw = raw_all[raw_all["ROUTE_NAME"].isin(set(routes))].copy()

    monthly_long, observed_keys = aggregate_monthly_long(raw, expected_months)
    flags = flag_outages(
        monthly_long, expected_months, observed_keys, available_months, log_warnings=False
    )
    review = flags_for_review(flags, observed_keys, available_months)
    fixed_keys: set[tuple[str, datetime, str]] = set()
    if PROMPT_FOR_FIXES and not review.empty:
        updated, fixed_keys = apply_manual_fixes(monthly_long, review)
        if fixed_keys or not updated.equals(monthly_long):
            monthly_long = updated
            observed_keys |= fixed_keys
            flags = flag_outages(
                monthly_long, expected_months, observed_keys, available_months, log_warnings=False
            )
            review = flags_for_review(flags, observed_keys, available_months)
    log_outage_summary(review, expected_months, available_months)

    wide = to_wide(monthly_long)

    # Build the system once from every route, including corrections to selected routes.
    fixes = None
    if fixed_keys:
        keys = zip(monthly_long["route"], monthly_long["period_dt"], monthly_long["service_period"])
        fixes = monthly_long.loc[[key in fixed_keys for key in keys]]
    system = systemwide_monthly(raw_all, fixes)
    holiday_counts = weekday_holiday_counts(HOLIDAYS) if EXPORT_CHANGE_CHARTS else {}

    # Percent-change analytics (per-day-average basis, per service period).
    change_by_route: dict[str, pd.DataFrame] = {}
    if EXPORT_CHANGE_CHARTS:
        cleaned_long = clean_daily_avg(monthly_long, flags)
        if holiday_counts:
            logging.info(
                "Weekday holidays removed from the day count for %d month(s); "
                "their boardings stay in the total.",
                len(holiday_counts),
            )
        systemwide_by_sp: dict[str, pd.Series] | None = None
        if INCLUDE_SYSTEMWIDE_COMPARISON:
            systemwide_by_sp = daily_levels_by_sp(system, holiday_counts)
        for route in routes:
            change_by_route[route] = compute_route_change(
                route, cleaned_long, systemwide_by_sp, expected_months, holiday_counts
            )

    for route in routes:
        export_route(route, monthly_long, wide, flags, change_by_route.get(route), change_dates)

    combined_dir = OUTPUT_ROOT / "_combined"
    combined_dir.mkdir(parents=True, exist_ok=True)
    plot_systemwide(combined_dir, system, expected_months, holiday_counts, change_dates)
    monthly_long.to_csv(combined_dir / "all_routes_monthly_long.csv", index=False)
    wide.to_csv(combined_dir / "all_routes_monthly_wide.csv", index=False)
    flags.to_csv(combined_dir / "all_routes_outage_flags.csv", index=False)
    if change_by_route:
        pd.concat(change_by_route.values(), ignore_index=True).to_csv(
            combined_dir / "all_routes_yoy_percent_change.csv", index=False
        )
    else:
        (combined_dir / "all_routes_yoy_percent_change.csv").unlink(missing_ok=True)

    if not write_run_log(OUTPUT_ROOT) and REQUIRE_RUN_LOG:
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
