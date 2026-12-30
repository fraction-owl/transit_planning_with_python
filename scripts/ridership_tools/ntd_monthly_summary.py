r"""Analyze NTD monthly ridership with in-script settings, a text config or a previous run log.

External files use INI sections, read as data by Python's configparser.
Requires Python 3.9+, pandas and an Excel engine such as openpyxl.
Relative paths use the working directory in manual mode and the config file's
directory in file mode. Replay retains that directory even if the log moves.
Run-log input creates a new timestamped output folder beside the recorded output
folder, preserving the earlier results. The workbooks themselves must still exist.

Outputs:
    Master CSV, monthly workbook, route summaries, service-type summaries,
    trend flags, data-quality flags (outage_flags.csv), and time-window folders.
    This script makes no charts; route ridership charts come from
    ntd_monthly_trends_export.py.
    The run log records the loaded configuration text and resolved paths. Optional
    garage assignments add metadata to detailed data and route summaries.

Trend flags:
    NegativeTrendFlags.txt compares weekday average boardings and passengers per
    revenue hour, trip and revenue mile with the same calendar month a year ago.
    By default each of the latest two months must be down at least 10% on the
    same metric. This requires 14 calendar months of history (13 for one month).
    Only the paired months need data. Missing or excluded comparisons are listed
    separately. Older configs and run logs use this same year-over-year test.
    The old rolling_window and min_coverage settings are ignored.

Typical usage:
    In MANUAL mode, set DATA_ROOT and OUTPUT_DIR below. Use filenames with
    one English month (full or abbreviated) and year, e.g. August 2030.xlsx.
    Set CONFIG_MODE to FILE or RUN_LOG to use CONFIG_PATH. An explicit path
    passed to main() or --config overrides the mode and accepts either format.

        python ntd_monthly_summary.py
        python ntd_monthly_summary.py --config "C:\reports\ntd_monthly_config.txt"
        python ntd_monthly_summary.py --config "C:\reports\ntd_monthly_summary_runlog.txt"
        python ntd_monthly_summary.py --validate-config

    From a notebook or ArcGIS Python window:
        import ntd_monthly_summary as ntd
        ntd.main(r"C:\reports\ntd_monthly_config.txt")

Prepare one workbook per month:
    Copy the combined monthly detail as values into a new single-sheet .xlsx file.
    In a config file, use MMM-YYYY = filename.xlsx | worksheet name in [periods].
    Use * for the sole worksheet regardless of its name. Extra sheets, including
    hidden ones, stop the run in every mode.
    Put the column names in row 1 and keep only monthly detail rows. Remove report
    titles, repeated headers, totals and footer calculations. If the sheet already
    combines Weekday, Saturday and Sunday, do not append those rows again.
    Rows with only one populated cell or a ROUTE_NAME of Total, Subtotal
    or Grand Total are skipped with a warning. Blank rows are ignored.
    Keep distinct schedules that cover different days. A route up to 0.05 service
    day over the calendar month triggers a warning. Larger overages and duplicate
    rows stop the run.
    Use Weekday, Saturday or Sunday for SERVICE_PERIOD. Other values are logged
    and skipped. A month with no usable detail rows stops the run.

Notes:
    Blank, zero and negative values are flagged by the rules of
    ntd_monthly_trends_export.py. Rows are summed to one entry per route, month and
    service period, and an entry is flagged when a row lacks MTH_BOARD or DAYS,
    DAYS is 0, boardings are 0 on service days, or either value is negative.
    On service days, provide finite positive MTH_REV_HOURS, ASCH_TRIPS and
    REV_MILES, and finite nonnegative MTH_PASS_MILES. An invalid value in
    any schedule flags the entire route, month and service period.
    Flagged entries stay in the detailed CSVs and monthly workbook, named in their
    DATA_FLAGS column, and are listed in outage_flags.csv. They are left out of the
    route and service-type summaries, the service-day counts and the trend flags.
    A route with no entry for a service period in a month between months it
    reported one is listed as missing_service_period; totals over that month
    understate the route.
"""

from __future__ import annotations

import argparse
import calendar
import configparser
import logging
import math
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from io import StringIO
from pathlib import Path, PureWindowsPath
from typing import Any, Final, Iterable

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# MANUAL uses the settings below. FILE reads an INI-style .txt file.
# RUN_LOG replays an earlier summary log into a new timestamped folder.
CONFIG_MODE: Final[str] = "MANUAL"
CONFIG_PATH: Final[Path] = Path(r"Path\To\Your\Config_Folder") / "ntd_monthly_config.txt"

# MANUAL quick start: set these two folders and run. Keep one cleaned .xlsx
# per month in DATA_ROOT. Filenames such as "NTD Aug 2030.xlsx" work.
DATA_ROOT: Final[Path] = Path(r"Path\To\Your\Input_Folder")
OUTPUT_DIR: Final[Path] = Path(r"Path\To\Your\Output_Folder")

# Optional inclusive discovery bounds, e.g. "Jul-2030". Blank means unbounded.
START_MONTH: Final[str] = ""
END_MONTH: Final[str] = ""

# Optional report settings. Use complete months for time windows.
TIME_WINDOWS: Final[dict[str, str]] = {}  # {"FY31": "2030-07-01 | 2031-06-30"}
HOLIDAYS: Final[list[str]] = []  # ["2030-01-01"]
SERVICE_TYPES: Final[dict[str, str]] = {}  # {"local": "A1, A2"}
CORRIDORS: Final[dict[str, str]] = {}  # {"River": "A1, B1"}
GARAGE_ASSIGNMENTS: Final[dict[str, str]] = {}  # {"North": "A1, A2"}
EXCLUDE_DATA: Final[dict[str, str]] = {}  # {"Aug-2030": "A1, A2"} or {"Aug-2030": "*"}
# Minimum year-over-year drop in each required month. Set REQUIRE_TWO_MONTHS
# to False to check just the latest month against the same month last year.
DECLINE_THRESH_PCT: Final[float] = 10.0
REQUIRE_TWO_MONTHS: Final[bool] = True
LOG_LEVEL: Final[str] = "INFO"
REQUIRE_RUN_LOG: Final[bool] = True

# === END CONFIG ===

RUN_LOG_TITLE: Final[str] = "NTD MONTHLY SUMMARY RUN LOG"
REPLAY_CONFIG_BEGIN: Final[str] = "# === BEGIN REPLAY CONFIG ==="
REPLAY_CONFIG_END: Final[str] = "# === END REPLAY CONFIG ==="

# Workbook schema and supported service periods belong to the analysis code.
REQUIRED_NUMERIC_COLS: Final[list[str]] = [
    "MTH_BOARD",
    "MTH_REV_HOURS",
    "MTH_PASS_MILES",
    "ASCH_TRIPS",
    "DAYS",
    "REV_MILES",
]
SERVICE_PERIODS: Final[list[str]] = ["Weekday", "Saturday", "Sunday"]
SERVICE_DAY_TOLERANCE: Final[float] = 0.05
MONTH_NAMES: Final[tuple[str, ...]] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
# Sections from configs and run logs written before this script stopped making
# charts. They are accepted, so old run logs still replay, and then ignored.
LEGACY_PLOT_SECTIONS: Final[frozenset[str]] = frozenset({"plots", "plot_style"})
# Data-quality flags, in the columns of ntd_monthly_trends_export.py's outage_flags.csv.
FLAGS_FILENAME: Final[str] = "outage_flags.csv"
FLAG_COLUMNS: Final[list[str]] = ["route", "period", "service_period", "flag", "mth_board", "days"]
# Flag for a route with no entry in a month between months it reported.
MISSING_FLAG: Final[str] = "missing_service_period"
# Column added to the detailed outputs: the row's entry flags, blank when clean.
DATA_FLAGS_COLUMN: Final[str] = "DATA_FLAGS"
# Flagged entries listed per flag in the log; the rest are counted.
MAX_LOGGED_ENTRIES: Final[int] = 10


@dataclass(frozen=True)
class PeriodSpec:
    """Workbook filename and source worksheet."""

    filename: str
    sheet: str


@dataclass(frozen=True)
class TimeWindow:
    """Inclusive whole-month span to aggregate."""

    label: str
    start: datetime
    end: datetime


@dataclass(frozen=True)
class AppConfig:
    """Parsed settings passed explicitly to the analysis functions."""

    source_path: Path
    source_text: str
    data_root: Path
    output_dir: Path
    periods: dict[str, PeriodSpec]
    time_windows: list[TimeWindow]
    holidays: list[datetime]
    service_types: dict[str, list[str]]
    corridors: dict[str, list[str]]
    garage_assignments: dict[str, list[str]]
    decline_thresh_pct: float
    require_two_months: bool
    exclude_data: dict[str, str | list[str]]
    log_level: int
    require_run_log: bool
    from_run_log: bool = False
    from_manual: bool = False
    config_base_dir: Path | None = None
    ignored_sections: tuple[str, ...] = ()
    ignored_trend_keys: tuple[str, ...] = ()

    @property
    def ordered_periods(self) -> list[str]:
        """Return catalogue months in chronological order."""
        return list(self.periods)

    @property
    def timeline(self) -> list[str]:
        """Keep absent catalogue months as gaps, not compressed time."""
        start = parse_period(self.ordered_periods[0])
        end = parse_period(self.ordered_periods[-1])
        return month_labels(start, end)


def month_labels(start: datetime, end: datetime) -> list[str]:
    """Return every calendar month in an inclusive range, using English labels."""
    months = pd.date_range(start, end, freq="MS")
    return [f"{MONTH_NAMES[d.month - 1]}-{d.year:04d}" for d in months]


class ConfigError(ValueError):
    """An invalid analyst-supplied setting."""


class CasePreservingConfigParser(configparser.ConfigParser):
    """Keep month keys, group labels, and option names exactly as written."""

    def optionxform(self, optionstr: str) -> str:
        """Return *optionstr* unchanged instead of lower-casing it."""
        return optionstr


def parse_period(value: str) -> datetime:
    """Parse an English MMM-YYYY month without relying on the host locale."""
    match = re.fullmatch(r"([A-Z][a-z]{2})-(\d{4})", value)
    if not match or match[1] not in MONTH_NAMES:
        raise ConfigError(f"Invalid period {value!r}; use MMM-YYYY, e.g. Jul-2024.")
    try:
        return datetime(int(match[2]), MONTH_NAMES.index(match[1]) + 1, 1)
    except ValueError as exc:
        raise ConfigError(f"Invalid period {value!r}: {exc}") from exc


def parse_date(value: str, context: str) -> datetime:
    """Read a strict ISO date and identify the offending setting on failure."""
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("use YYYY-MM-DD")
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ConfigError(f"{context}: invalid date {value!r}; use YYYY-MM-DD.") from exc


def split_list(value: str, context: str) -> list[str]:
    """Read a comma-separated list; an entirely blank value means no entries."""
    if not value.strip():
        return []
    items = [item.strip() for item in value.split(",")]
    if any(not item for item in items):
        raise ConfigError(f"{context}: empty list entry; remove the extra comma.")
    return items


def split_pair(value: str, context: str) -> tuple[str, str]:
    """Read exactly two nonempty pipe-separated values."""
    parts = [part.strip() for part in value.split("|")]
    if len(parts) != 2 or not all(parts):
        raise ConfigError(f"{context}: expected two nonempty values separated by |.")
    return parts[0], parts[1]


def normalize_route(value: str) -> str:
    """Match the workbook route normalization without converting IDs to numbers."""
    return re.sub(r"\.0$", "", value.strip().upper().replace(" ", ""))


def route_list(value: str, context: str) -> list[str]:
    """Read route IDs and reject duplicates after normalization."""
    routes = [normalize_route(item) for item in split_list(value, context)]
    if any(not re.fullmatch(r"[A-Z0-9][A-Z0-9_.-]*", route) for route in routes):
        raise ConfigError(f"{context}: route IDs must be unquoted letters/numbers, ., _, or -.")
    if len(routes) != len(set(routes)):
        raise ConfigError(f"{context}: duplicate route ID after normalization.")
    return routes


def read_groups(
    parser: configparser.ConfigParser, section: str, *, exclusive: bool
) -> dict[str, list[str]]:
    """Read classification lists, permitting corridor overlap only."""
    if not parser.has_section(section):
        return {}
    result: dict[str, list[str]] = {}
    assigned: dict[str, str] = {}
    for label, value in parser.items(section):
        if label.casefold() in {"unknown", "total"}:
            raise ConfigError(f"[{section}]: label {label!r} is reserved.")
        routes = route_list(value, f"[{section}] {label}")
        if not routes:
            raise ConfigError(f"[{section}] {label}: supply routes or remove this entry.")
        for route in routes:
            if exclusive and route in assigned:
                raise ConfigError(
                    f"[{section}]: route {route} appears in both {assigned[route]!r} and {label!r}."
                )
            assigned[route] = label
        result[label] = routes
    return result


def config_path(value: str, base: Path) -> Path:
    """Preserve Windows/UNC literals and resolve relative paths beside the config."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    if not value or "\n" in value or "\r" in value:
        raise ConfigError("[paths]: paths must be nonempty, single-line values.")
    windows = PureWindowsPath(value)
    if windows.drive and not windows.is_absolute():
        raise ConfigError(f"[paths]: drive-relative path {value!r} is ambiguous.")
    path = Path(value).expanduser()
    if path.is_absolute() or windows.is_absolute():
        return path
    return (base / path).resolve()


def extract_replay_config(text: str) -> tuple[str, dict[str, str]]:
    """Extract INI settings from a new log or the previous unmarked log format."""
    lines = text.splitlines()
    header = "CONFIGURATION (text loaded for this run)"
    if lines.count(header) != 1:
        raise ConfigError("Run log must contain one INI configuration section.")
    heading = lines.index(header)
    metadata = {}
    for line in lines[:heading]:
        key, separator, value = line.partition(":")
        if separator:
            key = key.strip()
            if key in metadata:
                raise ConfigError(f"Run log contains duplicate metadata: {key}.")
            metadata[key] = value.strip()

    if REPLAY_CONFIG_BEGIN in lines or REPLAY_CONFIG_END in lines:
        if lines.count(REPLAY_CONFIG_BEGIN) != 1 or lines.count(REPLAY_CONFIG_END) != 1:
            raise ConfigError("Run log has missing or duplicate configuration markers.")
        start = lines.index(REPLAY_CONFIG_BEGIN) + 1
        end = lines.index(REPLAY_CONFIG_END)
        if not heading < start <= end:
            raise ConfigError("Run-log configuration markers are out of order.")
    else:
        # Backward compatibility with the log produced before replay was supported.
        if heading + 1 >= len(lines) or lines[heading + 1] != "-" * 72:
            raise ConfigError("Run-log configuration header is incomplete.")
        start = heading + 2
        footers = [
            i
            for i in range(start, len(lines))
            if lines[i] == "=" * 72
            or (
                lines[i] == "-" * 72
                and i + 1 < len(lines)
                and lines[i + 1] == "SERVICE-DAY COUNTS PER MONTH"
            )
        ]
        if not footers:
            raise ConfigError("Run log is truncated: no end of the configuration was found.")
        end = footers[0]

    config_text = "\n".join(lines[start:end]).strip("\n") + "\n"
    if not config_text.strip():
        raise ConfigError("Run-log configuration section is empty.")
    return config_text, metadata


def replay_base_directory(metadata: dict[str, str]) -> Path:
    """Recover the original base for relative paths without needing the old config file."""
    base_text = metadata.get("Config base directory")
    if base_text:
        base = config_path(base_text, Path.cwd())
        if not Path(base_text).is_absolute() and not PureWindowsPath(base_text).is_absolute():
            raise ConfigError("Run-log config base directory must be absolute.")
        return base
    original = metadata.get("Config file", "")
    if PureWindowsPath(original).is_absolute():
        return Path(str(PureWindowsPath(original).parent))
    if Path(original).is_absolute():
        return Path(original).parent
    raise ConfigError("Run log is missing the original absolute Config file path.")


def discover_periods(data_root: Path, start_month: str, end_month: str) -> dict[str, str]:
    """Build a fixed workbook list from month and year tokens without opening Excel."""
    start = parse_period(start_month) if start_month else None
    end = parse_period(end_month) if end_month else None
    if start and end and start > end:
        raise ConfigError("START_MONTH must be on or before END_MONTH.")
    if not data_root.is_dir():
        raise ConfigError(f"Set DATA_ROOT to an existing workbook folder. Cannot find {data_root}.")

    # Keep English month matching independent of the user's locale.
    names = "January February March April May June July August September October November December"
    months: dict[str, str] = {name.lower(): name[:3] for name in names.split()}
    months.update({name.lower(): name for name in MONTH_NAMES})
    files: dict[str, str] = {}
    for path in sorted(data_root.iterdir()):
        if path.suffix.lower() != ".xlsx" or path.name.startswith("~$") or not path.is_file():
            continue
        tokens = re.split(r"[^a-z0-9]+", path.stem.lower())
        matches = [months[t] for t in tokens if t in months]
        years = [t for t in tokens if re.fullmatch(r"20\d{2}", t)]
        if len(matches) != 1 or len(years) != 1:
            logging.warning(
                "Skipping %r. Use one month and one year in the filename, e.g. Aug 2030.xlsx.",
                path.name,
            )
            continue
        label = f"{matches[0]}-{years[0]}"
        dt = parse_period(label)
        if (start and dt < start) or (end and dt > end):
            continue
        if label in files:
            raise ConfigError(
                f"Multiple workbooks for {label}: {files[label]!r} and {path.name!r}. "
                "Keep only the approved copy in DATA_ROOT."
            )
        files[label] = path.name
    if not files:
        raise ConfigError(
            f"No monthly .xlsx files found in {data_root} for the requested range. "
            "Check START_MONTH, END_MONTH and filenames, e.g. Aug 2030.xlsx."
        )
    ordered = sorted(files, key=parse_period)
    first = start or parse_period(ordered[0])
    last = end or parse_period(ordered[-1])
    missing = [label for label in month_labels(first, last) if label not in files]
    if missing:
        logging.warning(
            "No workbook found for %s. Check filenames and coverage.", ", ".join(missing)
        )
    return {label: f"{files[label]} | *" for label in ordered}


def config_parser() -> CasePreservingConfigParser:
    """Use the same INI rules for manual settings, files and run logs."""
    return CasePreservingConfigParser(
        interpolation=None,
        delimiters=("=",),
        strict=True,
        inline_comment_prefixes=None,
        empty_lines_in_values=False,
    )


def manual_config_text(base: Path) -> str:
    """Freeze discovered filenames and editable settings in the replay format."""
    periods = discover_periods(config_path(str(DATA_ROOT), base), START_MONTH, END_MONTH)
    parser = config_parser()
    parser.read_dict(
        {
            "paths": {"data_root": str(DATA_ROOT), "output_dir": str(OUTPUT_DIR)},
            "periods": periods,
            "time_windows": TIME_WINDOWS,
            "holidays": {"dates": ", ".join(HOLIDAYS)},
            "service_types": SERVICE_TYPES,
            "corridors": CORRIDORS,
            "garage_assignments": GARAGE_ASSIGNMENTS,
            "exclude_data": EXCLUDE_DATA,
            "trend": {
                "decline_thresh_pct": str(DECLINE_THRESH_PCT),
                "require_two_months": str(REQUIRE_TWO_MONTHS),
            },
            "logging": {"level": LOG_LEVEL, "require_run_log": str(REQUIRE_RUN_LOG)},
        }
    )
    text = StringIO()
    parser.write(text)
    return text.getvalue()


def load_config(path: str | Path | None = None) -> AppConfig:
    """Use the configured mode unless a caller supplies a file or run log directly."""
    mode = CONFIG_MODE.strip().upper() if path is None else "AUTO"
    if path is None and mode not in {"MANUAL", "FILE", "RUN_LOG"}:
        raise ConfigError("CONFIG_MODE must be MANUAL, FILE or RUN_LOG.")
    manual = mode == "MANUAL"
    source_path = (
        (resolve_source_file() or Path("<interactive>"))
        if manual
        else (Path(path if path is not None else CONFIG_PATH).expanduser().resolve())
    )
    base_dir = Path.cwd() if manual else source_path.parent
    try:
        source_text = (
            manual_config_text(base_dir) if manual else source_path.read_text(encoding="utf-8-sig")
        )
        from_run_log = RUN_LOG_TITLE in source_text.splitlines()[:3]
        if mode in {"FILE", "RUN_LOG"} and from_run_log != (mode == "RUN_LOG"):
            raise ConfigError(
                f"CONFIG_PATH does not match CONFIG_MODE={mode}. Check both settings."
            )
        if from_run_log:
            source_text, metadata = extract_replay_config(source_text)
            base_dir = replay_base_directory(metadata)
        parser = config_parser()
        parser.read_string(source_text, source=str(source_path))
        config = parse_config(parser, source_path, source_text, base_dir=base_dir)
        return replace(
            config, from_run_log=from_run_log, from_manual=manual, config_base_dir=base_dir
        )
    except (OSError, configparser.Error, ValueError) as exc:
        raise ConfigError(f"{source_path}: {exc}") from exc


def parse_config(
    parser: configparser.ConfigParser,
    source_path: Path,
    source_text: str,
    *,
    base_dir: Path | None = None,
) -> AppConfig:
    """Convert a ConfigParser into a typed configuration with no silent defaults."""
    legacy_trend_keys = {"rolling_window", "min_coverage"}
    fixed_keys = {
        "paths": {"data_root", "output_dir"},
        "holidays": {"dates"},
        "trend": {"decline_thresh_pct", "require_two_months"},
        "logging": {"level", "require_run_log"},
    }
    required_sections = set(fixed_keys) | {
        "periods",
        "time_windows",
        "service_types",
        "corridors",
        "exclude_data",
    }
    if parser.defaults():
        raise ConfigError("[DEFAULT] entries are not supported; use the named sections.")
    missing_sections = required_sections - set(parser.sections())
    extra_sections = (
        set(parser.sections()) - required_sections - {"garage_assignments"} - LEGACY_PLOT_SECTIONS
    )
    if missing_sections or extra_sections:
        raise ConfigError(
            f"Sections: missing={sorted(missing_sections)}, unknown={sorted(extra_sections)}."
        )
    for section, expected in fixed_keys.items():
        actual = set(parser[section])
        if section == "trend":
            actual -= legacy_trend_keys
        if actual != expected:
            raise ConfigError(
                f"[{section}]: missing settings={sorted(expected - actual)}, "
                f"unknown settings={sorted(actual - expected)}."
            )

    data_root = config_path(parser.get("paths", "data_root"), base_dir or source_path.parent)
    periods: dict[str, PeriodSpec] = {}
    workbook_months: dict[Path, str] = {}
    for label, value in sorted(parser.items("periods"), key=lambda item: parse_period(item[0])):
        filename, sheet = split_pair(value, f"[periods] {label}")
        path = (data_root / filename).resolve()
        if path in workbook_months:
            raise ConfigError(
                f"[periods] assigns {filename!r} to both {workbook_months[path]} and {label}. "
                "Use a separate single-sheet workbook for each month."
            )
        workbook_months[path] = label
        periods[label] = PeriodSpec(filename, sheet)
    if not periods:
        raise ConfigError("[periods]: configure at least one workbook.")

    windows: list[TimeWindow] = []
    seen_labels: set[str] = set()
    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    for label, value in parser.items("time_windows"):
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", label)
            or label.upper() in reserved
            or label.casefold() in seen_labels
        ):
            raise ConfigError(
                f"[time_windows]: unsafe, reserved, or duplicate folder label {label!r}."
            )
        seen_labels.add(label.casefold())
        start_text, end_text = split_pair(value, f"[time_windows] {label}")
        start = parse_date(start_text, label)
        end = parse_date(end_text, label)
        if start > end:
            raise ConfigError(f"[time_windows] {label}: start must be on or before end.")
        if start.day != 1 or end.day != calendar.monthrange(end.year, end.month)[1]:
            raise ConfigError(
                f"[time_windows] {label}: use complete months (first day to last day)."
            )
        windows.append(TimeWindow(label, start, end))

    holidays = [
        parse_date(item, "[holidays] dates")
        for item in split_list(parser.get("holidays", "dates"), "[holidays] dates")
    ]
    if len(holidays) != len(set(holidays)):
        raise ConfigError("[holidays]: duplicate dates would subtract service days twice.")

    exclusions: dict[str, str | list[str]] = {}
    for label, value in parser.items("exclude_data"):
        parse_period(label)
        if label not in periods:
            raise ConfigError(f"[exclude_data] {label}: period is absent from [periods].")
        exclusions[label] = (
            "*" if value.strip() == "*" else route_list(value, f"[exclude_data] {label}")
        )
        if not exclusions[label]:
            raise ConfigError(f"[exclude_data] {label}: supply * or route IDs.")

    threshold = parser.getfloat("trend", "decline_thresh_pct")
    if not 0 < threshold <= 100:
        raise ConfigError("[trend]: require 0 < decline_thresh_pct <= 100.")

    levels = {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
        "CRITICAL": logging.CRITICAL,
    }
    level = parser.get("logging", "level").upper()
    if level not in levels:
        raise ConfigError(f"[logging] level: choose one of {', '.join(levels)}.")

    return AppConfig(
        source_path=source_path,
        source_text=source_text,
        data_root=data_root,
        output_dir=config_path(parser.get("paths", "output_dir"), base_dir or source_path.parent),
        periods=periods,
        time_windows=windows,
        holidays=holidays,
        service_types=read_groups(parser, "service_types", exclusive=True),
        corridors=read_groups(parser, "corridors", exclusive=False),
        garage_assignments=read_groups(parser, "garage_assignments", exclusive=True),
        ignored_trend_keys=tuple(sorted(legacy_trend_keys.intersection(parser["trend"]))),
        decline_thresh_pct=threshold,
        require_two_months=parser.getboolean("trend", "require_two_months"),
        exclude_data=exclusions,
        log_level=levels[level],
        require_run_log=parser.getboolean("logging", "require_run_log"),
        ignored_sections=tuple(sorted(LEGACY_PLOT_SECTIONS & set(parser.sections()))),
    )


def check_input_files(config: AppConfig) -> None:
    """Report all missing workbook paths before creating the output folder."""
    missing = [
        f"{period}: {config.data_root / spec.filename}"
        for period, spec in config.periods.items()
        if not (config.data_root / spec.filename).is_file()
    ]
    if missing:
        raise FileNotFoundError("Missing input workbooks:\n" + "\n".join(missing))


def _is_excluded(period: str, route: str, config: AppConfig) -> bool:
    """Return True if (*period*, *route*) is in EXCLUDE_DATA."""
    spec = config.exclude_data.get(period)
    if spec is None:  # period not excluded
        return False
    if spec == "*":  # whole system excluded
        return True
    return route in spec  # route‑specific exclusion


def slice_for_window(df: pd.DataFrame, window: TimeWindow) -> pd.DataFrame:
    """Return rows in *df* whose month-start date falls inside *window*."""
    if "period_dt" not in df.columns:
        # Parse once – assumes "Jul-2024", "Aug-2024", …
        df = df.assign(period_dt=pd.to_datetime(df["period"].map(parse_period), errors="coerce"))
    mask = (df["period_dt"] >= window.start) & (df["period_dt"] <= window.end)
    return df.loc[mask].copy()


def safe_float(value: Any) -> float | None:
    """Return float if *value* looks numeric; else ``None``."""
    if pd.isna(value):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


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
        # MyPy may complain about mixed float/int division but it's safe here
        result = round(numerator / denominator, precision)
    except (ZeroDivisionError, TypeError):
        return None
    return result if math.isfinite(result) else None


def normalise_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Upper-case, trim, and replace spaces with underscores in columns."""
    df = df.copy()
    df.columns = df.columns.astype(str).str.strip().str.upper().str.replace(" ", "_", regex=False)
    return df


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


def read_excel_data(config: AppConfig) -> dict[str, pd.DataFrame]:
    """Load, clean, and filter every monthly workbook."""
    data: dict[str, pd.DataFrame] = {}

    for period in config.ordered_periods:
        spec = config.periods[period]
        path: Path = config.data_root / spec.filename
        logging.info("→ Reading %s (%s) … ", period, spec.filename)

        # --- load ---------------------------------------------------------- #
        try:
            with pd.ExcelFile(path) as book:
                if len(book.sheet_names) != 1:
                    raise ValueError(
                        f"Found {len(book.sheet_names)} worksheets. Copy the combined monthly "
                        "detail as values into a single-sheet .xlsx file. Leave out summaries "
                        "and totals."
                    )
                sheet = book.sheet_names[0]
                if spec.sheet != "*" and sheet != spec.sheet:
                    raise ValueError(
                        f"The only worksheet is {book.sheet_names[0]!r}. "
                        "Update [periods] or rename the worksheet to match."
                    )
                df = pd.read_excel(book, sheet_name=0)
        except ValueError as exc:
            raise ValueError(
                f"{period}: cannot read {spec.filename!r}, sheet {spec.sheet!r}: {exc}"
            ) from exc
        df = normalise_columns(df)

        # --- guard-rail ---------------------------------------------------- #
        required = [*REQUIRED_NUMERIC_COLS, "ROUTE_NAME", "SERVICE_PERIOD"]
        missing = [c for c in required if c not in df.columns]
        if missing:
            raise KeyError(
                f"{period}: workbook '{spec.filename}' is missing "
                f"required column(s): {', '.join(missing)}"
            )

        # --- cleansing ----------------------------------------------------- #
        # Rows with blank, zero or negative values are kept and flagged later
        # (see flag_entries), as ntd_monthly_trends_export.py does.
        source = f"{period}: {spec.filename!r}, sheet {sheet!r}"
        df = skip_report_rows(df, source)
        df = df.dropna(subset=["ROUTE_NAME"])
        valid = df["SERVICE_PERIOD"].isin(SERVICE_PERIODS)
        if not valid.all():
            skipped = df.loc[~valid, "SERVICE_PERIOD"].fillna("<blank>")
            sample = skipped.head(MAX_LOGGED_ENTRIES)
            examples = ", ".join(f"{i + 2} ({value!r})" for i, value in zip(sample.index, sample))
            logging.warning(
                "%s skipped %d rows with unrecognized SERVICE_PERIOD. Excel rows include %s. "
                "Use Weekday, Saturday or Sunday and rerun to include these rows.",
                source,
                len(skipped),
                examples,
            )
        df = df[valid].copy()
        if df.empty:
            raise ValueError(f"{source} has no detail rows with a route and valid SERVICE_PERIOD.")
        # Compare whole rows before conversion, including any schedule columns.
        # Filtering keeps the original index, so row 0 is still Excel row 2.
        repeated = df.duplicated(keep=False)
        if repeated.any():
            rows = ", ".join(str(i + 2) for i in df.index[repeated])
            raise ValueError(
                f"{source} has duplicate detail records in Excel rows {rows}. "
                "Check for a repeated paste and keep one copy of each record."
            )

        df["ROUTE_NAME"] = df["ROUTE_NAME"].astype(str).map(normalize_route)
        for col in REQUIRED_NUMERIC_COLS:
            df[col] = df[col].map(safe_float).astype(float)

        month = parse_period(period)
        limit = calendar.monthrange(month.year, month.month)[1]
        days = df.groupby("ROUTE_NAME")["DAYS"].sum(min_count=1)
        # Compare at fixed precision so floating-point noise cannot move the cutoff.
        overage = (days - limit).round(9)
        minor = days[(overage > 0) & (overage <= SERVICE_DAY_TOLERANCE)]
        if not minor.empty:
            details = ", ".join(f"{route} ({total:g} days)" for route, total in minor.items())
            logging.warning(
                "%s: %s has %d calendar days. Check DAYS for routes %s. "
                "Overage within %g day. Using reported DAYS unchanged.",
                spec.filename,
                period,
                limit,
                details,
                SERVICE_DAY_TOLERANCE,
            )
        excessive = days[overage > SERVICE_DAY_TOLERANCE]
        if not excessive.empty:
            routes = ", ".join(f"{route} ({total:g} days)" for route, total in excessive.items())
            raise ValueError(
                f"{source} exceeds the {limit} calendar days in {period} for routes "
                f"{routes}. Check DAYS for duplicate or overlapping schedules."
            )

        data[period] = df
        logging.info("%d rows", len(df))

    return data


# =============================================================================
# DATA-QUALITY FLAGS (shared ridership checks plus summary measures)
# =============================================================================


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

    A copy of ``entry_flags`` in ntd_monthly_trends_export.py, so both scripts
    flag the same entries. Change the two together.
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


def find_reporting_gaps(entries: pd.DataFrame) -> pd.DataFrame:
    """Return the months a route skipped between months it reported a service period.

    ``entries`` is the output of :func:`aggregate_entries`. A route with entries
    for a service period in earlier and later months but none in a month between
    them is missing that month; a route that started or ended is not. Only months
    with at least one entry are checked. A copy of ``find_reporting_gaps`` in
    ntd_monthly_trends_export.py, so both scripts find the same gaps. Change the
    two together.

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


def summary_metric_flags(raw: pd.DataFrame) -> dict[tuple[str, datetime, str], list[str]]:
    """Check individual schedules before sums can hide missing or invalid measures."""
    flags: dict[tuple[str, datetime, str], list[str]] = {}
    keys = ["ROUTE_NAME", "period_dt", "SERVICE_PERIOD"]
    for col in ("MTH_REV_HOURS", "ASCH_TRIPS", "REV_MILES", "MTH_PASS_MILES"):
        if col not in raw:  # Boardings-only callers of flag_entries omit these fields.
            continue
        values = pd.to_numeric(raw[col], errors="coerce")
        invalid = ~values.map(math.isfinite) | values.lt(0)
        if col != "MTH_PASS_MILES":
            invalid |= values.eq(0)
        affected = raw.loc[raw["DAYS"].gt(0) & invalid, keys].drop_duplicates()
        for key in affected.itertuples(index=False, name=None):
            flags.setdefault(key, []).append(f"invalid_{col.lower()}")
    return flags


def flag_entries(all_data: pd.DataFrame) -> pd.DataFrame:
    """List the flagged route-month-service period entries, one row per flag.

    Rows are summed to entries with :func:`aggregate_entries` and checked with
    :func:`entry_flags`. Each schedule also passes through :func:`summary_metric_flags`.
    Months a route skipped between months it reported
    (:func:`find_reporting_gaps`) are added as ``missing_service_period`` with
    blank values. The columns are those of the outage_flags.csv written by
    ntd_monthly_trends_export.py; ``mth_board`` and ``days`` are the entry's sums.
    Rows are sorted by route, month and service period.
    """
    if all_data.empty:
        return pd.DataFrame(columns=FLAG_COLUMNS)
    raw = all_data.assign(period_dt=all_data["period"].map(parse_period))
    entries = aggregate_entries(raw)
    metric_flags = summary_metric_flags(raw)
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
        + metric_flags.get((route, period_dt, service_period), [])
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
    flags["period"] = [f"{MONTH_NAMES[d.month - 1]}-{d.year:04d}" for d in flags["period_dt"]]
    return flags[FLAG_COLUMNS]


def mark_flagged_rows(all_data: pd.DataFrame, flags: pd.DataFrame) -> pd.DataFrame:
    """Add a DATA_FLAGS column: the row's entry flags joined by ", ", blank if clean.

    Every row of a flagged entry is marked, because the summaries leave out the
    whole entry, as ntd_monthly_trends_export.py does.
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

    The systemwide total in ntd_monthly_trends_export.py leaves these entries out
    without a warning, since they usually mean the route did not run that day type.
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
        logging.info("No data-quality flags.")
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


def classify_route(route_name: str, config: AppConfig) -> str:
    """Return the first matching service-type label for *route_name*."""
    for stype, lst in config.service_types.items():
        if route_name in lst:
            return stype
    return "unknown"


def classify_corridor(route_name: str, config: AppConfig) -> list[str]:
    """Return all corridor labels containing *route_name*."""
    matches = [c for c, lst in config.corridors.items() if route_name in lst]
    return matches or ["other"]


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


def safe_div_vec(a: pd.Series, b: pd.Series, precision: int = 1) -> pd.Series:
    """Vectorised safe_div for Series."""
    result = a.astype(float) / b.astype(float)
    result = result.replace([float("inf"), float("-inf")], float("nan"))
    return result.round(precision)


def aggregate_by_service_type(df: pd.DataFrame) -> pd.DataFrame:
    """Summarise performance at the service-type level."""
    grouped = (
        df.groupby("service_type")
        .agg(
            {
                "MTH_BOARD": "sum",
                "MTH_REV_HOURS": "sum",
                "MTH_PASS_MILES": "sum",
                "MTH_REV_MILES": "sum",
                "TOTAL_TRIPS": "sum",
            }
        )
        .reset_index()
    )

    grouped["BOARDS_PER_HOUR"] = safe_div_vec(grouped["MTH_BOARD"], grouped["MTH_REV_HOURS"])
    grouped["PASSENGERS_PER_TRIP"] = safe_div_vec(grouped["MTH_BOARD"], grouped["TOTAL_TRIPS"])
    grouped["PASSENGERS_PER_MILE"] = safe_div_vec(grouped["MTH_BOARD"], grouped["MTH_REV_MILES"], 3)

    totals = grouped[
        ["MTH_BOARD", "MTH_REV_HOURS", "MTH_PASS_MILES", "MTH_REV_MILES", "TOTAL_TRIPS"]
    ].sum()

    total_row = {
        "service_type": "TOTAL",
        "MTH_BOARD": totals["MTH_BOARD"],
        "MTH_REV_HOURS": totals["MTH_REV_HOURS"],
        "MTH_PASS_MILES": totals["MTH_PASS_MILES"],
        "MTH_REV_MILES": totals["MTH_REV_MILES"],
        "TOTAL_TRIPS": totals["TOTAL_TRIPS"],
        "BOARDS_PER_HOUR": safe_div(totals["MTH_BOARD"], totals["MTH_REV_HOURS"]),
        "PASSENGERS_PER_TRIP": safe_div(totals["MTH_BOARD"], totals["TOTAL_TRIPS"]),
        "PASSENGERS_PER_MILE": safe_div(totals["MTH_BOARD"], totals["MTH_REV_MILES"], 3),
    }

    grouped = pd.concat([grouped, pd.DataFrame([total_row])], ignore_index=True)
    return grouped


def route_level_summary(df: pd.DataFrame) -> pd.DataFrame:
    """Create a per-route performance table."""
    agg_cols = {
        "MTH_BOARD": "sum",
        "DAYS": "sum",
        "MTH_REV_HOURS": "sum",
        "MTH_PASS_MILES": "sum",
        "MTH_REV_MILES": "sum",
        "TOTAL_TRIPS": "sum",
    }
    group_columns = ["service_type", "ROUTE_NAME"]
    if "garage" in df.columns:
        group_columns.append("garage")
    totals = df.groupby(group_columns, as_index=False).agg(agg_cols)

    totals["BOARDS_PER_HOUR"] = safe_div_vec(totals["MTH_BOARD"], totals["MTH_REV_HOURS"])
    totals["PASSENGERS_PER_TRIP"] = safe_div_vec(totals["MTH_BOARD"], totals["TOTAL_TRIPS"])
    totals["PASSENGERS_PER_MILE"] = safe_div_vec(totals["MTH_BOARD"], totals["MTH_REV_MILES"], 3)
    totals["DAILY_AVG"] = safe_div_vec(totals["MTH_BOARD"], totals["DAYS"])

    totals = totals.sort_values(["ROUTE_NAME", "service_type"], ignore_index=True)
    return totals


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


def evaluate_year_over_year_trends(df_time: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    """Classify each route and metric as flagged, clear or lacking comparable months."""
    periods = config.timeline
    required = 2 if config.require_two_months else 1
    cutoff = -config.decline_thresh_pct
    rows: list[dict[str, Any]] = []
    for route, group in df_time.groupby("route"):
        # On the full calendar grid a 12-row shift always means the same month last year.
        monthly = group.set_index("period").reindex(periods)
        excluded = [p for p in periods if _is_excluded(p, str(route), config)]
        monthly.loc[excluded, :] = float("nan")
        for metric in ("weekday_avg", "pph", "ppt", "ppm"):
            values = pd.to_numeric(monthly[metric], errors="coerce")
            values = values.where((values > 0) & (values < math.inf))
            prior = values.shift(12)
            changes = (100 * (values - prior) / prior).tail(required)
            # An exact 10% drop from 3.0 to 2.7 computes as 9.999999999999995%.
            if len(changes) < required or changes.isna().any():
                status = "insufficient"
            elif all(
                change <= cutoff or math.isclose(change, cutoff, rel_tol=1e-12)
                for change in changes
            ):
                status = "flagged"
            else:
                status = "clear"
            rows.append(
                {
                    "route": route,
                    "metric": metric,
                    "status": status,
                    "latest_value": values.iloc[-1],
                    "prior_year_value": prior.iloc[-1],
                    "pct_change": changes.iloc[-1],
                    "previous_pct_change": changes.iloc[0] if required == 2 else None,
                }
            )
    return pd.DataFrame(rows)


def write_trend_log(results: pd.DataFrame, config: AppConfig) -> Path:
    """List sustained declines separately from metrics that could not be evaluated."""
    out_path = config.output_dir / "NegativeTrendFlags.txt"
    flagged = results[results["status"] == "flagged"]
    skipped = results[results["status"] == "insufficient"]
    duration = "each of the last two months" if config.require_two_months else "the latest month"
    lines = [
        f"# Year-over-year declines through {config.ordered_periods[-1]}",
        f"# At least {config.decline_thresh_pct:g}% below the same month last year in {duration}.",
        f"# Generated {datetime.now():%Y-%m-%d %H:%M}",
        "",
    ]
    if len(skipped) == len(results):
        lines.append("# No comparable route metrics.")
    elif flagged.empty:
        lines.append("# No negative trends detected among comparable route metrics.")

    for route, group in flagged.groupby("route"):
        lines.append(f"Route {route}:")
        for _, row in group.iterrows():
            detail = (
                f"  • {row['metric']} ↓ {abs(row['pct_change']):.1f}% "
                f"(latest = {row['latest_value']:g}, last year = {row['prior_year_value']:g})"
            )
            if config.require_two_months:
                detail += (
                    f", previous month ↓ {abs(row['previous_pct_change']):.1f}% year over year"
                )
            lines.append(detail)
        lines.append("")

    if not skipped.empty:
        lines.append("# Insufficient history or missing, invalid or excluded comparison data")
        for route, group in skipped.groupby("route"):
            lines.append(f"  {route} — {', '.join(group['metric'])}")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logging.info("Trend log written → %s", out_path)
    return out_path


def weekday_holiday_counts(holidays: Iterable[datetime]) -> dict[str, int]:
    """Count weekday holidays per month.

    Returns a mapping ``period -> n`` where *period* is a ``"MMM-YYYY"`` key and
    *n* is the number of holidays falling on a weekday (Monday–Friday) that
    month. Holidays landing on a Saturday or Sunday are ignored.
    """
    counts: dict[str, int] = {}
    for holiday in holidays:
        if holiday.weekday() >= 5:  # Saturday=5, Sunday=6
            continue
        period = f"{MONTH_NAMES[holiday.month - 1]}-{holiday.year:04d}"
        counts[period] = counts.get(period, 0) + 1
    return counts


def summarize_service_days(
    all_data: pd.DataFrame,
    config: AppConfig,
    holiday_counts: dict[str, int] | None = None,
) -> pd.DataFrame:
    """Build one systemwide row per month of reported service-day counts.

    The Weekday/Saturday/Sunday columns hold the representative (most common)
    ``DAYS`` value reported across routes for that service period — i.e. the
    number of service days filed for the month. They are also the denominators
    of the SYSTEMWIDE daily averages in :func:`build_monthly_timeseries`.
    ``Holidays`` is the number of weekday holidays configured for that month.
    """
    rows: list[dict[str, Any]] = []
    for period in config.ordered_periods:
        dfp = all_data[all_data["period"] == period]
        row: dict[str, Any] = {"period": period}
        for service_period in SERVICE_PERIODS:
            days = dfp.loc[dfp["SERVICE_PERIOD"] == service_period, "DAYS"].dropna()
            # The most frequently reported count ignores routes with partial-month
            # or no service. A tie goes to the larger (full-month) count rather than
            # to whichever route happens to be listed first.
            counts = days.value_counts()
            modal = counts[counts == counts.max()].index
            row[service_period] = float(modal.max()) if not days.empty else 0
        row["Holidays"] = int((holiday_counts or {}).get(period, 0))
        rows.append(row)
    return pd.DataFrame(rows, columns=pd.Index(["period", *SERVICE_PERIODS, "Holidays"]))


def build_monthly_timeseries(all_data: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    """Convert the year-to-date table into the monthly time series used for trend flags.

    The result has one row per (period, route) plus a *SYSTEMWIDE* row,
    with these columns:

        period | route | total_ridership | weekday_avg | saturday_avg |
        sunday_avg | revenue_hours | trips | revenue_miles |
        pph | ppt | ppm

    SYSTEMWIDE daily averages divide each day type's total boardings by the
    month's service days from :func:`summarize_service_days`. Summing ``DAYS``
    across routes would instead give boardings per route-day, because every
    route reports the same calendar days.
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
            # iat[0] returns a scalar that MyPy sees as very broad.
            # Explicit cast or float conversion helps.
            board_val = row["MTH_BOARD"].iloc[0]
            days_val = row["DAYS"].iloc[0]
            # Ensure we are converting something float-compatible
            return float(board_val), float(days_val)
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

    df_time = pd.DataFrame(rows)

    # 2. Add systemwide rows
    service_days = summarize_service_days(all_data, config).set_index("period").to_dict("index")
    sys_rows: list[dict[str, Any]] = []
    for period in config.ordered_periods:
        dfp = df_time[df_time["period"] == period]
        tr = dfp["total_ridership"].sum()
        hrs = dfp["revenue_hours"].sum()
        trips = dfp["trips"].sum()
        miles = dfp["revenue_miles"].sum()
        days = service_days[period]

        agg_wd = agg[(agg["period"] == period) & (agg["SERVICE_PERIOD"] == "Weekday")]
        agg_sa = agg[(agg["period"] == period) & (agg["SERVICE_PERIOD"] == "Saturday")]
        agg_su = agg[(agg["period"] == period) & (agg["SERVICE_PERIOD"] == "Sunday")]

        sys_rows.append(
            {
                "period": period,
                "route": "SYSTEMWIDE",
                "total_ridership": tr,
                "weekday_avg": safe_div(agg_wd["MTH_BOARD"].sum(), days["Weekday"]),
                "saturday_avg": safe_div(agg_sa["MTH_BOARD"].sum(), days["Saturday"]),
                "sunday_avg": safe_div(agg_su["MTH_BOARD"].sum(), days["Sunday"]),
                "revenue_hours": hrs,
                "trips": trips,
                "revenue_miles": miles,
                "pph": safe_div(tr, hrs),
                "ppt": safe_div(tr, trips),
                "ppm": safe_div(tr, miles, 3),
            }
        )

    return pd.concat([df_time, pd.DataFrame(sys_rows)], ignore_index=True)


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
    config: AppConfig,
    service_days: pd.DataFrame | None = None,
    *,
    status: str = "complete",
) -> bool:
    """Record the effective configuration and processing status.

    If *service_days* is provided (see :func:`summarize_service_days`), a table
    of the number of weekdays, Saturdays, Sundays, and weekday holidays in
    service for each month is appended so the counts can be verified against
    another source.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = config.output_dir / "ntd_monthly_summary_runlog.txt"

    source_file = resolve_source_file()
    source_display = str(source_file) if source_file else "<interactive>"
    source_kind = "previous run log" if config.from_run_log else "config file"
    if config.from_manual:
        source_kind = "manual settings"

    lines: list[str] = [
        "=" * 72,
        RUN_LOG_TITLE,
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {config.output_dir}",
        f"Source script:    {source_display}",
        f"Run status:       {status}",
        f"Config file:      {config.source_path}",
        f"Config base directory: {config.config_base_dir or config.source_path.parent}",
        f"Configuration source: {source_kind}",
        f"Input directory:  {config.data_root}",
        "Trend method: year-over-year decline in each required month.",
        f"Period order:     {', '.join(config.ordered_periods)}",
        "",
        "-" * 72,
        "CONFIGURATION (text loaded for this run)",
        "-" * 72,
        REPLAY_CONFIG_BEGIN,
        config.source_text,
        REPLAY_CONFIG_END,
    ]

    if config.ignored_trend_keys:
        lines.append(f"Ignored [trend] settings: {', '.join(config.ignored_trend_keys)}")

    if service_days is not None and not service_days.empty:
        lines += [
            "",
            "-" * 72,
            "SERVICE-DAY COUNTS PER MONTH",
            "-" * 72,
            "Weekday/Saturday/Sunday = representative reported DAYS per month.",
            "Holidays = holidays falling on a weekday in the month.",
            "",
            service_days.to_string(index=False),
        ]

    lines.append("=" * 72)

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


def run_analysis(config: AppConfig) -> int:
    """Execute the original reports using one validated configuration."""
    check_input_files(config)
    if config.from_run_log:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        output_dir = config.output_dir.with_name(f"{config.output_dir.name}_rerun_{stamp}")
        config = replace(config, output_dir=output_dir)
        # Exclusive creation prevents a rerun from overwriting an existing run.
        config.output_dir.mkdir(parents=True, exist_ok=False)
        logging.info("Replaying configuration from %s", config.source_path)
        logging.info("New rerun output folder: %s", config.output_dir)
    else:
        config.output_dir.mkdir(parents=True, exist_ok=True)
    if not write_run_log(config, status="started") and config.require_run_log:
        return 1

    # === STEP 1: READ EXCEL FILES ============================================
    logging.info("=== STEP 1: READ EXCEL FILES ===")
    try:
        data_dict = read_excel_data(config)
    except (KeyError, ValueError) as exc:
        logging.error("No new reports written. %s", exc)
        write_run_log(config, status=f"failed: {exc}")
        return 1

    # === STEP 2: CLASSIFY & DERIVE ===========================================
    logging.info("\n=== STEP 2: CLASSIFY & DERIVE ===")
    for period, df in data_dict.items():
        df["service_type"] = df["ROUTE_NAME"].apply(lambda route: classify_route(route, config))
        df["corridors"] = df["ROUTE_NAME"].apply(lambda route: classify_corridor(route, config))
        if config.garage_assignments:
            garages = {
                route: garage
                for garage, routes in config.garage_assignments.items()
                for route in routes
            }
            df["garage"] = df["ROUTE_NAME"].map(garages).fillna("unknown")
        df = calculate_derived_columns(df)
        df["period"] = period
        data_dict[period] = df

    all_data = pd.concat(data_dict.values(), ignore_index=True)

    if all_data.empty:
        raise ValueError("No rows remain after the original workbook filters.")

    # Keep flagged entries in the detailed outputs with DATA_FLAGS, and leave
    # them out of the summaries and trend flags.
    outage_flags = flag_entries(all_data)
    outage_flags.to_csv(config.output_dir / FLAGS_FILENAME, index=False)
    log_flags(outage_flags)
    all_data = mark_flagged_rows(all_data, outage_flags)
    summary_data = all_data[all_data[DATA_FLAGS_COLUMN] == ""]
    if summary_data.empty:
        raise ValueError(f"Every route-month entry is flagged; see {FLAGS_FILENAME}.")

    unknown = (
        all_data.loc[all_data["service_type"] == "unknown", "ROUTE_NAME"]
        .drop_duplicates()
        .sort_values()
    )
    if not unknown.empty:
        logging.info("Unclassified routes: %s", ", ".join(unknown))

    # === STEP 3: EXPORT COMPLETE DATASETS ====================================
    logging.info("\n=== STEP 3: EXPORT COMPLETE DATASETS ===")

    # 3.1  Master CSV (all periods) – single file for pipelines
    all_data.to_csv(
        config.output_dir / "DetailedAllPeriods_for_plotting.csv",
        index=False,
    )
    logging.info("Combined CSV exported.")

    # 3.2  Convenience workbook – one sheet per month (no giant sheet)
    with pd.ExcelWriter(config.output_dir / "MonthlySheets.xlsx") as xw:
        for period in config.ordered_periods:
            all_data[all_data["period"] == period].to_excel(xw, sheet_name=period, index=False)
    logging.info("Monthly workbook exported.")

    # Weekday holidays per month, reused for the run log and the holiday-free
    # weekday summaries below.
    holiday_counts = weekday_holiday_counts(config.holidays)

    # === STEP 4: ROUTE-LEVEL SUMMARIES (ALL LOADED MONTHS) ==========================
    logging.info("\n=== STEP 4: ROUTE-LEVEL SUMMARIES ===")
    subsets = {
        "Combined": summary_data,
        "Weekday": summary_data[summary_data["SERVICE_PERIOD"] == "Weekday"],
        "Saturday": summary_data[summary_data["SERVICE_PERIOD"] == "Saturday"],
        "Sunday": summary_data[summary_data["SERVICE_PERIOD"] == "Sunday"],
    }
    for label, subset in subsets.items():
        out = route_level_summary(subset)
        # The weekday summary also carries holiday-free columns when any weekday
        # holiday falls inside the covered months.
        if label == "Weekday":
            out = with_weekday_ex_holiday_columns(out, subset, holiday_counts)
        with pd.ExcelWriter(config.output_dir / f"RouteLevelSummary_{label}.xlsx") as xw:
            out.to_excel(xw, sheet_name=f"{label}_Route_Level", index=False)
        logging.info("%s summary exported.", label)

    # === STEP 5: YEAR-OVER-YEAR TREND FLAGGING =============================
    logging.info("\n=== STEP 5: YEAR-OVER-YEAR TREND FLAGGING ===")
    ts = build_monthly_timeseries(summary_data, config)
    trends = evaluate_year_over_year_trends(ts, config)
    write_trend_log(trends, config)

    # === STEP 6: USER-DEFINED TIME WINDOWS ===================================
    logging.info("\n=== STEP 6: TIME-WINDOW OUTPUTS ===")
    for tw in config.time_windows:
        w_dir = config.output_dir / tw.label

        subset = slice_for_window(all_data, tw)
        if subset.empty:
            logging.info(
                "⚠︎ %s: no rows inside %s → %s",
                tw.label,
                tw.start.strftime("%Y-%m-%d"),
                tw.end.strftime("%Y-%m-%d"),
            )
            continue

        w_dir.mkdir(parents=True, exist_ok=True)
        expected = (tw.end.year - tw.start.year) * 12 + tw.end.month - tw.start.month + 1
        available = subset["period"].nunique()
        if available < expected:
            logging.warning(
                "%s is partial: %d of %d months available.", tw.label, available, expected
            )

        # 6.1  Raw slice (complete FY etc.), flagged rows included → CSV only
        detail_name = f"detailed_{tw.label}_for_plotting.csv"
        subset.to_csv(w_dir / detail_name, index=False)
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
        subset = subset[subset[DATA_FLAGS_COLUMN] == ""]

        # 6.2  Route-level summaries (Combined + day-type splits) → XLSX only
        subsets_tw = {
            "Combined": subset,
            "Weekday": subset[subset["SERVICE_PERIOD"] == "Weekday"],
            "Saturday": subset[subset["SERVICE_PERIOD"] == "Saturday"],
            "Sunday": subset[subset["SERVICE_PERIOD"] == "Sunday"],
        }
        for lbl, df_sub in subsets_tw.items():
            rl = route_level_summary(df_sub)
            rl.to_excel(
                w_dir / f"RouteLevelSummary_{lbl}.xlsx",
                index=False,
            )

        # 6.3  Service-type aggregation for the window → XLSX only
        st = aggregate_by_service_type(subset)
        st.to_excel(
            w_dir / f"AggByServiceType_{tw.label}.xlsx",
            index=False,
        )

        logging.info(
            "%s: %d rows → %s", tw.label, len(subset), w_dir.relative_to(config.output_dir)
        )

    service_days = summarize_service_days(summary_data, config, holiday_counts)
    if not write_run_log(config, service_days) and config.require_run_log:
        logging.error(
            "Run log could not be written. Set [logging] require_run_log = false to "
            "suppress this error when a sidecar file is genuinely impossible."
        )
        return 1

    logging.info("All processing complete. Script completed successfully.")
    return 0


def main(config_file: str | Path | None = None, *, validate_only: bool = False) -> int:
    """Load a config and run; return 0 on success, 1 on analysis error, 2 on config error."""
    try:
        config = load_config(config_file)
    except ConfigError as exc:
        logging.error("Configuration error: %s", exc)
        return 2

    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Honor the configured level when an IDE or notebook already has handlers.
    logging.getLogger().setLevel(config.log_level)
    if config.ignored_trend_keys:
        logging.warning(
            "Ignoring [trend] %s. Trend flags now compare the same month year over year.",
            ", ".join(config.ignored_trend_keys),
        )
    if config.ignored_sections:
        logging.warning(
            "Ignoring %s: this script no longer makes charts, so these sections can be "
            "deleted. Route ridership charts come from ntd_monthly_trends_export.py.",
            ", ".join(f"[{section}]" for section in config.ignored_sections),
        )
    if validate_only:
        # print, not logging: the result must show even when [logging] level hides INFO.
        print(  # noqa: T201
            f"Configuration valid: {len(config.periods)} months, "
            f"{len(config.time_windows)} time windows. No workbooks were opened."
        )
        return 0
    try:
        return run_analysis(config)
    except Exception:
        logging.exception("NTD analysis failed.")
        return 1


def cli() -> int:
    """Parse shell arguments separately from programmatic main() calls."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="Override CONFIG_MODE with an INI-style .txt config or a previous run log",
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Check settings and discover manual inputs without opening workbooks or writing files",
    )
    args = parser.parse_args()
    return main(args.config, validate_only=args.validate_config)


def launched_by_notebook() -> bool:
    """Recognize a kernel's arguments while retaining explicit %run script arguments."""
    # %run changes argv[0] to the script name, so its --config arguments still work.
    launcher = PureWindowsPath(sys.argv[0]).name if sys.argv else ""
    return launcher in {"ipykernel_launcher.py", "ipykernel_launcher"}


if __name__ == "__main__":
    if launched_by_notebook():
        # Kernel arguments (including -f kernel-....json) do not belong to this script.
        # Calling main directly also avoids a SystemExit traceback in a notebook cell.
        main()
    else:
        raise SystemExit(cli())
