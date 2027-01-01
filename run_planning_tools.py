"""Run transit reports from one pasted Jupyter cell or from a terminal.

Paste the entire file into one cell. Set PROJECT_FOLDER below if the kernel
starts outside the extracted package. Run the cell once for all configured
reports. Keep scripts, planning_settings and the individual feed ZIPs on disk.
Set clever_folder in input_paths.txt to convert nested CLEVER exports before OTP.
Stop Visit Events enables OTP. Ridership requires separate APC-equipped TIDES.
Set ntd_workbook for route productivity from one full month of NTD detail.
Set max_load_workbook for an independent trip load check using express_routes.txt.

Each run has a new output folder. In a notebook, run_folder, run_summary
and exit_code remain available in later cells. The terminal also supports
--init, --list, --only and --validate-only.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import io
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from collections import Counter, deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Generator, Iterator, List, Mapping, Optional, Sequence, Tuple

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
# Set PROJECT_FOLDER to the repository containing scripts and planning_settings.
PROJECT_FOLDER = r""
VALIDATE_ONLY = False
RESUME_COVERAGE = r""  # Prior joined.shp relative to PROJECT_FOLDER. Runs only coverage.
ONLY_JOBS = ""  # Blank uses the settings. Examples: "otp" or "headways,hours".

# Paths below are relative to the project folder unless absolute.
SETTINGS_DIR = Path("planning_settings")
OUTPUT_DIR = Path("planning_runs")  # Fallback when output_dir is blank.
REQUIRE_RUN_LOG = True
SUMMARY_FILENAME = "run_summary.csv"
# === END CONFIG ===

# A live cell can inherit a stale __file__ from an earlier notebook command.
# Use the kernel's working directory for a paste, and the script folder for %run.
_IN_KERNEL = "ipykernel" in sys.modules or callable(globals().get("get_ipython"))
_SCRIPT = globals().get("__file__")
_FILE_RUN = bool(_SCRIPT and sys.argv and Path(sys.argv[0]).name == Path(_SCRIPT).name)
_PASTED = __name__ == "__main__" and (_IN_KERNEL or not _SCRIPT) and not _FILE_RUN
REPO_DIR = Path(_SCRIPT).resolve().parent if _SCRIPT and not _PASTED else Path.cwd()
if PROJECT_FOLDER.strip():
    REPO_DIR = Path(PROJECT_FOLDER).expanduser()

LOG = logging.getLogger("planning")
DEFAULTS = {
    "agency_settings": {
        "agency": "Mock DC Transit",
        "timezone": "America/New_York",
        "projected_epsg": "2248",
        "stop_key": "stop_code",
        "route_key": "auto",
        "bus_seats": "39",
    },
    "service_standards": {
        "otp_target_pct": "85",
        "express_load_factor_limit": "1.00",
        "local_load_factor_limit": "1.25",
        "min_spacing_ft": "1000",
        "long_spacing_ft": "1500",
        "coverage_miles": "0.25",
    },
    # Key order sets the grouping in input_paths.txt. INPUT_GROUPS heads each group.
    "input_paths": {
        "gtfs": "",
        "gtfs_current": "",
        "gtfs_historical": "",
        "gtfs_expected_periods": "",
        "proposed_gtfs": "",
        "tods": "",
        "stop_visits": "",
        "trips_performed": "",
        "clever_folder": "",
        "clever_crosswalk": "",
        "ntd_workbook": "",
        "max_load_workbook": "",
        "ridecheck_folder": "",
        "demographics": "",
        "employment_csv": "",
        "census_csv": "",
        "census_shp": "",
        "title_vi_census": "",
        "stop_amenities": "",
        "stop_ridership": "",
        "output_dir": "",
        "python_exe": "",
        "gis_python_exe": "",
    },
    "run_settings": {
        "archive_operating_days": "1111111",
        "clever_routes": "",
        "tides_routes": "",
        "profiles": "auto",
        "include": "",
        "exclude": "",
        "gis_backend": "auto",
        "period_start": "",
        "period_end": "",
        "tods_movements_complete": "false",
        "exclude_events": "false",
        "allow_unfiltered_census": "false",
        "coverage_service_ids": "",
        "stop_scope": "all_stops",
        "route_stop_inventory": "off",
    },
}
OPERATING = "operating_non_revenue_routes"
LISTS = ("express_routes", "non_revenue_routes", "event_routes", "holidays", OPERATING)
PERIODS = """Early AM = 04:00 - 06:00
AM Peak = 06:00 - 09:00
Midday = 09:00 - 15:00
PM Peak = 15:00 - 18:00
Late PM = 18:00 - 22:00
Night = 22:00 - 04:00
"""
# Optional thresholds for stop_flags. Comment-only, so an unedited copy keeps the defaults.
STANDARDS = """\
# Optional stop improvement standards for the stop_flags report. Keep them outside the GTFS feed.
# A missing, empty or comment-only file keeps the defaults shown below. A partial file changes
# only the keys it supplies. Remove the "# " in front of a line to change that value.
# ridership_metric names the units of every threshold. stop_ridership must have a column with
# that name: average_weekday_boardings, average_saturday_boardings, average_sunday_boardings
# or average_daily_boardings. Monthly totals are never compared with these daily thresholds.
# Thresholds are boardings, zero or more. Illustrative values, the same as the defaults:
# ridership_metric = average_weekday_boardings
# shelter_min_boardings = 25
# seating_min_boardings = 10
# waste_containers_min_boardings = 10
"""
STANDARDS_FILE = "stop_improvement_standards"
# Mirrors the AMENITIES thresholds in scripts/facilities_tools/stop_upgrades_flagger.py.
STOP_STANDARD_DEFAULTS = {
    "ridership_metric": "average_weekday_boardings",
    "shelter_min_boardings": "25",
    "seating_min_boardings": "10",
    "waste_containers_min_boardings": "10",
}
COUNTY_FIPS = """# County FIPS list for the Census scripts in scripts/national_data_tools/:
# uscensus_table_build.py (COUNTY_FIPS_FILE), uscensus_tiger_join_gpd.py
# (FIPS_FILE or --fips-file) and uscensus_tiger_join_arcpy.py (FIPS_FILE).
#
# The planning runner reads this file when preparing coverage from census_csv
# and census_shp. Leave demographics blank for this workflow. Prepared layers
# are used as supplied. Standalone scripts use the file settings listed above.
#
# One 5-digit county FIPS code per line, leading zero included (01001, not
# 1001). Anything after the code on the same line is ignored, so county lines
# copied from the FCC's list work as they are:
#
#     https://transition.fcc.gov/oet/info/maps/census/fips/fips.txt
#
# Blank lines and anything after "#" are ignored. Uncomment the counties you
# want or enter your own. The examples below are inactive. Raw preparation
# requires codes unless you set allow_unfiltered_census = true in run_settings.txt.
# Active codes always take precedence. Standalone scripts require a nonempty
# list when explicitly given a FIPS file.

# District of Columbia
# 11001  District of Columbia

# Maryland
# 24031  Montgomery County
# 24033  Prince George's County

# Virginia
# 51013  Arlington County
# 51059  Fairfax County
# 51107  Loudoun County
# 51153  Prince William County
# 51510  Alexandria city
# 51600  Fairfax city
# 51610  Falls Church city
# 51683  Manassas city
# 51685  Manassas Park city
"""
GUIDE = {
    "input_paths": """\
# Paths are relative to this settings directory unless absolute. Leave optional paths blank.
# A group marked "prepared OR raw" takes either option. Fill in one and leave the other blank.
""",
    "run_settings": """# profiles = auto, all, or a comma-separated selection of
# qa, scheduled, operations, ridership, ntd, crowding, spatial, coverage, title_vi,
# changes, history, facilities, ridecheck, route_profile
# clever_routes = comma-separated route IDs for conversion only. Blank uses all exports.
# tides_routes = comma-separated GTFS route_ids for TIDES QA, OTP, runtime and ridership,
# whatever the input. Blank uses every route that the route lists do not exclude.
# archive_operating_days = required weekdays, Monday first (1111100 for weekdays only).
# include and exclude take comma-separated job names. Use --list to see them.
# gis_backend = auto, arcpy or gpd. Auto prefers ArcPy.
# Inclusive YYYY-MM-DD period for hours, TIDES, coverage and Title VI. Supply both or neither.
# Only confirm complete TODS when all non-revenue movements are supplied.
# Set allow_unfiltered_census to true only to allow all counties with no codes.
# coverage_service_ids filters the one network estimate. stop_scope = all_stops or after_routes.
# route_stops can add stop_inventory.csv. Choose off, served, all or passenger.
# passenger keeps unscheduled stops and omits stops used only by non_revenue_routes.txt.
""",
    "agency_settings": """# stop_key = stop_code or stop_id. Use a projected EPSG in feet.
# route_key = auto, route_id or route_short_name sets how route lists are read.
# bus_seats is the seated capacity for every trip in max_load. Check the example value.
""",
    "service_standards": """# Short and long spacing are separate tests. OTP is a percent.
# Load limits are passengers per seat. Routes outside express_routes.txt use the local limit.
""",
}
# Comments written above input_paths keys. Keep them in DEFAULTS key order.
INPUT_GROUPS = {
    "gtfs": """
# --- GTFS ---
# GTFS accepts a folder or ZIP.
# Choose gtfs (legacy) or gtfs_current. Only gtfs_current accepts a one-feed parent folder.
""",
    "gtfs_historical": """\
# gtfs_historical is a folder of prior feeds. gtfs_expected_periods is an optional CSV.
# Keep the current feed outside the historical folder. The archive job checks both.
""",
    "proposed_gtfs": """\
# proposed_gtfs is an optional proposed feed for the changes profile.
""",
    "tods": """
# --- TODS ---
# TODS accepts a folder or ZIP.
""",
    "stop_visits": """
# --- Operations: prepared TIDES OR raw CLEVER exports ---
# Prepared: TIDES accepts CSV or Parquet files, or a folder of monthly files.
""",
    "clever_folder": """\
# Raw: for CLEVER exports use clever_folder and leave both TIDES paths blank.
# clever_crosswalk optionally maps source trip IDs to a specific GTFS feed version.
""",
    "ntd_workbook": """
# --- Monthly NTD route productivity (optional, independent of TIDES) ---
# One route detail workbook. Set the reporting dates to one full calendar month.
""",
    "max_load_workbook": """
# --- Crowding (optional, independent of TIDES) ---
# One single-sheet Statistics by Route and Trip .xlsx for the reporting period.
""",
    "ridecheck_folder": """
# Optional aggregate reports. Point at one signup or month. See RIDECHECK.md.
""",
    "demographics": """
# --- Coverage: prepared demographics OR raw Census ---
# Set demographics to a joined shapefile, a single-layer GeoPackage or a folder
# of five-year ACS B03002 and matching TIGER block groups (title_vi_acs_end_year).
""",
    "employment_csv": """# Optional workplace counts by Census GEOID. Include zero-job areas.
# Finer rows are summed to the population geography before coverage analysis.
""",
    "census_csv": """\
# Raw: set census_csv and census_shp and edit county_fips.txt.
""",
    "title_vi_census": """# Optional monitoring source. Also set title_vi_service_area.
""",
    "stop_amenities": """
# --- Facilities ---
# stop_amenities is optional (blank reads stop_amenities.txt from the GTFS feed, if any).
""",
    "stop_ridership": """\
# stop_ridership is a CSV with a stop_key column and a column named for ridership_metric
# in stop_improvement_standards.txt, such as average_weekday_boardings.
""",
    "output_dir": """
# --- Output and Python ---
# python_exe defaults to this interpreter. gis_python_exe defaults to python_exe.
""",
}


@dataclass(frozen=True)
class Job:
    """One trusted repository entry point and its input requirements."""

    profile: str
    script: str
    modules: str = "pandas"
    needs: str = ""


# A problem recorded under any key in a job's needs blocks that job alone. Keys name
# inputs (tides, tods, shapes, ...), route lists (exclusions, express), holidays.txt
# and settings that only some jobs read (period, gis, otp_target, ...).
JOBS = {
    "archive": Job("history", "field_tools/gtfs_service_change_dates", "pandas openpyxl"),
    "calendar": Job("qa", "gtfs_data_quality/gtfs_calendar_inspector", needs="exclusions"),
    "headways": Job("scheduled", "gtfs_exports/headway_span_exporter", needs="exclusions"),
    "route_stops": Job(
        "scheduled", "gtfs_exports/route_stops_exporter", needs="exclusions route_stop_inventory"
    ),
    "interlining": Job(
        "scheduled", "gtfs_exports/interlined_routes_exporter", needs="blocks exclusions"
    ),
    "hours": Job(
        "scheduled",
        "gtfs_exports/scheduled_service_hours",
        "pandas openpyxl",
        "tods holidays exclusions period tods_flag layover_policy",
    ),
    "tides_qaqc": Job(
        "operations", "operations_tools/tides_qaqc", "", "period exclusions tides_routes"
    ),
    "otp": Job(
        "operations",
        "operations_tools/otp_runtime",
        "pandas matplotlib",
        "tides times holidays exclusions period otp_target tides_routes",
    ),
    "ridership": Job(
        "ridership",
        "ridership_tools/ridership_from_tides",
        "pandas matplotlib",
        "tides apc holidays exclusions period tides_routes",
    ),
    "ntd": Job(
        "ntd", "ridership_tools/ntd_route_productivity", "pandas openpyxl", "period exclusions"
    ),
    "ridecheck": Job(
        "ridecheck", "conversion_tools/prepare_ridecheck", "pandas openpyxl", "exclusions"
    ),
    "max_load": Job(
        "crowding",
        "ridership_tools/load_factor_monitor",
        "pandas openpyxl",
        "max_load exclusions express",
    ),
    "spacing": Job(
        "spatial", "stop_analysis/stop_spacing_flagger_{gis}", needs="shapes exclusions gis spacing"
    ),
    "coverage": Job(
        "coverage",
        "service_coverage/gtfs_service_demographics_{gis}",
        needs="demographics exclusions express gis coverage_miles period",
    ),
    "title_vi": Job(
        "title_vi",
        "service_coverage/title_vi_minority_classifier_{gis}",
        "pandas",
        "exclusions period shapes fixed",
    ),
    "route_diff": Job("changes", "stop_analysis/gtfs_route_diff", needs="proposed"),
    "stop_diff": Job(
        "changes", "stop_analysis/gtfs_stop_diff", needs="proposed stop_key stop_scope"
    ),
    "stop_survey": Job(
        "facilities", "facilities_tools/stop_upgrades_survey", needs="exclusions stop_amenities"
    ),
    "stop_flags": Job(
        "facilities",
        "facilities_tools/stop_upgrades_flagger",
        "pandas openpyxl",
        "stop_amenities stop_inventory stop_ridership stop_standards",
    ),
    # Read only successful results from this run. Keep this job last.
    "route_profile": Job(
        "route_profile",
        "gtfs_exports/route_profile",
        "pandas openpyxl",
        "period fixed exclusions holidays layover_policy profile_settings",
    ),
}
SCHEDULE_JOBS = {"calendar", "hours", "interlining"}
# Finite upper boundaries for the Census B19001 household income bands.
INCOME_LIMITS = (
    10000,
    15000,
    20000,
    25000,
    30000,
    35000,
    40000,
    45000,
    50000,
    60000,
    75000,
    100000,
    125000,
    150000,
    200000,
)
TITLE_VI_THRESHOLDS = {
    "major_service_change_pct": ("Major service change", "%"),
    "disparate_impact_pct_points": ("Disparate impact", " percentage points"),
    "disproportionate_burden_pct_points": ("Disproportionate burden", " percentage points"),
}
# Blank thresholds mean no agency rule. Keep suggested values in comments only.
OPTIONAL_PROFILE_SETTINGS = {
    "run_settings": {
        "ridecheck_period_type": "signup",
        "ridecheck_start_date": "",
        "ridecheck_end_date": "",
        "ridecheck_units": "unconfirmed",
        "ridecheck_stop_source": "auto",
        "ridecheck_route_field": "ROUTE_NAME",
        "ridecheck_stop_field": "STOP_ID",
        "ridecheck_stop_flags": "false",
    },
    "agency_settings": {
        "fiscal_year_start_month": "",
        "layover_in_revenue_hours": "true",
        "low_income_cutoff": "",
        "title_vi_service_area": "",
        "title_vi_geography": "block_group",
        "title_vi_acs_end_year": "2023",
        "title_vi_census_vintage": "",
        "title_vi_area_minority_pct": "",
        "title_vi_express_by_stops": "false",
        **dict.fromkeys(TITLE_VI_THRESHOLDS, ""),
    },
    "service_standards": {
        "min_daily_trips": "",
        "min_layover_minutes": "",
        "min_interline_minutes": "",
        "min_recovery_pct": "",
        "target_recovery_pct": "",
        "max_recovery_pct": "",
        "recovery_basis": "running_time",
    },
}
OPTIONAL_PROFILE_GUIDE = {
    "run_settings": """# Ridecheck settings. Leave dates blank until confirmed for all files.
# ridecheck_period_type = signup
# ridecheck_start_date =
# ridecheck_end_date =
# ridecheck_units = unconfirmed
# ridecheck_stop_source = auto
# ridecheck_route_field = ROUTE_NAME
# ridecheck_stop_field = STOP_ID
# ridecheck_stop_flags = false
""",
    "agency_settings": """# Optional operating rules.
# fiscal_year_start_month = 7
# layover_in_revenue_hours = true
# Optional coverage rules. Use an ACS B19001 upper boundary in dollars.
# low_income_cutoff = 50000
# title_vi_service_area = ../data/adopted_area.gpkg
# title_vi_geography = block_group
# Five-year B03002 folder only. 2023 selects ACS 2019-2023.
# title_vi_acs_end_year = 2023
# Optional monthly monitoring settings. Label prepared layers only.
# title_vi_census_vintage =
# Inclusive percentage instead of strictly above the polygon share.
# title_vi_area_minority_pct =
# Use a majority of distinct passenger stops, including ties, on express_routes.txt.
# title_vi_express_by_stops = false
# Optional Title VI review thresholds. Blank or omitted disables each rule.
# Enter percent change for service and percentage points for equity gaps.
# major_service_change_pct =
# disparate_impact_pct_points =
# disproportionate_burden_pct_points =
""",
    "service_standards": """# Optional examples for the pre-service review. Set only adopted rules.
# Minimum passenger trips per stop on the selected weekday. Blank disables the check.
min_daily_trips =
# min_layover_minutes = 5
# min_interline_minutes = 3
# min_recovery_pct = 10
# target_recovery_pct = 15
# max_recovery_pct = 20
# recovery_basis = running_time
# Use cycle_time to include the layover in the denominator.
""",
}

# Settings files written before a key existed fall back to its default.
OPTIONAL_SETTINGS = {
    "employment_csv",
    "route_stop_inventory",
    "bus_seats",
    "express_load_factor_limit",
    "local_load_factor_limit",
    "ntd_workbook",
    "max_load_workbook",
    "ridecheck_folder",
    "census_csv",
    "census_shp",
    "title_vi_census",
    "allow_unfiltered_census",
    "archive_operating_days",
    "clever_folder",
    "clever_crosswalk",
    "clever_routes",
    "tides_routes",
    "route_key",
    "gtfs",
    "gtfs_current",
    "gtfs_historical",
    "gtfs_expected_periods",
    "stop_amenities",
    "stop_ridership",
}
ROUTE_KEYS = {
    "auto": "route_id or route_short_name",
    "route_id": "route_id",
    "route_short_name": "route_short_name",
}
ROUTE_LIST_COLUMNS = ["list", "entry", "status", "route_ids", "route_short_names"]
PROFILES = {j.profile for j in JOBS.values()}
ERRORS = (OSError, ValueError, csv.Error, zipfile.BadZipFile, RuntimeError, EOFError)


def templates(folder: Path, sample: bool = False) -> None:
    """Create missing files only, keeping all existing planner edits."""
    folder.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, values in DEFAULTS.items():
        settings = values.copy()
        if sample and name == "input_paths":
            settings.update(
                gtfs="../sample_data/gtfs/current/dc_2026.zip",
                tods="../sample_data/tods/tods_current.zip",
                stop_visits="../sample_data/tides/stop_visits.csv",
                trips_performed="../sample_data/tides/trips_performed.csv",
            )
        notes = INPUT_GROUPS if name == "input_paths" else {}
        files[name] = GUIDE[name] + "".join(
            notes.get(k, "")
            + (
                f'{k} = ""\n'
                if k.startswith(
                    (
                        "clever_",
                        "census_",
                        "employment_csv",
                        "ntd_",
                        "max_load_",
                        "ridecheck_",
                        "title_vi_census",
                    )
                )
                and not v
                else f"{k} = {v}\n"
            )
            for k, v in settings.items()
        )
        files[name] += OPTIONAL_PROFILE_GUIDE.get(name, "")
    for name in LISTS:
        files[name] = "# One route per line, read as set by route_key in agency_settings.txt.\n"
    files["non_revenue_routes"] += (
        "# Use a trailing * for a prefix, e.g. 9999*. Also filters raw CLEVER exports.\n"
    )
    files[OPERATING] = (
        "# Subset of non_revenue_routes.txt for hours and pre-service PVR.\n"
        "# List only isolated internal operating blocks, one route per line.\n"
    )
    files["holidays"] = "# Optional additional Holiday dates, one YYYY-MM-DD per line.\n"
    files["time_periods"] = PERIODS
    files["county_fips"] = COUNTY_FIPS
    files[STANDARDS_FILE] = STANDARDS
    if sample:
        files["express_routes"] = "DC_R20\n"
    for name, body in files.items():
        path = folder / f"{name}.txt"
        if not path.exists():
            with path.open("x", encoding="utf-8") as handle:
                handle.write(body)
    LOG.info("Settings in %s", folder)


def lines(path: Path) -> list[str]:
    """Read a UTF-8 text file, allowing a BOM and full-line comments."""
    rows = path.read_text(encoding="utf-8-sig").splitlines()
    return [s.strip() for s in rows if s.strip() and not s.lstrip().startswith("#")]


def split(text: str) -> list[str]:
    """Read a comma-separated list without converting identifiers to numbers."""
    return [x.strip() for x in text.split(",") if x.strip()]


def current_feed(path: Path) -> Path:
    """Resolve a ZIP, extracted folder or parent folder with exactly one candidate."""
    if not path.is_dir() or (path / "routes.txt").is_file():
        return path
    candidates = sorted(
        p
        for p in path.iterdir()
        if (p.is_file() and p.suffix.lower() == ".zip") or (p / "routes.txt").is_file()
    )
    if len(candidates) != 1:
        raise ValueError(
            f"gtfs_current needs one ZIP or extracted feed in {path}. "
            f"Found {len(candidates)}. Move other snapshots to gtfs_historical."
        )
    return candidates[0].resolve()


def title_vi_threshold_met(cfg: Mapping[str, str], key: str, value: float) -> bool | None:
    """Test one signed percent change or adverse gap. None means the rule is disabled."""
    if key not in TITLE_VI_THRESHOLDS:
        raise ValueError(f"Unknown Title VI threshold: {key}")
    if not cfg.get(key):
        return None
    if not math.isfinite(value):
        raise ValueError(f"Expected a finite measurement for {key}.")
    change = abs(value) if key == "major_service_change_pct" else value
    return change >= float(cfg[key])


def read_settings(
    folder: Path,
    sections: Sequence[str],
    *,
    allow_partial: bool = False,
    validate_title_vi: bool = True,
) -> dict[str, str]:
    """Read the requested sections without resolving any batch input paths."""
    cfg: dict[str, str] = {}
    for section in sections:
        defaults = DEFAULTS[section]
        optional = OPTIONAL_PROFILE_SETTINGS.get(section, {})
        path = folder / f"{section}.txt"
        for line in lines(path):
            key, sep, value = line.partition("=")
            key = key.strip().lower()
            # Keep older agency profiles usable without carrying retired settings into runs.
            if sep and section == "agency_settings" and key == "spare_ratio_pct":
                continue
            if not sep or (key not in defaults and key not in optional) or key in cfg:
                raise ValueError(f"{path.name}: duplicate or unknown setting {key!r}")
            cfg[key] = value.strip().strip('"')
        for key, fallback in optional.items():
            cfg.setdefault(key, fallback)
        for key in OPTIONAL_SETTINGS & defaults.keys():
            cfg.setdefault(key, defaults[key])
        missing = defaults.keys() - cfg.keys()
        if missing and allow_partial:
            cfg.update({key: defaults[key] for key in missing})
        elif missing:
            raise ValueError(f"{path.name}: missing keys {sorted(missing)}")
    if "agency_settings" in sections:
        for key in TITLE_VI_THRESHOLDS:
            if not validate_title_vi or not cfg[key]:
                continue
            try:
                threshold = float(cfg[key])
            except ValueError:
                threshold = math.nan
            if not math.isfinite(threshold) or not 0 < threshold <= 100:
                raise ValueError(f"{key} must be greater than 0 and at most 100, or blank.")
        if cfg["stop_key"] not in {"stop_code", "stop_id"}:
            raise ValueError("stop_key must be one of ['stop_code', 'stop_id']")
        if cfg["route_key"] not in ROUTE_KEYS:
            raise ValueError(f"route_key must be one of {sorted(ROUTE_KEYS)}")
    return cfg


def settings_from(folder: Path) -> dict[str, str]:
    """Read the four key/value files and check the settings every job shares."""
    # Change thresholds belong to the pre-service review. Neither monthly job uses them.
    cfg = read_settings(folder, list(DEFAULTS), validate_title_vi=False)
    for key in DEFAULTS["input_paths"]:
        if cfg[key]:
            path = folder / Path(cfg[key]).expanduser()
            # Resolving a virtual environment's python follows its symlink to the
            # base install, which lacks the environment's packages.
            cfg[key] = str(os.path.abspath(path) if key.endswith("python_exe") else path.resolve())
    # The command builder runs in a settings snapshot. Resolve this path here.
    if cfg.get("title_vi_service_area"):
        cfg["title_vi_service_area"] = os.path.abspath(folder / cfg["title_vi_service_area"])
    if cfg["gtfs_current"]:
        resolved = str(current_feed(Path(cfg["gtfs_current"])))
        if cfg["gtfs"] and cfg["gtfs"] != resolved:
            raise ValueError("Conflicting gtfs and gtfs_current. Keep just one current feed.")
        cfg["gtfs"] = resolved
        cfg["gtfs_current"] = resolved
    if not cfg["gtfs"]:
        raise ValueError("Set gtfs_current or gtfs in input_paths.txt to a GTFS directory or ZIP.")
    if cfg["exclude_events"] not in {"true", "false"}:
        raise ValueError("exclude_events must be one of ['false', 'true']")
    return cfg


# Copied from utils/stop_amenities_helpers.py. Keep the two identical.
def load_stop_standards(
    path: Optional[Path], defaults: Mapping[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Read optional stop improvement standards on top of *defaults*.

    The file holds ``key = value`` lines. Blank lines and lines starting with
    ``#`` are ignored, and a key with a blank value keeps its default. A
    missing, empty or comment-only file keeps every default. A partial file
    changes only the keys it supplies. Thresholds are boardings in the units of
    ``ridership_metric``, a daily average, so monthly totals never meet a daily
    threshold.

    Args:
        path: ``stop_improvement_standards.txt``, or ``None``.
        defaults: ``ridership_metric`` plus each accepted ``*_min_boardings``
            key. Keys outside *defaults* are rejected.

    Returns:
        ``(values, sources)``. *values* holds the metric as text and each
        threshold as a float. *sources* maps every key to ``"default"`` or
        ``"<file name>:<line>"``.

    Raises:
        ValueError: Every problem found, each with the file name, line and a
            correction: unknown or repeated keys, a line without ``=``, an
            unsupported metric, or a threshold that is negative, not a
            number or not finite.
    """
    metrics = (
        "average_weekday_boardings",
        "average_saturday_boardings",
        "average_sunday_boardings",
        "average_daily_boardings",
    )
    values: Dict[str, Any] = {
        k: (str(v) if k == "ridership_metric" else float(v)) for k, v in defaults.items()
    }
    sources = dict.fromkeys(defaults, "default")
    if path is None or not Path(path).exists():
        return values, sources
    source = Path(path)
    try:
        lines = source.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{source.name}: cannot read the file ({exc}).") from exc
    problems: List[str] = []
    seen: Dict[str, int] = {}
    for number, text in enumerate(lines, start=1):
        line = text.strip()
        if not line or line.startswith("#"):
            continue
        where = f"{source.name} line {number}"
        key, sep, raw = line.partition("=")
        key, value = key.strip().lower(), raw.strip().strip('"').strip()
        if not sep:
            problems.append(f"{where}: expected 'key = value', found {line!r}.")
            continue
        if key not in defaults:
            problems.append(
                f"{where}: unknown setting {key!r}. Use one of {', '.join(sorted(defaults))}."
            )
            continue
        if key in seen:
            problems.append(f"{where}: {key} repeats line {seen[key]}. Keep one line.")
            continue
        seen[key] = number
        if not value:
            continue
        if key == "ridership_metric":
            if value not in metrics:
                problems.append(
                    f"{where}: ridership_metric {value!r} is not supported. Use one of "
                    f"{', '.join(metrics)}. Convert monthly totals to a daily average first."
                )
                continue
            values[key] = value
        else:
            try:
                number_value = float(value.replace(",", ""))
            except ValueError:
                number_value = math.nan
            if not math.isfinite(number_value) or number_value < 0:
                problems.append(
                    f"{where}: {key} must be a number of boardings, zero or more, not "
                    f"{value!r}. For example: {key} = {float(defaults[key]):g}"
                )
                continue
            values[key] = number_value
        sources[key] = f"{source.name}:{number}"
    if problems:
        raise ValueError(" | ".join(problems))
    return values, sources


def setting_problems(cfg: dict[str, str]) -> dict[str, str]:
    """Check settings that only some jobs read, keyed by the need that blocks those jobs."""

    def positive(key: str, limit: float = math.inf) -> float:
        try:
            value = float(cfg[key])
        except ValueError:
            value = math.nan
        if not (math.isfinite(value) and 0 < value <= limit):
            upper = "" if limit == math.inf else f" up to {limit:g}"
            raise ValueError(f"{key} must be a positive number{upper}, not {cfg[key]!r}.")
        return value

    def choice(key: str, allowed: set[str]) -> None:
        if cfg[key] not in allowed:
            raise ValueError(f"{key} must be one of {sorted(allowed)}, not {cfg[key]!r}.")

    def period() -> None:
        start, end = cfg["period_start"], cfg["period_end"]
        if not start and not end:
            return
        try:
            first = dt.datetime.strptime(start, "%Y-%m-%d").date()
            last = dt.datetime.strptime(end, "%Y-%m-%d").date()
            # strptime accepts 2026-1-11, which reads as another date once hyphens go.
            ok = first.isoformat() == start and last.isoformat() == end and first <= last
        except ValueError:
            ok = False
        if not ok:
            raise ValueError(
                "Set period_start and period_end as YYYY-MM-DD, start first, or leave both blank."
            )

    def gis() -> None:
        if not cfg["projected_epsg"].isdigit() or int(cfg["projected_epsg"]) <= 0:
            raise ValueError(f"projected_epsg must be an EPSG code, not {cfg['projected_epsg']!r}.")
        choice("gis_backend", {"auto", "arcpy", "gpd"})

    def spacing() -> None:
        if positive("min_spacing_ft") >= positive("long_spacing_ft"):
            raise ValueError("min_spacing_ft must be below long_spacing_ft.")

    def max_load() -> None:
        if not cfg["bus_seats"].isdecimal() or int(cfg["bus_seats"]) <= 0:
            raise ValueError("Set bus_seats to a positive whole number in agency_settings.txt.")
        positive("express_load_factor_limit")
        positive("local_load_factor_limit")

    checks = {
        "max_load": max_load,
        "period": period,
        "gis": gis,
        "spacing": spacing,
        "otp_target": lambda: positive("otp_target_pct", 100),
        "coverage_miles": lambda: positive("coverage_miles"),
        "tods_flag": lambda: choice("tods_movements_complete", {"true", "false"}),
        "layover_policy": lambda: choice("layover_in_revenue_hours", {"true", "false"}),
        "stop_scope": lambda: choice("stop_scope", {"all_stops", "after_routes"}),
        "route_stop_inventory": lambda: choice(
            "route_stop_inventory", {"off", "served", "all", "passenger"}
        ),
    }
    problems = {}
    for need, check in checks.items():
        try:
            check()
        except ValueError as exc:
            problems[need] = str(exc)
    return problems


def route_entries(path: Path) -> list[str]:
    """Read route lists, accepting a prefix only on the non-revenue list."""
    entries = [line.partition("#")[0].strip() for line in lines(path)]
    if path.stem == "non_revenue_routes":
        for entry in entries:
            if entry == "*" or "*" in entry[:-1]:
                raise ValueError(f"Use an exact route or a prefix with one trailing *: {entry!r}")
    return entries


def route_matches(
    entry: str, routes: dict[str, str], key: str, *, prefix: bool = False
) -> set[str]:
    """Return the route_ids a route-list entry names under the route_key setting."""
    if prefix:
        by_id = {r for r in routes if r.startswith(entry[:-1])}
        by_name = {r for r, s in routes.items() if s.startswith(entry[:-1])}
    else:
        by_id = {entry} & routes.keys()
        by_name = {r for r, s in routes.items() if s == entry}
    if key == "route_id":
        return by_id
    if key == "route_short_name":
        return by_name
    return by_id | by_name


def auto_facilities(cfg: dict[str, str]) -> bool:
    """Select facilities for a separate inventory, stop ridership or in-feed amenities."""
    if cfg.get("stop_amenities") or cfg.get("stop_ridership"):
        return True
    try:
        return "stop_amenities.txt" in names(Path(cfg["gtfs"]))
    except ERRORS:
        # Leave unreadable feeds to inventory() so each job gets a BLOCKED summary row.
        return False


def selection(cfg: dict[str, str], only: str = "") -> list[str]:
    """Select explicitly registered jobs in stable order."""
    profiles = set(split(cfg["profiles"]))
    if not profiles or profiles - PROFILES - {"auto", "all"}:
        raise ValueError(f"Unknown or empty profiles: {profiles}. See --list.")
    if "auto" in profiles:
        profiles.update(("qa", "scheduled"))
        if cfg.get("gtfs_historical") or cfg.get("gtfs_expected_periods"):
            profiles.add("history")
        if cfg.get("clever_folder"):
            profiles.add("operations")
        elif cfg["stop_visits"] or cfg["trips_performed"]:
            profiles.update(("operations", "ridership"))
        if cfg.get("ntd_workbook"):
            profiles.add("ntd")
        if cfg.get("ridecheck_folder"):
            profiles.add("ridecheck")
        if cfg.get("max_load_workbook"):
            profiles.add("crowding")
        if cfg["demographics"] or raw_census(cfg):
            profiles.add("coverage")
        if cfg.get("title_vi_census"):
            profiles.add("title_vi")
        if cfg["proposed_gtfs"]:
            profiles.add("changes")
        if not only and auto_facilities(cfg):
            profiles.add("facilities")
    if "all" in profiles:
        profiles.update(PROFILES)
    include, exclude = set(split(cfg["include"])), set(split(cfg["exclude"]))
    unknown = (include | exclude | set(split(only))) - JOBS.keys()
    if unknown:
        raise ValueError(f"Unknown job(s): {sorted(unknown)}. See --list.")
    wanted = {name for name, job in JOBS.items() if job.profile in profiles}
    wanted = set(split(only)) if only else (wanted | include) - exclude
    if not wanted:
        raise ValueError("No analyses selected.")
    return [name for name in JOBS if name in wanted]


@contextmanager
def table(path: Path, name: str, required: str = "") -> Generator[csv.DictReader, None, None]:
    """Stream one unambiguous CSV table, including wrapper-folder ZIP members."""
    from contextlib import ExitStack

    with ExitStack() as stack:
        if path.is_dir():
            stream = stack.enter_context((path / name).open(encoding="utf-8-sig", newline=""))
        elif path.suffix.lower() == ".zip":
            archive = stack.enter_context(zipfile.ZipFile(path))
            members = [
                m for m in archive.namelist() if m.split("/")[-1] == name and "__MACOSX/" not in m
            ]
            if len(members) != 1:
                raise ValueError(f"{path}: expected one {name}, found {len(members)}")
            stream = stack.enter_context(
                io.TextIOWrapper(archive.open(members[0]), encoding="utf-8-sig", newline="")
            )
        else:
            raise ValueError(f"Expected a folder or ZIP: {path}")
        reader = csv.DictReader(stream, strict=True)
        missing = set(required.split()) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{name} lacks {sorted(missing)}")
        yield reader


def names(path: Path) -> set[str]:
    """List feed tables without extracting them."""
    if path.is_dir():
        return {p.name for p in path.iterdir() if p.is_file()}
    with zipfile.ZipFile(path) as archive:
        return {m.split("/")[-1] for m in archive.namelist() if "__MACOSX/" not in m}


def rows(path: Path, name: str, required: str) -> Iterator[dict[str, str]]:
    """Check nonempty tables and yield normalized rows."""
    with table(path, name, required) as reader:
        count = 0
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{name}: wrong column count at line {reader.line_num}")
            count += 1
            yield {k: v.strip() for k, v in row.items()}
        if not count:
            raise ValueError(f"{name} is empty.")


@dataclass
class Feed:
    """Small inventory shared across jobs. Do not load all shapes or stop times."""

    routes: dict[str, str] = field(default_factory=dict)
    blocks: set[str] = field(default_factory=set)
    services: set[str] = field(default_factory=set)
    trips: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)
    key_error: str = ""
    span: tuple[str, str] = ("", "")
    has_shapes: bool = False
    frequencies: bool = False


def feed_routes(path: Path) -> dict[str, str]:
    """Read just the route IDs and short names for route-list resolution."""
    routes = {}
    for row in rows(path, "routes.txt", "route_id"):
        rid = row["route_id"]
        if not rid or rid in routes:
            raise ValueError(f"Missing or duplicate route_id {rid!r}")
        routes[rid] = row.get("route_short_name", "")
    return routes


def inspect_feed(path: Path, key: str) -> Feed:
    """Check core GTFS tables, service range, blocks and the chosen stop key."""
    files = names(path)
    feed = Feed(routes=feed_routes(path))
    blanks = 0
    for row in rows(path, "trips.txt", "route_id service_id trip_id"):
        tid = row["trip_id"]
        if not row["service_id"]:
            raise ValueError(f"Missing service_id for trip {tid!r}")
        if not tid or tid in feed.trips or row["route_id"] not in feed.routes:
            raise ValueError(f"Check duplicate/empty trip_id or unknown route for {tid!r}")
        feed.trips.add(tid)
        feed.services.add(row["service_id"])
        if row.get("block_id"):
            feed.blocks.add(row["block_id"])
        else:
            blanks += 1
        feed.has_shapes |= bool(row.get("shape_id"))
    if blanks:
        feed.notes.append(f"{blanks} trips lack block_id")
    keys = Counter(r.get(key, "") for r in rows(path, "stops.txt", "stop_id stop_name"))
    duplicates = [k for k, n in keys.items() if k and n > 1]
    if keys[""] or duplicates:
        feed.key_error = (
            f"{key}: {keys['']} blanks, {len(duplicates)} duplicate keys {duplicates[:5]}"
        )
        feed.notes.append(feed.key_error)
    with table(
        path, "stop_times.txt", "trip_id stop_id stop_sequence arrival_time departure_time"
    ) as t:
        if not next(t, None):
            raise ValueError("Empty stop_times.txt")
    if "frequencies.txt" in files:
        with table(path, "frequencies.txt") as t:
            feed.frequencies = bool(next(t, None))
    dates = []
    if "calendar.txt" in files:
        with table(
            path,
            "calendar.txt",
            "service_id start_date end_date monday tuesday wednesday "
            "thursday friday saturday sunday",
        ) as t:
            for r in t:
                if r["service_id"] in feed.services:
                    dates.extend([r["start_date"], r["end_date"]])
    if "calendar_dates.txt" in files:
        with table(path, "calendar_dates.txt", "service_id date exception_type") as t:
            dates.extend(
                r["date"]
                for r in t
                if r["exception_type"] == "1" and r["service_id"] in feed.services
            )
    if not dates:
        raise ValueError("No calendar dates for any trip service_id.")
    for d in set(dates):
        if not d or len(d) != 8:
            raise ValueError(f"Invalid GTFS calendar date {d!r}")
        dt.datetime.strptime(d, "%Y%m%d")
    feed.span = min(dates), max(dates)
    feed.has_shapes &= "shapes.txt" in files
    return feed


def check_periods(path: Path) -> None:
    """Require nonoverlapping time periods covering 24 hours."""
    labels: set[str] = set()
    minutes = [0] * 1440
    for line in lines(path):
        label, interval = line.split("#", 1)[0].split("=", 1)
        label = label.strip().casefold()
        if not label or label in labels:
            raise ValueError(f"Duplicate or empty period {label!r}")
        labels.add(label)
        start, end = (s.strip() for s in interval.split("-"))
        first = dt.datetime.strptime(start, "%H:%M")
        a = first.hour * 60 + first.minute
        b = 1440
        if end != "24:00":
            last = dt.datetime.strptime(end, "%H:%M")
            b = last.hour * 60 + last.minute
        for i in range(a, b + 1440 if b < a else b):
            minutes[i % 1440] += 1
    for i, count in enumerate(minutes):
        if count != 1:
            raise ValueError(f"time_periods.txt: gap or overlap at {i // 60:02}:{i % 60:02}")


@lru_cache(maxsize=4096)
def service_day(value: str) -> str:
    """Normalize common TIDES date formats for the visit-to-trip check.

    A time after the date, as database exports write it (``2026-01-05 00:00:00`` or
    ``2026-01-05T00:00:00``), is ignored, as the TIDES scripts ignore it.
    """
    day = value.strip().replace("T", " ").split(" ")[0]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y%m%d"):
        try:
            return dt.datetime.strptime(day, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError(f"Invalid TIDES service_date {value!r}")


@dataclass
class Inventory:
    """Findings isolated by input so independent reports may still run."""

    feed: Feed
    blocked: dict[str, str] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    routes: dict[str, list[str]] = field(default_factory=dict)
    excluded: list[str] = field(default_factory=list)
    omit_trips: set[str] = field(default_factory=set)
    omit_blocks: set[str] = field(default_factory=set)
    operating_trips: set[str] = field(default_factory=set)
    operating_blocks: set[str] = field(default_factory=set)

    counties: list[str] = field(default_factory=list)
    holidays: list[str] = field(default_factory=list)
    period: tuple[str, str] = ("", "")
    route_entries: list[dict[str, str]] = field(default_factory=list)
    standards: dict[str, Any] = field(default_factory=dict)
    snapshots: list[dict[str, Any]] = field(default_factory=list)

    def hours_view(self) -> Inventory:
        """Restore only the explicitly retained non-revenue work for the hours job."""
        operating = set(self.routes.get(OPERATING, []))
        return replace(
            self,
            excluded=sorted(set(self.excluded) - operating),
            omit_trips=self.omit_trips - self.operating_trips,
            omit_blocks=self.omit_blocks - self.operating_blocks,
        )

    def block(self, need: str, message: str) -> None:
        """Record a problem that blocks every job needing *need*."""
        self.blocked[need] = " | ".join(filter(None, (self.blocked.get(need), message)))


def _parquet_rows(
    path: Path, required: str = "", fields: set[str] | None = None, header: bool = False
) -> Iterator[dict[str, str]]:
    """Stream one row group at a time with the same text and blank rules as CSV."""
    try:
        from importlib import import_module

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
            missing = set(required.split()) - set(names)
            if not names or not all(names) or len(names) != len(set(names)) or missing:
                raise ValueError(f"Invalid headings or missing fields {sorted(missing)}")
            if header:
                yield dict.fromkeys(names, "")
                return
            selected = [c for c in names if fields is None or c in fields]
            for i in range(reader.num_row_groups):
                batch = reader.read_row_group(i, columns=selected)
                if any(field.type != pa.string() for field in batch.schema):
                    batch = batch.cast(pa.schema([(c, pa.string()) for c in batch.column_names]))
                keys = batch.column_names
                for part in batch.to_batches():
                    arrays = [col.to_numpy(zero_copy_only=False) for col in part.columns]
                    for row in zip(*arrays):
                        yield {k: v.strip() if v is not None else "" for k, v in zip(keys, row)}
    except Exception as exc:
        raise ValueError(f"Could not read Parquet table {path}: {exc}") from exc


def _table_files(path: Path, stem: str) -> list[Path]:
    """Return a table file, or a folder's files whose names contain the table name."""
    if not path.is_dir():
        return [path]
    files = sorted(
        p
        for p in path.iterdir()
        if p.is_file() and stem in p.name.casefold() and p.suffix.casefold() in {".csv", ".parquet"}
    )
    if not files:
        raise ValueError(f"No {stem} CSV or Parquet file in {path}")
    if len({p.suffix.casefold() for p in files}) > 1:
        raise ValueError(f"Both CSV and Parquet match {stem} in {path}. Keep one format.")
    return files


def _inspect_rows(path: Path, keys: str, optional: str, stem: str = "") -> Iterator[dict[str, str]]:
    """Read only the fields needed by the TIDES preflight from Parquet."""
    for file in _table_files(path, stem):
        if file.suffix.casefold() == ".parquet":
            yield from _parquet_rows(file, keys, set((keys + " " + optional).split()))
        else:
            yield from rows(file.parent, file.name, keys)


def tides_routes(cfg: dict[str, str], inv: Inventory) -> list[str]:
    """Return the GTFS route_ids that TIDES analysis expects, whatever the input source.

    The scope comes from GTFS and the settings, never from the routes TIDES happens to
    contain, so QA still reports a listed route that has no records at all.

    Args:
        cfg: Settings with an optional comma-separated ``tides_routes``.
        inv: Inventory holding the GTFS routes and the routes the route lists exclude.

    Returns:
        The listed route_ids, or every route the route lists keep when none are listed.

    Raises:
        ValueError: If a listed route_id is absent from GTFS or excluded by a route list.
    """
    eligible = sorted(inv.feed.routes.keys() - set(inv.excluded))
    listed = sorted(set(split(cfg.get("tides_routes", ""))))
    if not listed:
        return eligible
    unknown = [r for r in listed if r not in inv.feed.routes]
    if unknown:
        raise ValueError(f"tides_routes lists route_ids absent from GTFS: {unknown[:8]}")
    excluded = [r for r in listed if r in inv.excluded]
    if excluded:
        raise ValueError(f"tides_routes lists routes the route lists exclude: {excluded[:8]}")
    return listed


def inspect_tides(cfg: dict[str, str], inv: Inventory) -> None:
    """Check same-day revenue joins, GTFS compatibility, timepoints and APC counts."""
    if not cfg["stop_visits"] or not cfg["trips_performed"]:
        raise ValueError("Supply both stop_visits and trips_performed CSV or Parquet files.")
    visits, trips = Path(cfg["stop_visits"]), Path(cfg["trips_performed"])
    keys = "service_date trip_id_performed"
    scope = set(split(cfg.get("tides_routes", "")))
    revenue = set()
    unknown = set()
    dates = set()
    for row in _inspect_rows(
        trips, keys + " route_id", "schedule_relationship trip_type", "trips_performed"
    ):
        if row.get("schedule_relationship", "").lower() == "canceled":
            continue
        if (row.get("trip_type") or "In service").lower() != "in service":
            continue
        day = service_day(row["service_date"])
        if cfg["period_start"] and not inv.period[0] <= day <= inv.period[1]:
            continue
        if row["route_id"] in inv.excluded or not row["trip_id_performed"]:
            continue
        if scope and row["route_id"] not in scope:
            continue
        dates.add(day)
        revenue.add((day, row["trip_id_performed"]))
        if row["route_id"] not in inv.feed.routes:
            unknown.add(row["route_id"])
    if not revenue:
        where = " on the tides_routes" if scope else ""
        raise ValueError(f"No eligible revenue trips{where} in the selected period.")
    outside = sum(not inv.feed.span[0] <= d <= inv.feed.span[1] for d in dates)
    if outside == len(dates):
        raise ValueError("TIDES dates fall entirely outside the GTFS range.")
    notes = []
    if outside:
        notes.append(f"{outside} observed dates outside GTFS range")
    if unknown:
        notes.append(f"TIDES route_ids absent from GTFS: {sorted(unknown)[:8]}")
    joined = 0
    times = apc = False
    for row in _inspect_rows(
        visits,
        keys,
        "timepoint schedule_arrival_time actual_arrival_time "
        "schedule_departure_time actual_departure_time "
        "boarding_1 boarding_2 alighting_1 alighting_2",
        "stop_visits",
    ):
        day = service_day(row["service_date"])
        if (day, row["trip_id_performed"]) not in revenue:
            continue
        joined += 1
        if not times and row.get("timepoint", "1").lower() in ("1", "1.0", "true", "yes", "t"):
            times = any(
                row.get("schedule_" + t + "_time") and row.get("actual_" + t + "_time")
                for t in ("arrival", "departure")
            )
        if not apc:
            apc = all(
                any(row.get(f"{metric}_{n}", "").replace(".", "", 1).isdigit() for n in (1, 2))
                for metric in ("boarding", "alighting")
            )
    if not joined:
        raise ValueError("No matching (service_date, trip_id_performed) revenue visits.")
    if not times:
        inv.blocked["times"] = "No matched timepoints with scheduled and actual times."
    if not apc:
        inv.blocked["apc"] = "No matched visits with numeric boarding and alighting counts."
    inv.notes["tides"] = " | ".join([f"{joined:,} matched visits", *notes])


def inspect_tods(cfg: dict[str, str], inv: Inventory) -> None:
    """Screen TODS movement supplements without assuming complete block coverage."""
    complete = cfg["tods_movements_complete"] == "true"
    if not cfg["tods"]:
        if complete:
            raise ValueError("Complete movements selected without TODS.")
        inv.notes["tods"] = "GTFS only. No total vehicle or deadhead hours."
        return
    path = Path(cfg["tods"])
    files = names(path)
    if files & {"deadheads.txt", "deadhead_times.txt"}:
        raise ValueError("Legacy TODS v1 tables detected. Supply 2.1 supplements.")
    blocks, known, movements = set(), set(), set()
    for r in rows(path, "trips_supplement.txt", "trip_id"):
        if r.get("block_id"):
            blocks.add(r["block_id"])
        if (
            r["trip_id"] in inv.omit_trips
            or r.get("block_id") in inv.omit_blocks
            or r.get("route_id") in inv.excluded
        ):
            raise ValueError("TODS references excluded trips, routes or blocks. Reconcile inputs.")
        known.add(r["trip_id"])
        if r.get("TODS_trip_type"):
            movements.add(r["trip_id"])
    if complete and (inv.feed.blocks - inv.omit_blocks) - blocks:
        raise ValueError("TODS marked complete but scheduled blocks lack supplements.")
    if not (blocks & inv.feed.blocks or known & inv.feed.trips):
        raise ValueError("TODS has no common block or trip IDs with GTFS.")
    if movements:
        timed = {
            r["trip_id"]
            for r in rows(path, "stop_times_supplement.txt", "trip_id stop_sequence stop_id")
        }
        if movements - timed - inv.feed.trips:
            raise ValueError("TODS movement trips lack matching stop times.")
    if complete and not movements:
        raise ValueError("Cannot confirm complete TODS without movement records.")
    inv.notes["tods"] = f"{len(blocks & inv.feed.blocks)} shared blocks. " + (
        "Completeness asserted by planner."
        if complete
        else "TODS completeness unconfirmed. Total vehicle hours withheld."
    )


def raw_census(cfg: dict[str, str]) -> bool:
    """Treat a partial pair as a request so the planner sees the missing input."""
    return bool(cfg.get("census_csv") or cfg.get("census_shp"))


def complete_shapefile(path: Path) -> bool:
    """Require the geometry, index, attributes and coordinate system."""
    return path.suffix.lower() == ".shp" and all(
        path.with_suffix(ext).is_file() for ext in (".shp", ".shx", ".dbf", ".prj")
    )


def census_counties(path: Path, allow_all: str) -> list[str]:
    """Validate the county list before starting any GIS work."""
    if allow_all not in {"true", "false"}:
        raise ValueError("allow_unfiltered_census must be true or false.")
    codes: dict[str, None] = {}
    try:
        rows = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        rows = []
    for number, row in enumerate(rows, 1):
        words = row.partition("#")[0].split()
        if words:
            code = words[0]
            if len(code) != 5 or not code.isascii() or not code.isdigit():
                raise ValueError(f"{path.name} line {number} needs a 5-digit county FIPS code.")
            codes[code] = None
    if not codes and allow_all != "true":
        raise ValueError(
            "Add county codes to county_fips.txt or explicitly set "
            "allow_unfiltered_census = true in run_settings.txt for all counties."
        )
    return list(codes)


def joined_counties(path: Path, gis: str) -> set[str]:
    """Read county codes from a saved join without loading its geometries or importing GIS."""
    if not complete_shapefile(path) or not path.with_suffix(".prj").stat().st_size:
        raise ValueError(f"Resume needs joined.shp and its SHX, DBF and PRJ files: {path}")
    with path.open("rb") as shape:
        header = shape.read(100)
    if len(header) != 100 or int.from_bytes(header[32:36], "little") not in (5, 15, 25):
        raise ValueError(f"Expected Census block polygons in {path}")
    with path.with_suffix(".dbf").open("rb") as table:
        head = table.read(32)
        count = int.from_bytes(head[4:8], "little")
        start = int.from_bytes(head[8:10], "little")
        width = int.from_bytes(head[10:12], "little")
        if not count or width < 2 or start < 65:
            raise ValueError("Invalid or empty joined DBF.")
        offset = 1
        fields = {}
        for _ in range((start - 33) // 32):
            desc = table.read(32)
            if len(desc) != 32 or offset + desc[16] > width:
                raise ValueError("Invalid joined DBF field descriptor.")
            name = desc[:11].split(b"\0")[0].decode("ascii", "replace").upper()
            fields[name] = slice(offset, offset + desc[16])
            offset += desc[16]
        population = "POP_TOT" if gis == "arcpy" else "TOTAL_POP"
        key = fields.get("GEOID20") or fields.get("FIPS")
        if population not in fields or key is None:
            raise ValueError(f"Resume with {gis} requires {population} and GEOID20 or FIPS.")
        table.seek(start)
        found = set()
        for _ in range(count):
            row = table.read(width)
            if len(row) != width:
                raise ValueError("Truncated joined DBF.")
            if row[:1] == b"*":
                continue
            code = row[key].strip()[:5]
            if len(code) != 5 or not code.isdigit():
                raise ValueError("Invalid county identifier in saved join.")
            found.add(code.decode("ascii"))
    if not found:
        raise ValueError("No active records in the saved Census layer.")
    return found


def verified_counties(path: Path, python: str, cfg: dict[str, str], inv: Inventory) -> str:
    """Check new and resumed joins against the same settings before coverage starts."""
    gis = gis_backend(cfg, packages(python))
    actual = joined_counties(path, gis)
    if inv.counties and set(inv.counties) != actual:
        raise ValueError(
            "Saved counties differ from county_fips.txt. "
            f"Missing {sorted(set(inv.counties) - actual)}. "
            f"Unexpected {sorted(actual - set(inv.counties))}. Check the inputs and rebuild."
        )
    return ", ".join(sorted(actual))


def sqlite_read_uri(uri: str) -> str:
    """Keep the UNC server in SQLite's path and leave the URI authority empty."""
    if uri.startswith("file://") and not uri.startswith("file:///"):
        uri = "file:////" + uri[7:]
    return uri + "?mode=ro"


def geopackage_layer(path: Path) -> str:
    """Require an unambiguous polygon layer without loading GIS libraries."""
    try:
        with closing(sqlite3.connect(sqlite_read_uri(path.resolve().as_uri()), uri=True)) as db:
            layers = db.execute(
                "SELECT table_name, geometry_type_name FROM gpkg_geometry_columns"
            ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"Cannot read demographics GeoPackage {path}: {exc}") from exc
    if len(layers) != 1 or str(layers[0][1]).upper() not in {"POLYGON", "MULTIPOLYGON"}:
        raise ValueError(f"Provide a GeoPackage with exactly one polygon layer: {path}")
    return str(layers[0][0])


def acs_folder(cfg: dict[str, str]) -> bool:
    """Distinguish the native ACS bundle from the paired raw block downloads."""
    return bool(cfg.get("demographics")) and Path(cfg["demographics"]).is_dir()


def check_acs_folder(path: Path, year: str) -> None:
    """Check download names during preflight. The classifier validates rows at execution."""
    if not re.fullmatch(r"[0-9]{4}", year):
        raise ValueError("title_vi_acs_end_year must be a four-digit end year.")
    files = [p for p in path.iterdir() if p.is_file() and not p.name.startswith(".")]
    tables = [
        p for p in files if re.fullmatch(r"ACS.*\.B03002(?:-Data.*\.csv|.*\.zip)", p.name, re.I)
    ]
    shapes = [p for p in files if re.fullmatch(r"tl_\d{4}_\d{2}_bg\.(zip|shp)", p.name, re.I)]
    if not tables or not shapes:
        raise ValueError(f"Supply ACSDT5Y{year}.B03002 and tl_{year}_SS_bg files in {path}.")
    for table in tables:
        if not table.name.upper().startswith(f"ACSDT5Y{year}.B03002"):
            raise ValueError(f"Expected ACSDT5Y{year}.B03002, found {table.name}.")
    for shape in shapes:
        if not shape.name.lower().startswith(f"tl_{year}_"):
            raise ValueError(f"Use {year} TIGER block groups, found {shape.name}.")
        if shape.suffix.lower() == ".shp" and not complete_shapefile(shape):
            raise ValueError(f"Check SHX, DBF and PRJ files for {shape}.")


def check_demographics(cfg: dict[str, str], folder: Path, inv: Inventory) -> None:
    """Check raw or prepared inputs without importing a GIS package."""
    if not raw_census(cfg) and not cfg.get("resume_coverage"):
        path = Path(cfg["demographics"])
        if acs_folder(cfg):
            year = cfg["title_vi_acs_end_year"]
            check_acs_folder(path, year)
            inv.notes["demographics"] = f"ACS {int(year) - 4}-{year} B03002 block groups."
        elif path.suffix.lower() == ".gpkg":
            inv.notes["demographics"] = f"GeoPackage layer: {geopackage_layer(path)}."
        elif not complete_shapefile(path):
            raise ValueError(
                "Provide a demographics shapefile with SHX, DBF and PRJ, a single-layer "
                "GeoPackage or an ACS block-group folder."
            )
        return
    if not cfg.get("resume_coverage"):
        if cfg["demographics"]:
            raise ValueError("Choose demographics or raw census_csv and census_shp, not both.")
        for key in ("census_csv", "census_shp"):
            if not cfg[key] or not Path(cfg[key]).is_dir():
                raise ValueError(f"Provide a valid {key} directory for Census preparation.")
    if cfg.get("census_error"):
        raise ValueError(cfg["census_error"])
    inv.counties = census_counties(folder / "county_fips.txt", cfg["allow_unfiltered_census"])
    if cfg.get("resume_coverage"):
        return
    if not any(
        p.name.lower().endswith((".csv", ".csv.gz", ".zip")) and p.is_file()
        for p in Path(cfg["census_csv"]).rglob("*")
    ):
        raise ValueError("No CSV, CSV.GZ or ZIP downloads found under census_csv.")
    layers = list(Path(cfg["census_shp"]).rglob("tl_*_*_tabblock20.shp"))
    if not layers:
        raise ValueError("Extract TIGER tl_*_*_tabblock20.shp files under census_shp.")
    stems = {p.stem for p in layers}
    if len(stems) != len(layers):
        raise ValueError("Remove duplicate extracted TIGER layers under census_shp.")
    for archive in Path(cfg["census_shp"]).rglob("tl_*_*_tabblock20.zip"):
        if archive.stem not in stems:
            raise ValueError(f"Extract {archive} so both GIS backends see the same layers.")
    for path in layers:
        if not complete_shapefile(path):
            raise ValueError(f"Check SHX, DBF and PRJ files for {path}.")
    scope = ", ".join(inv.counties) or "all supplied counties (explicitly enabled)"
    inv.notes["demographics"] = f"{len(layers)} TIGER layer(s). Counties: {scope}."


def inventory(cfg: dict[str, str], folder: Path, jobs: list[str]) -> Inventory:
    """Resolve route names, dates and optional inputs once for all selected jobs."""
    gtfs = Path(cfg["gtfs"])
    feed = inspect_feed(gtfs, cfg["stop_key"])
    inv = Inventory(feed)
    inv.blocked.update(setting_problems(cfg))
    needed = {key for name in jobs for key in JOBS[name].needs.split()}
    inv.period = feed.span
    if cfg["period_start"] and "period" not in inv.blocked:
        inv.period = cfg["period_start"].replace("-", ""), cfg["period_end"].replace("-", "")
        if inv.period[0] < feed.span[0] or inv.period[1] > feed.span[1]:
            inv.blocked["tods"] = f"Reporting period exceeds GTFS range {feed.span}."
    if (
        not cfg["period_start"]
        and (
            dt.datetime.strptime(feed.span[1], "%Y%m%d")
            - dt.datetime.strptime(feed.span[0], "%Y%m%d")
        ).days
        > 1830
    ):
        inv.blocked["tods"] = "GTFS spans over five years. Set period_start and period_end."
    if not feed.blocks:
        inv.blocked["blocks"] = "No populated block_id values."
    if feed.key_error:
        inv.blocked["stop_key"] = feed.key_error
    if feed.frequencies:
        inv.blocked["fixed"] = "Frequency trips require expansion before schedule analysis."
    if not feed.has_shapes:
        inv.blocked["shapes"] = "Missing shapes.txt or populated shape_id."
    elif "shapes" in needed:
        try:
            with table(
                gtfs, "shapes.txt", "shape_id shape_pt_lat shape_pt_lon shape_pt_sequence"
            ) as t:
                if not next(t, None):
                    raise ValueError("Empty shapes.txt")
        except ERRORS as exc:
            inv.blocked["shapes"] = str(exc)
    key = cfg["route_key"]
    for name in LISTS:
        path = folder / f"{name}.txt"
        if name == OPERATING and not path.exists():
            inv.routes[name] = []
            continue
        if name == "holidays":
            try:
                if path.exists():
                    inv.holidays = sorted(
                        {dt.date.fromisoformat(v).isoformat() for v in lines(path)}
                    )
            except ERRORS as exc:
                inv.block("holidays", f"holidays.txt: {exc}")
            continue
        # Express routes feed coverage and load checks. Events matter only when excluded.
        need = "express" if name == "express_routes" else "exclusions"
        if name == OPERATING:
            need = "tods"
        if name == "event_routes" and cfg["exclude_events"] != "true":
            need = ""
        problems = []
        resolved = set()
        try:
            entries = route_entries(path)
        except ERRORS as exc:
            entries = []
            problems.append(f"{name}.txt: {exc}")
        for entry in entries:
            prefix = name == "non_revenue_routes" and entry.endswith("*")
            matches = route_matches(entry, feed.routes, key, prefix=prefix)
            if not matches:
                status = "no match"
                if name == "express_routes" and "max_load" in needed:
                    inv.block(
                        "max_load",
                        f"Check express_routes.txt and route_key. No match for {entry!r}.",
                    )
                if name == OPERATING:
                    problems.append(f"{name}.txt: unknown operating route {entry!r}.")
                feed.notes.append(f"{name}: no {ROUTE_KEYS[key]} matches {entry}")
            elif key == "auto" and len(matches) > 1 and not prefix:
                status = "ambiguous"
                problems.append(
                    f"{name}.txt: {entry!r} matches routes {sorted(matches)}. "
                    "List a route_id or set route_key."
                )
            else:
                status = "matched"
                resolved.update(matches)
            inv.route_entries.append(
                dict(
                    zip(
                        ROUTE_LIST_COLUMNS,
                        (
                            name,
                            entry,
                            status,
                            " ".join(sorted(matches)),
                            " ".join(sorted({feed.routes[r] for r in matches})),
                        ),
                    )
                )
            )
        for problem in problems:
            if need:
                inv.block(need, problem)
            else:
                feed.notes.append(problem + " Not used: exclude_events is false.")
        inv.routes[name] = sorted(resolved)
    excluded = set(inv.routes["non_revenue_routes"])
    operating = set(inv.routes[OPERATING])
    if operating - excluded:
        inv.block("tods", f"{OPERATING}.txt must be a subset of non_revenue_routes.txt.")
    if cfg["exclude_events"] == "true":
        excluded.update(inv.routes["event_routes"])
    inv.excluded = sorted(excluded)
    if excluded and SCHEDULE_JOBS.intersection(jobs):
        kept, removed, discarded = set(), set(), set()
        for r in rows(gtfs, "trips.txt", "trip_id route_id"):
            if r["route_id"] in excluded:
                inv.omit_trips.add(r["trip_id"])
                if r["route_id"] in operating:
                    inv.operating_trips.add(r["trip_id"])
                    if r.get("block_id"):
                        inv.operating_blocks.add(r["block_id"])
                    else:
                        inv.block("tods", "Operating work requires block_id.")
                elif r.get("block_id"):
                    discarded.add(r["block_id"])
                if r.get("block_id"):
                    removed.add(r["block_id"])
            elif r.get("block_id"):
                kept.add(r["block_id"])
        inv.omit_blocks = removed - kept
        if discarded & inv.operating_blocks:
            inv.block("tods", "Operating work shares blocks with discarded trips.")
        if removed & kept:
            inv.blocked["tods"] = (
                "Excluded and retained trips share blocks. "
                "Review exclusions before calculating hours to avoid false layovers."
            )
            inv.blocked["blocks"] = "Exclusions would create false interlining handoffs."
        elif not kept:
            inv.blocked["blocks"] = "No populated block_id values after exclusions."

    if not feed.routes.keys() - excluded:
        inv.block("exclusions", "Route filters remove every route.")
    if "tides_routes" in needed and split(cfg.get("tides_routes", "")):
        try:
            scope = tides_routes(cfg, inv)
        except ValueError as exc:
            inv.block("tides_routes", str(exc))
        else:
            kept = len(feed.routes.keys() - excluded)
            inv.notes["tides_routes"] = f"tides_routes keeps {len(scope)} of {kept} routes"
    if "tides" in needed:
        try:
            check_periods(folder / "time_periods.txt")
            inspect_tides(cfg, inv)
        except ERRORS as exc:
            inv.blocked["tides"] = str(exc)
    if "tods" in needed and "tods" not in inv.blocked:
        try:
            inspect_tods(cfg, inv.hours_view())
        except ERRORS as exc:
            inv.blocked["tods"] = str(exc)
    if "proposed" in needed:
        try:
            if not cfg["proposed_gtfs"]:
                raise ValueError("Set proposed_gtfs in input_paths.txt.")
            after = Path(cfg["proposed_gtfs"])
            if after == gtfs:
                raise ValueError("The proposed and current feed paths are identical.")
            proposed = inspect_feed(after, cfg["stop_key"])
            if proposed.key_error:
                inv.blocked["stop_key"] = "Proposed feed: " + proposed.key_error
            inv.notes["proposed"] = f"Proposed GTFS range {proposed.span}"
        except ERRORS as exc:
            inv.blocked["proposed"] = str(exc)
    if "profile_settings" in needed:
        try:
            check_periods(folder / "time_periods.txt")
            month = int(cfg.get("fiscal_year_start_month") or "1")
            if not 1 <= month <= 12:
                raise ValueError("fiscal_year_start_month must be 1 through 12.")
        except ERRORS as exc:
            inv.block("profile_settings", str(exc))
    inspect_stop_inputs(cfg, folder, inv, needed)
    if "demographics" in needed:
        try:
            check_demographics(cfg, folder, inv)
            if cfg.get("employment_csv"):
                path = Path(cfg["employment_csv"])
                if not path.is_file() or path.suffix.lower() != ".csv":
                    raise ValueError(f"Expected a workplace counts CSV at {path}")
                note = inv.notes.get("demographics", "")
                inv.notes["demographics"] = f"{note} Employment counts at {path}.".strip()
        except ERRORS as exc:
            inv.blocked["demographics"] = str(exc)
        missing = set(split(cfg["coverage_service_ids"])) - feed.services
        if missing:
            inv.blocked["demographics"] = f"Unknown coverage service_ids: {sorted(missing)}"
        cutoff = cfg.get("low_income_cutoff", "")
        if cutoff and (not cutoff.isdecimal() or int(cutoff) not in INCOME_LIMITS):
            inv.blocked["demographics"] = f"low_income_cutoff must be one of {INCOME_LIMITS}."
        if not cfg["coverage_service_ids"]:
            inv.notes["demographics"] = (
                inv.notes.get("demographics", "")
                + " All active passenger service in the reporting period."
            ).strip()
    return inv


def inspect_stop_inputs(
    cfg: dict[str, str], folder: Path, inv: Inventory, needed: set[str]
) -> None:
    """Check the stop amenity inventory, standards and stop ridership for the facility reports.

    The standards are read for every run so the run log records them. A problem blocks only
    the reports that read that input: bad standards or ridership never block the survey.
    """
    path = folder / f"{STANDARDS_FILE}.txt"
    inv.standards = {"file": str(path) if path.is_file() else "(none: defaults)"}
    try:
        values, sources = load_stop_standards(path, STOP_STANDARD_DEFAULTS)
    except ValueError as exc:
        inv.standards["error"] = str(exc)
        inv.block("stop_standards", str(exc))
        values = {"ridership_metric": STOP_STANDARD_DEFAULTS["ridership_metric"]}
    else:
        inv.standards.update(values=values, sources=sources)
        supplied = sorted(k for k, s in sources.items() if s != "default")
        inv.notes["stop_standards"] = (
            f"Standards from {path.name}: {', '.join(supplied)}."
            if supplied
            else "Default standards."
        )
    if not needed & {"stop_amenities", "stop_inventory", "stop_ridership"}:
        return
    explicit = cfg.get("stop_amenities", "")
    in_feed = "stop_amenities.txt" in names(Path(cfg["gtfs"]))
    if explicit and not Path(explicit).is_file():
        inv.block("stop_amenities", f"stop_amenities file not found: {explicit}")
    elif explicit:
        inv.notes["stop_amenities"] = f"Amenities from {Path(explicit).name}."
    elif in_feed:
        inv.notes["stop_amenities"] = "Amenities from stop_amenities.txt in the GTFS feed."
    else:
        inv.notes["stop_amenities"] = "No stop amenity inventory. Route coverage only."
        inv.block(
            "stop_inventory",
            "No stop amenity inventory. Set stop_amenities or add stop_amenities.txt to the feed.",
        )
    if "stop_ridership" not in needed:
        return
    metric, key = values["ridership_metric"], cfg["stop_key"]
    if cfg.get("_ridecheck_stops"):
        if cfg.get("stop_ridership"):
            inv.block("stop_ridership", "Choose stop_ridership or ridecheck_stop_flags, not both.")
        elif (
            not cfg.get("period_start")
            or not cfg.get("period_end")
            or any(
                cfg["ridecheck_" + end + "_date"] != cfg["period_" + end]
                for end in ("start", "end")
            )
        ):
            inv.block(
                "stop_ridership", "Confirm Ridecheck dates matching period_start and period_end."
            )
        elif cfg["ridecheck_units"] != "daily_average" or metric == "average_daily_boardings":
            inv.block(
                "stop_ridership", "Use daily_average and a weekday, Saturday or Sunday metric."
            )
        elif "period" in inv.blocked:
            inv.block("stop_ridership", inv.blocked["period"])
        elif inv.feed.key_error:
            inv.block("stop_ridership", inv.feed.key_error)
        else:
            cfg["_ridecheck_metric"] = metric
            inv.notes["stop_ridership"] = f"{metric} by {key} from this run's Ridecheck reports."
        return
    ridership = Path(cfg.get("stop_ridership", "") or ".")
    try:
        if not cfg.get("stop_ridership"):
            raise ValueError("Set stop_ridership in input_paths.txt to a CSV of boardings by stop.")
        if ridership.suffix.lower() != ".csv":
            raise ValueError(f"stop_ridership must be a CSV file, not {ridership.name}.")
        with table(ridership.parent, ridership.name) as reader:
            missing = [c for c in (key, metric) if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(
                f"stop_ridership lacks column(s) {missing}. It needs {key} and {metric}, the "
                "units of the thresholds. Monthly totals are never compared with them."
            )
    except ERRORS as exc:
        inv.block("stop_ridership", str(exc))
    else:
        inv.notes["stop_ridership"] = f"{metric} by {key} from {ridership.name}."


def schedule_tables(
    path: Path,
    inv: Inventory,
    destination: Path,
    extra_tables: Sequence[str] = (),
    *,
    passenger_calls_only: bool = False,
) -> None:
    """Stage the filtered schedule tables without modifying the feed."""
    files = names(path)
    with zipfile.ZipFile(destination, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in (
            "calendar.txt",
            "calendar_dates.txt",
            "routes.txt",
            "trips.txt",
            "stops.txt",
            "stop_times.txt",
            *extra_tables,
        ):
            if name not in files:
                continue
            with table(path, name) as reader, archive.open(name, "w") as raw:
                with io.TextIOWrapper(raw, encoding="utf-8", newline="") as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(reader.fieldnames or []))
                    writer.writeheader()
                    for row in reader:
                        if (
                            passenger_calls_only
                            and name == "stop_times.txt"
                            and (
                                row.get("pickup_type", "").strip()
                                == row.get("drop_off_type", "").strip()
                                == "1"
                            )
                        ):
                            continue
                        if row.get("route_id") in inv.excluded:
                            continue
                        if row.get("trip_id") in inv.omit_trips:
                            continue
                        writer.writerow(row)


# These scripts have settings without CLI flags. Import only in the child process.
# Settings are JSON data, never Python expressions. No repository file is edited.
ADAPTER = """
import importlib.util, json, logging, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("planning_report", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
options = json.loads(sys.argv[2])
fc = options.get("DEMOGRAPHICS_FC", "")
if fc.lower().endswith(".gpkg"):
    import arcpy
    with arcpy.EnvManager(workspace=fc):
        layers = arcpy.ListFeatureClasses()
    if not layers or len(layers) != 1:
        raise ValueError("Expected one demographics feature class in " + fc)
    options["DEMOGRAPHICS_FC"] = str(Path(fc) / layers[0])
    if not module.detect_demog_schema(options["DEMOGRAPHICS_FC"]).outputs:
        raise ValueError("GeoPackage lacks ArcPy coverage fields such as POP_TOT or MINOR_CNT.")
if Path(sys.argv[1]).stem == "gtfs_calendar_inspector":
    if "output_dir" in options:
        logging.basicConfig(level=logging.INFO)
        module.run(**options)
    else:
        sys.stdout.write(json.dumps(module.planning_snapshots(**options)))
elif Path(sys.argv[1]).stem == "scheduled_service_hours":
    logging.basicConfig(level=logging.INFO)
    for key in ("gtfs_path","tods_path","output_dir"):
        options[key] = Path(options[key]) if options[key] else None
    module.run(module.Config(**options))
else:
    for key, value in options.items():
        if not hasattr(module, key):
            raise ValueError("Script no longer defines " + key)
        setattr(module, key, value)
    if sys.argv[3:] == ["--check-only"]:
        raise SystemExit(module.main(validate_only=True))
    raise SystemExit(module.main())
"""


@lru_cache(maxsize=8)
def packages(python: str) -> set[str]:
    """Probe the actual child interpreter without importing ArcPy or starting tools."""
    code = (
        "import importlib.util as u,sys; print(' '.join(n for n in sys.argv[1:] if u.find_spec(n)))"
    )
    modules = "pandas pyarrow openpyxl matplotlib arcpy geopandas shapely pyproj networkx".split()
    result = subprocess.run(
        [python, "-c", code, *modules], capture_output=True, text=True, timeout=30, check=True
    )
    return set(result.stdout.split())


def excluded_short_names(inv: Inventory) -> list[str]:
    """Return excluded routes' short names for scripts that filter by route_short_name."""
    labels = [inv.feed.routes[r] for r in inv.excluded]
    kept = {s for r, s in inv.feed.routes.items() if r not in inv.excluded}
    if "" in labels or set(labels) & kept:
        raise ValueError("Cannot exclude ambiguous or blank route short names.")
    return labels


def arguments(
    name: str, cfg: dict[str, str], inv: Inventory, folder: Path, dest: Path, gis: str
) -> tuple[list[str], dict[str, Any]]:
    """Translate shared settings to the selected script's interface."""
    gtfs, out = cfg["gtfs"], str(dest)
    output = ["--output-dir", out]
    if inv.excluded and name in SCHEDULE_JOBS:
        separate = name == "hours" and bool(inv.operating_trips)
        gtfs = str(dest.parent / ("hours_tables.zip" if separate else "schedule_tables.zip"))
    eligible = sorted(inv.feed.routes.keys() - set(inv.excluded))
    epsg = int(cfg["projected_epsg"]) if name in ("spacing", "coverage") else 0
    opts: dict[str, Any] = {}
    args: list[str] = []
    if name == "archive":
        if not cfg.get("gtfs_historical"):
            raise ValueError("Set gtfs_historical to the folder containing previous GTFS feeds.")
        args = ["--current", gtfs, "--feeds-dir", cfg["gtfs_historical"], *output]
        args += ["--operating-days", cfg.get("archive_operating_days", "1111111")]
        if cfg.get("gtfs_expected_periods"):
            args += ["--expected-periods", cfg["gtfs_expected_periods"]]
    elif name == "calendar":
        if inv.snapshots and cfg["period_start"]:
            opts = dict(gtfs_path=gtfs, output_dir=out, snapshots=inv.snapshots)
        else:
            args = ["--gtfs", gtfs, *output]
    elif name == "headways":
        args = [
            "--gtfs-path",
            gtfs,
            "--output",
            str(dest / "weekday_headways.csv"),
            "--service-day",
            "weekday",
        ]
        if inv.snapshots and cfg["period_start"]:
            day = next(r for r in inv.snapshots if r["day_type"] == "weekday")
            if not day["representative_date"]:
                raise ValueError(
                    "No eligible weekday in the reporting period. Check run_scope.csv."
                )
            args += ["--service-date", day["representative_date"].replace("-", "")]
        if inv.excluded:
            args += ["--filter-out", *excluded_short_names(inv)]
    elif name == "route_stops":
        # The exporter matches each name against route_short_name and route_id.
        clash = sorted({inv.feed.routes[r] for r in inv.excluded} & set(eligible))
        if clash:
            raise ValueError(
                f"Excluded route short names {clash} equal retained route_ids, "
                "so route_stops would select the excluded routes too."
            )
        args = ["--gtfs-path", gtfs, *output]
        scope = cfg["route_stop_inventory"]
        if scope != "off":
            args += [
                "--stop-inventory",
                "all" if scope == "passenger" else scope,
                "--primary-stop-key",
                cfg["stop_key"],
            ]
            if scope == "passenger" and inv.routes["non_revenue_routes"]:
                args += ["--inventory-non-revenue-ids", *inv.routes["non_revenue_routes"]]
        args += ["--routes", *eligible]
    elif name == "interlining":
        args = ["--gtfs-path", gtfs, *output]
    elif name == "hours":
        opts = dict(
            gtfs_path=gtfs,
            output_dir=out,
            tods_path=cfg["tods"] or None,
            periods=[("Reporting period", *inv.period)],
            period_calendar="gtfs",
            use_federal_holidays=False,
            holiday_dates=[d.replace("-", "") for d in inv.holidays],
            tods_movements_complete=cfg["tods_movements_complete"] == "true",
            layover_in_revenue_hours=cfg["layover_in_revenue_hours"] == "true",
        )
        if inv.operating_trips:
            opts["operating_routes"] = inv.routes[OPERATING]
    elif name == "tides_qaqc":
        if not cfg["trips_performed"]:
            raise ValueError("TIDES diagnostics require trips_performed.")
        routes = tides_routes(cfg, inv)
        if not routes:
            raise ValueError("No routes available for diagnostics.")
        args = [
            "--gtfs",
            gtfs,
            "--trips-performed",
            cfg["trips_performed"],
            "--routes",
            *routes,
            *output,
        ]
        if cfg["stop_visits"]:
            args += ["--stop-visits", cfg["stop_visits"]]
        if cfg["period_start"]:
            args += ["--start-date", cfg["period_start"], "--end-date", cfg["period_end"]]
        if cfg.get("clever_folder"):
            rejected = dest.parent / "clever" / "unmatched_visits.csv"
            if rejected.is_file():
                args += ["--unmatched-visits", str(rejected)]
            if cfg.get("clever_crosswalk"):
                args += ["--crosswalk", cfg["clever_crosswalk"]]
    elif name in {"otp", "ridership"}:
        args = [
            "--gtfs",
            gtfs,
            "--stop-visits",
            cfg["stop_visits"],
            "--trips-performed",
            cfg["trips_performed"],
            *output,
            "--time-periods-file",
            str(folder / "time_periods.txt"),
            "--no-charts",
            "--time-cuts",
            "all_day",
            "time_period",
        ]
        if name == "otp":
            args += ["--monthly-reports", "--include-unobserved-routes"]
        if cfg["period_start"]:
            args += ["--start-date", cfg["period_start"], "--end-date", cfg["period_end"]]
        for d in inv.holidays:
            args += ["--holiday", d]
        if split(cfg.get("tides_routes", "")):
            args += ["--routes-include", *tides_routes(cfg, inv)]
        if inv.excluded:
            args += ["--routes-exclude", *inv.excluded]
    elif name == "ntd":
        source = Path(cfg.get("ntd_workbook", ""))
        if not source.is_file() or source.suffix.lower() not in {".xlsx", ".xlsm"}:
            raise ValueError(
                f"Set ntd_workbook in input_paths.txt to a monthly .xlsx or .xlsm. Got {source}."
            )
        if not cfg["period_start"]:
            raise ValueError("NTD needs period_start and period_end for one full calendar month.")
        first = dt.date.fromisoformat(cfg["period_start"])
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        if first.day != 1 or cfg["period_end"] != last.isoformat():
            raise ValueError("NTD needs one full calendar month in run_settings.txt.")
        opts = dict(
            WORKBOOK=str(source),
            REPORT_MONTH=first.strftime("%Y-%m"),
            OUTPUT_DIR=out,
            ROUTES=inv.feed.routes,
            EXCLUDED=inv.excluded,
        )
    elif name == "max_load":
        source = Path(cfg["max_load_workbook"])
        if not source.is_file() or source.suffix.lower() != ".xlsx":
            raise ValueError(
                "Set max_load_workbook in input_paths.txt to a Statistics by Route and Trip .xlsx."
            )
        express = set(inv.routes["express_routes"]).intersection(eligible)
        labels = {inv.feed.routes[r] for r in express}
        local = {inv.feed.routes[r] for r in eligible if r not in express}
        if "" in labels or labels & local:
            raise ValueError(
                "Check express_routes.txt. Use distinct nonblank short names for express and local."
            )
        workbook = dest / (source.stem + "_processed.xlsx")
        opts = dict(
            INPUT_FILE=str(source),
            OUTPUT_DIR=out,
            OUTPUT_FILE=str(workbook),
            VIOLATION_LOG_FILE=str(dest / "load_flags.txt"),
            WRITE_VIOLATION_LOG=True,
            BUS_CAPACITY=int(cfg["bus_seats"]),
            EXPRESS_ROUTES_FILE="",
            LOWER_LIMIT_ROUTES=sorted(labels),
            LOWER_LOAD_FACTOR_LIMIT=float(cfg["express_load_factor_limit"]),
            HIGHER_LOAD_FACTOR_LIMIT=float(cfg["local_load_factor_limit"]),
            GTFS_SHORT_NAMES=sorted(set(inv.feed.routes.values())),
            FILTER_IN_ROUTES=[],
            FILTER_OUT_ROUTES=excluded_short_names(inv),
        )
    elif name == "stop_survey":
        opts = dict(
            GTFS_PATH=gtfs,
            USE_STOP_CODE=cfg["stop_key"] == "stop_code",
            IMPROVEMENTS_CSV=cfg.get("stop_amenities") or None,
            IMPROVEMENTS_JOIN_FIELD=cfg["stop_key"],
            ROUTE_WHITELIST=[],
            ROUTE_BLACKLIST=excluded_short_names(inv),
            OUTPUT_DIR=out,
        )
    elif name == "stop_flags":
        metric = inv.standards["values"]["ridership_metric"]
        standards = folder / f"{STANDARDS_FILE}.txt"
        opts = dict(
            RIDERSHIP_PATH=cfg.get("_ridecheck_stops") or cfg["stop_ridership"],
            RIDERSHIP_FIELD=metric,
            RIDERSHIP_METRIC=metric,
            STOP_ID_FIELD=cfg["stop_key"],
            AMENITIES_PATH=cfg.get("stop_amenities") or None,
            AMENITY_JOIN_FIELD=cfg["stop_key"],
            GTFS_PATH=gtfs,
            STANDARDS_PATH=str(standards) if standards.is_file() else None,
            OUTPUT_FOLDER=out,
            TXT_LOG_PATH=str(dest / "stops_needing_improvement.txt"),
        )
    elif name in {"stop_diff", "route_diff"}:
        args = ["--before", gtfs, "--after", cfg["proposed_gtfs"], "--out", out]
        if name == "stop_diff":
            args += ["--primary-stop-key", cfg["stop_key"], "--scope", cfg["stop_scope"]]
    elif name == "spacing":
        opts = dict(
            GTFS_PATH=gtfs,
            OUTPUT_FOLDER=out,
            FILTER_OUT_LIST=inv.excluded,
            MIN_SPACING_FT=float(cfg["min_spacing_ft"]),
            LONG_SPACING_FT=float(cfg["long_spacing_ft"]),
        )
        if gis == "arcpy":
            opts["PROJECTED_WKID"] = epsg
        else:
            opts["PROJECTED_CRS"] = f"EPSG:{epsg}"
    elif name == "coverage":
        services = split(cfg["coverage_service_ids"])
        if gis == "arcpy":
            selected = [inv.feed.routes[r] for r in eligible] if inv.excluded else []
            if "" in selected or set(selected) & {inv.feed.routes[r] for r in inv.excluded}:
                raise ValueError("ArcPy coverage needs unambiguous route short names.")
            opts = dict(
                GTFS_PATH=gtfs,
                GTFS_ROUTE_SHORT_NAMES=selected,
                SERVICE_IDS_TO_INCLUDE=services,
                DEMOGRAPHICS_FC=cfg["demographics"],
                FINAL_EXPORT_TARGET=out,
                OUTPUT_MODE="network",
                PROCESS_CRS_WKID=epsg,
                BUFFER_DISTANCE_MILES=float(cfg["coverage_miles"]),
            )
        else:
            args = [
                "--gtfs-path",
                gtfs,
                *output,
                "--demographics-shp",
                cfg["demographics"],
                "--analysis-mode",
                "network",
                "--service-area-method",
                "stop_buffer",
                "--crs-epsg",
                str(epsg),
                "--buffer-distance",
                cfg["coverage_miles"],
                "--express-origin-buffer-distance",
                cfg["coverage_miles"],
                "--service-ids",
                *services,
                "--routes-exclude",
                *excluded_short_names(inv),
                "--express-routes",
                *inv.routes["express_routes"],
            ]
            if raw_census(cfg):
                args.extend(["--fips", *inv.counties])
    else:
        raise ValueError(f"No adapter for {name}")
    return args, opts


def child_python() -> str:
    """Find a Python interpreter when the kernel runs inside a desktop application."""
    exe = sys.executable or ""
    if os.name == "nt" and Path(exe).name.lower() != "python.exe":
        candidate = Path(sys.prefix) / "python.exe"
        if candidate.is_file():
            return str(candidate)
        if not Path(exe).name.lower().startswith("python"):
            raise ValueError("Set python_exe in input_paths.txt to the environment's python.exe.")
    if not exe:
        raise ValueError("Set python_exe in input_paths.txt to a Python interpreter.")
    return exe


def gis_backend(cfg: dict[str, str], available: set[str]) -> str:
    """Resolve the same backend for Census preparation and coverage."""
    if cfg["gis_backend"] == "auto":
        return "arcpy" if "arcpy" in available else "gpd"
    return cfg["gis_backend"]


# Use the same native estimates as the classifier. Keep GIS imports in the
# subprocess so that the planning notebook can use a separate interpreter.
ACS_PREPARE = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from title_vi_minority_classifier_gpd import read_acs_block_groups

source = read_acs_block_groups(Path(sys.argv[2]), int(sys.argv[3]))
print(source.vintage, source.source, source.fingerprint)
layer = source.layer
if sys.argv[4] == "arcpy":
    layer = layer.rename(columns={"total_pop": "POP_TOT", "minority": "MINOR_CNT"})
    layer = layer.astype({"POP_TOT": "float64", "MINOR_CNT": "float64"})
layer.to_file(sys.argv[5], index=False)
print(len(layer), "block groups written")
"""


def acs_command(root: Path, cfg: dict[str, str], python: str, dest: Path) -> list[str]:
    """Prepare a coverage layer with field names appropriate to the selected backend."""
    folder = root / "scripts" / "service_coverage"
    if not (folder / "title_vi_minority_classifier_gpd.py").is_file():
        raise ValueError(f"Missing Title VI ACS reader in {folder}.")
    required = {"geopandas", "pandas", "pyproj", "shapely"}
    available = packages(python)
    gis = gis_backend(cfg, available)
    if not required <= available:
        python = cfg["python_exe"] or child_python()
        if not required <= packages(python):
            raise ValueError("ACS preparation needs GeoPandas in gis_python_exe or python_exe.")
    return [
        python,
        "-c",
        ACS_PREPARE,
        str(folder),
        cfg["demographics"],
        cfg["title_vi_acs_end_year"],
        gis,
        str(dest / "joined.shp"),
    ]


def census_command(
    root: Path, cfg: dict[str, str], python: str, dest: Path, inv: Inventory
) -> list[str]:
    """Run the repository join in the coverage interpreter with an explicit scope."""
    gis = gis_backend(cfg, packages(python))
    script = root / "scripts" / "national_data_tools" / f"uscensus_tiger_join_{gis}.py"
    if not script.is_file():
        raise ValueError(f"Missing {script}")
    output = str(dest / "joined.shp")
    if gis == "gpd":
        return [
            python,
            str(script),
            "--input-csv-dir",
            cfg["census_csv"],
            "--input-shp-dir",
            cfg["census_shp"],
            "--output",
            output,
            "--intermediate-csv",
            "",
            "--intermediate-shp",
            "",
            "--fips-file",
            "",
            "--fips",
            *inv.counties,
        ]
    options = dict(
        INPUT_CSV_DIR=cfg["census_csv"],
        INPUT_SHP_DIR=cfg["census_shp"],
        INTERMEDIATE_OUTPUT_DIR=str(dest),
        FINAL_OUTPUT_DIR=str(dest),
        INTERMEDIATE_MERGED_SHP=str(dest / "blocks.shp"),
        INTERMEDIATE_COMBINED_CSV=str(dest / "attributes.csv"),
        FINAL_JOINED_FEATURES=output,
        FIPS_FILE=None,
        FIPS_TO_FILTER=inv.counties,
    )
    return [python, "-c", ADAPTER, str(script), json.dumps(options)]


def command(
    name: str, cfg: dict[str, str], inv: Inventory, root: Path, folder: Path, dest: Path
) -> list[str]:
    """Check environment and registered script before building an argument vector."""
    job = JOBS[name]
    spatial = "{gis}" in job.script
    python = (cfg["gis_python_exe"] if spatial else "") or cfg["python_exe"] or child_python()
    available = packages(python)
    gis = gis_backend(cfg, available)
    if (
        name == "title_vi"
        and cfg["gis_backend"] == "auto"
        and "geopandas" in available
        and Path(cfg.get("title_vi_census", "")).suffix.lower() not in {".shp", ".gpkg"}
    ):
        # Keep native ACS folders and zipped inputs on their supported reader.
        gis = "gpd"
    required = set(job.modules.split())
    if name in {"otp", "ridership", "tides_qaqc"} and any(
        file.suffix.casefold() == ".parquet"
        for k in ("stop_visits", "trips_performed")
        if cfg.get(k)
        for file in _table_files(Path(cfg[k]), k)
    ):
        required.add("pyarrow")
    if spatial:
        required.update(["arcpy"] if gis == "arcpy" else ["geopandas", "pyproj", "shapely"])
        if name == "coverage" and gis == "gpd":
            required.update(["networkx", "matplotlib", "openpyxl"])
    if required - available:
        raise ValueError(f"{python} lacks {sorted(required - available)}")
    script = root / "scripts" / (job.script.format(gis=gis) + ".py")
    if not script.is_file():
        raise ValueError(f"Missing {script}")
    if name == "ridecheck":
        adapter = root / "planning_ridecheck.py"
        if not adapter.is_file():
            raise ValueError(f"Missing {adapter}")
        source = cfg.get("ridecheck_folder", "")
        if not source or not Path(source).is_dir():
            raise ValueError(
                f"Set ridecheck_folder to one signup or month directory. Got {source!r}."
            )
        if cfg["ridecheck_stop_flags"] not in {"true", "false"}:
            raise ValueError("Set ridecheck_stop_flags to true or false.")
        flags = ["--input-folder", source]
        for item in (
            "period_type",
            "start_date",
            "end_date",
            "units",
            "stop_source",
            "route_field",
            "stop_field",
        ):
            flags.extend(["--" + item.replace("_", "-"), cfg["ridecheck_" + item]])
        options = dict(
            options=flags,
            gtfs=cfg["gtfs"],
            route_key=cfg["route_key"],
            stop_key=cfg["stop_key"],
            excluded=inv.excluded,
            express=inv.routes.get("express_routes", []),
            load_issue=inv.blocked.get("max_load") or inv.blocked.get("express"),
            metric=cfg.get("_ridecheck_metric", ""),
            bus_seats=cfg["bus_seats"],
            express_load_factor_limit=cfg["express_load_factor_limit"],
            local_load_factor_limit=cfg["local_load_factor_limit"],
        )
        return [python, str(adapter), json.dumps(options)]
    if name == "route_profile":
        options = dict(
            gtfs=cfg["gtfs"],
            span=inv.feed.span,
            period=inv.period,
            excluded=inv.excluded,
            internal=inv.routes["non_revenue_routes"],
            operating=inv.routes[OPERATING],
            holidays=inv.holidays,
            snapshots=inv.snapshots if cfg["period_start"] else [],
            fiscal_month=int(cfg.get("fiscal_year_start_month") or 1),
            layover=cfg["layover_in_revenue_hours"] == "true",
            output=str(dest),
            agency=cfg["agency"],
            summary=SUMMARY_FILENAME,
            planning_source=Path(cfg["demographics"]).name or "Census join",
            reference=Path(cfg.get("title_vi_service_area", "")).name,
            radius=cfg["coverage_miles"],
            services=cfg["coverage_service_ids"],
            tods=cfg.get("tods", ""),
            confirmed=cfg["tods_movements_complete"] == "true",
        )
        return [python, str(script), json.dumps(options)]
    if name in {"coverage", "title_vi"}:
        worker = root / "planning_coverage.py"
        for module in (worker, root / "planning_access.py", root / "planning_area.py"):
            if not module.is_file():
                raise ValueError(f"Missing {module}")
        settings: dict[str, Any] = dict(
            job=name, gtfs=cfg["gtfs"], period=inv.period, excluded=inv.excluded, output=str(dest)
        )
        if name == "title_vi":
            census = cfg.get("title_vi_census", "")
            area = cfg.get("title_vi_service_area", "")
            year = cfg.get("title_vi_acs_end_year", "")
            if not census or not Path(census).exists():
                raise ValueError("Set title_vi_census in input_paths.txt for the monitoring job.")
            if not area or not (folder / area).is_file():
                raise ValueError("Set title_vi_service_area to an adopted polygon layer.")
            if not year.isdecimal() or len(year) != 4:
                raise ValueError("title_vi_acs_end_year must be a four-digit year.")
            if not cfg["projected_epsg"].isdecimal() or int(cfg["projected_epsg"]) <= 0:
                raise ValueError("Check projected_epsg for monitoring.")
            if cfg["title_vi_geography"] not in {"block", "block_group", "tract"}:
                raise ValueError("Check title_vi_geography.")
            if gis == "arcpy":
                for key, path in (
                    ("title_vi_census", Path(census)),
                    ("title_vi_service_area", folder / area),
                ):
                    if not path.is_file() or path.suffix.lower() not in {".shp", ".gpkg"}:
                        raise ValueError(
                            f"ArcPy needs a prepared polygon .shp or .gpkg for {key}: {path}"
                        )
            pct = cfg.get("title_vi_area_minority_pct", "")
            try:
                threshold = float(pct) / 100 if pct else None
            except ValueError as exc:
                raise ValueError("Set title_vi_area_minority_pct to a number or blank.") from exc
            if threshold is not None and not 0 < threshold <= 1:
                raise ValueError("title_vi_area_minority_pct must be in (0, 100] or blank.")
            vote = cfg.get("title_vi_express_by_stops", "false").lower()
            if vote not in {"true", "false"}:
                raise ValueError("Set title_vi_express_by_stops to true or false.")
            if vote == "true" and "express" in inv.blocked:
                raise ValueError(inv.blocked["express"])
            settings.update(
                backend=gis,
                area_threshold=threshold,
                stop_routes=inv.routes["express_routes"] if vote == "true" else [],
                vintage=cfg.get("title_vi_census_vintage", ""),
                census=census,
                area=str((folder / area).resolve()),
                year=int(year),
                geography=cfg["title_vi_geography"],
                crs="EPSG:" + cfg["projected_epsg"],
            )
            return [python, str(worker), json.dumps(settings)]
        settings.update(
            backend=gis,
            by_route=cfg.get("_route_profile") == "true",
            employment_csv=cfg.get("employment_csv", ""),
            services=split(cfg["coverage_service_ids"]),
            radius=float(cfg["coverage_miles"]),
            cutoff=int(cfg.get("low_income_cutoff") or 0),
            income="source cutoff unknown",
        )
        args, opts = arguments(name, cfg, inv, folder, dest, gis)
        return [python, str(worker), json.dumps(settings), *([json.dumps(opts)] if opts else args)]
    args, opts = arguments(name, cfg, inv, folder, dest, gis)
    if opts:
        return [python, "-c", ADAPTER, str(script), json.dumps(opts)]
    return [python, str(script), *args]


def otp_evidence(dest: Path) -> tuple[dict, dict, dict, dict]:
    """Use OTP's classified dates and trip scope. Only trust QA from this successful run."""
    dates: dict[str, list[str]] = {}
    schedule: dict[tuple[str, str], Counter] = {}
    qa: dict[str, dict[str, str]] = {}
    calls: dict[tuple[str, str], Counter] = {}
    if not (dest / "trip_coverage.csv").exists():
        return dates, schedule, qa, calls
    for row in rows(dest, "date_classification.csv", "service_date day_type excluded"):
        if row["excluded"].lower() == "false":
            dates[row["service_date"]] = row["day_type"].split(" / ")
    fields = "route_id day_type days_scheduled days_recorded days_canceled"
    with table(dest, "trip_coverage.csv", fields) as trips:
        for trip in trips:
            counts = schedule.setdefault((trip["day_type"], trip["route_id"]), Counter())
            for name in ("scheduled", "recorded", "canceled"):
                counts[name] += int(trip["days_" + name])

    folder = dest.parent / "tides_qaqc"
    if not (dest.parent / SUMMARY_FILENAME).is_file() or not any(
        row["job"] == "tides_qaqc" and row["status"] == "SUCCESS"
        for row in rows(dest.parent, SUMMARY_FILENAME, "job status")
    ):
        return dates, schedule, qa, calls
    try:
        for row in rows(folder, "analysis_readiness.csv", "route_id otp scheduled recorded"):
            qa[row["route_id"]] = row
        daily = {}
        for row in rows(
            folder, "route_date.csv", "route_id service_date scheduled explicit_points"
        ):
            daily[row["service_date"], row["route_id"]] = int(row["explicit_points"] or 0)
            for day in dates.get(row["service_date"], []):
                counts = calls.setdefault((day, row["route_id"]), Counter())
                counts["trips"] += int(row["scheduled"])
                counts["points"] += int(row["explicit_points"] or 0)
        fields = "level service_date route_id expected observed avl_flag"
        with table(folder, "avl_coverage.csv", fields) as coverage:
            for item in coverage:
                if item["level"] != "route":
                    continue
                for day in dates.get(item["service_date"], []):
                    counts = calls.setdefault((day, item["route_id"]), Counter())
                    counts["expected"] += int(item["expected"])
                    counts["linked"] += int(item["observed"])
                    if daily.pop((item["service_date"], item["route_id"]), None) != int(
                        item["expected"]
                    ):
                        counts["mismatch"] += 1
                    counts["flags"] += item["avl_flag"] not in {"OK", "NO_EXPECTED"}
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        LOG.warning("Incomplete OTP evidence in %s. %s", folder, exc)
        return dates, schedule, {}, {}
    return dates, schedule, qa, calls


def scorecard(dest: Path, target: float) -> None:
    """Keep raw OTP comparisons separate from the evidence for a target assessment."""
    dates, schedule, qa, calls = otp_evidence(dest)
    observed: dict[tuple[str, str, str], dict[str, str]] = {}
    for level in ("system", "route"):
        path = dest / "otp" / f"otp_by_{level}.csv"
        for row in rows(path.parent, path.name, "day_type on_time evaluated"):
            observed[level, row["day_type"], row.get("route_id", "")] = row
    if not any(int(row["evaluated"]) for row in observed.values()):
        raise ValueError("No evaluated visits in OTP results.")
    for day, route in schedule:
        observed.setdefault(("route", day, route), {})
        observed.setdefault(("system", day, ""), {})

    groups: dict[str, list[str]] = {}
    for level, day, route in observed:
        if level == "route":
            groups.setdefault(day, []).append(route)

    scores = []
    for (level, day, route), row in observed.items():
        total, on = int(row.get("evaluated", 0)), int(row.get("on_time", 0))
        pct = 100 * on / total if total else None
        result = "NO DATA" if pct is None else ("MET" if pct >= target else "BELOW")
        routes = [route] if level == "route" else groups.get(day, [])
        keys = [(day, rid) for rid in routes]
        scheduled = sum(schedule[k]["scheduled"] for k in keys if k in schedule)
        recorded = sum(schedule[k]["recorded"] for k in keys if k in schedule)
        canceled = sum(schedule[k]["canceled"] for k in keys if k in schedule)
        matched = bool(scheduled) and all(
            k in calls
            and k in schedule
            and calls[k]["trips"] == schedule[k]["scheduled"]
            and not calls[k]["mismatch"]
            and calls[k]["points"] == calls[k]["expected"]
            for k in keys
        )
        expected = sum(calls[k]["expected"] for k in keys) if matched else None
        linked = sum(calls[k]["linked"] for k in keys) if matched else None
        missing = [
            rid for rid in routes if not int(observed["route", day, rid].get("evaluated", 0))
        ]
        states = {qa.get(rid, {}).get("otp", "UNCHECKED") for rid in routes}
        window = ", ".join(sorted(states))
        if not total:
            state, reason = (
                "UNAVAILABLE",
                "No scored calls. Missing records do not prove cancellation.",
            )
        elif missing:
            state, reason = "REVIEW", f"Scheduled routes without scored calls ({len(missing)})."

        elif "UNCHECKED" in states or not states:
            state, reason = "UNCHECKED", "No successful same-run route QA. Run tides_qaqc with otp."
        elif states != {"PASS"}:
            state, reason = "REVIEW", "Check all-day route QA in tides_qaqc/analysis_readiness.csv."
        elif not matched or not expected:
            state, reason = (
                "UNCHECKED",
                "No matching GTFS timepoint evidence. Check tides_qaqc/route_date.csv.",
            )
        elif any(calls[k]["flags"] for k in keys) or any(
            calls[k]["linked"] != int(observed["route", day, k[1]]["evaluated"]) for k in keys
        ):
            state, reason = (
                "REVIEW",
                "Check linked calls and flags in tides_qaqc/avl_coverage.csv.",
            )
        else:
            state, reason = "PASS", "Route QA and matched timepoint coverage passed."
        route_qa = qa.get(route, {}) if level == "route" else {}
        scores.append(
            {
                "level": level,
                "day_type": day,
                "route_id": route,
                "on_time": on,
                "evaluated": total,
                "otp_pct": round(pct, 4) if pct is not None else "",
                "target_pct": target,
                "result": result,
                "readiness": state,
                "assessment": result if state == "PASS" else "WITHHELD",
                "reason": reason,
                "window_start": min(dates, default=""),
                "window_end": max(dates, default=""),
                "scheduled_trips": scheduled or None,
                "recorded_trips": recorded if scheduled else None,
                "recorded_pct": round(100 * recorded / scheduled, 4) if scheduled else None,
                "canceled_trips": canceled if scheduled else None,
                "trips_with_scores": row.get("trips_observed", 0 if not total else ""),
                "expected_timepoints": expected,
                "linked_timepoints": linked,
                "qa_all_days_otp": window,
                "qa_all_days_scheduled": route_qa.get("scheduled"),
                "qa_all_days_recorded": route_qa.get("recorded"),
            }
        )
    with (dest / "otp_target.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(scores[0]))
        writer.writeheader()
        writer.writerows(scores)


@dataclass
class Report:
    """A row in the run summary."""

    job: str
    status: str
    detail: str
    seconds: float = 0.0
    exit_code: str = ""
    warnings: int = 0
    folder: str = ""
    scope_file: str = ""


def gis_message(log: Path) -> str:
    """Read the latest complete worker message without loading a long console log."""
    try:
        with log.open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - 8192))
            lines = handle.read().decode("utf-8", errors="replace").split("\n")
    except OSError:
        return ""
    for line in reversed(lines[:-1]):
        if line.startswith(("INFO | ", "WARNING | ", "ERROR | ")):
            return line.partition(" | ")[2].strip()[:240]
    return ""


@contextmanager
def gis_progress(job: str, log: Path) -> Generator[None, None, None]:
    """Surface the last GIS log message every minute with job-specific elapsed time."""
    if job not in {"coverage", "title_vi"}:
        yield
        return
    started = time.monotonic()
    done = threading.Event()

    def heartbeat() -> None:
        while not done.wait(60):
            message = gis_message(log) or f"See {job}/console.log"
            logging.info(
                "%s | %.0fs elapsed | Last log entry: %s", job, time.monotonic() - started, message
            )

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(timeout=1)


def execute(report: Report, cmd: list[str], dest: Path, cfg: dict[str, str]) -> None:
    """Run with closed stdin, capture diagnostics and verify a fresh output exists."""
    start = time.monotonic()
    report.status = "FAILED"
    report.folder = dest.name
    try:
        dest.mkdir()
        log = dest / "console.log"
        with log.open("wb") as handle, gis_progress(report.job, log):
            result = subprocess.run(
                cmd,
                cwd=dest,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                check=False,
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "MPLBACKEND": "Agg"},
            )
        report.exit_code = str(result.returncode)
        with log.open(encoding="utf-8", errors="replace") as handle:
            report.warnings = sum("warning" in line.lower() for line in handle)
        if (
            report.job == "archive"
            and result.returncode == 2
            and (dest / "archive_issues.csv").exists()
        ):
            report.status = "BLOCKED"
            report.detail = (
                "Review archive/archive_issues.csv and archive/console.log. "
                "Correct copies, then rerun scripts/field_tools/gtfs_service_change_dates.py "
                "with --current, --feeds-dir and --output-dir or repeat --validate-only."
            )
            return
        if report.job == "ridecheck" and result.returncode in {0, 2, 3}:
            detail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            report.detail = (
                detail[-1].split(" | ", 1)[-1] if detail else "Check ridecheck/console.log."
            )
            if result.returncode == 2:
                report.status = "BLOCKED"
                return
            if not all((dest / f).is_file() for f in ("inventory.csv", "route_matches.csv")):
                raise RuntimeError("Missing Ridecheck results. Check ridecheck/console.log.")
            if result.returncode == 3:
                report.status = "PARTIAL"
                return
        if report.job == "ntd" and result.returncode in {0, 2}:
            detail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            report.detail = detail[-1].split(" | ", 1)[-1] if detail else "See ntd/console.log."
            for filename in ("ntd_flags.csv", "ntd_by_day.csv", "ntd_totals.csv"):
                report.detail = report.detail.replace(filename, f"ntd/{filename}")
            if result.returncode == 2:
                report.status = "BLOCKED"
                return
            required = ["ntd_flags.csv"]
            if cmd[-1] != "--check-only":
                required.extend(["ntd_by_day.csv", "ntd_detail.csv", "ntd_totals.csv"])
            for filename in required:
                if not (dest / filename).is_file():
                    raise RuntimeError(f"Missing ntd/{filename}. See ntd/console.log.")
        if report.job == "max_load" and result.returncode == 2:
            report.status = "BLOCKED"
            report.detail = (
                log.read_text(encoding="utf-8", errors="replace").strip().rpartition("\n")[2]
                or "Check max_load/console.log."
            )
            return
        if result.returncode:
            raise RuntimeError(f"Child exit {result.returncode}. See {report.job}/console.log")
        if report.job == "max_load":
            if cmd[-1] == "--check-only":
                report.status = "READY"
                return
            with (dest / "load_flags.txt").open(encoding="utf-8") as flags:
                report.detail = flags.readline().strip() + " See max_load/load_flags.txt."
        if report.job == "census" and not complete_shapefile(dest / "joined.shp"):
            raise RuntimeError("Missing joined.shp or its sidecars. Check census/console.log.")
        if not any(
            p.is_file()
            and p.suffix.lower() in (".csv", ".xlsx", ".shp", ".gpkg", ".geojson")
            and p.stat().st_size
            for p in dest.rglob("*")
        ):
            raise RuntimeError("No data output found. Check console.log.")
        if report.job == "archive":
            with (dest / "archive_issues.csv").open(encoding="utf-8-sig", newline="") as findings:
                for issue in csv.DictReader(findings):
                    if issue["severity"] == "REVIEW":
                        report.detail += f" Review {issue['start_date']}. {issue['action']}"
        if report.job == "route_profile":
            report.detail += " See route_profile/route_profile.xlsx and Sources for availability."
        if report.job == "coverage":
            (result,) = rows(dest, "coverage_summary.csv", "status layer_coverage_pct")
            if result["status"] != "covered":
                report.detail += (
                    f" {result['status']} ({result['layer_coverage_pct']}% of buffer mapped)."
                )
            if result["unavailable"]:
                report.detail += f" Unavailable: {result['unavailable']}."
            report.detail += " See coverage/coverage_summary.csv."
            if result.get("jobs_geography"):
                year = result.get("jobs_year") or "unspecified"
                report.detail += f" Jobs geography {result['jobs_geography']}, vintage {year}."
            if (dest / "route_coverage.csv").is_file():
                report.detail += " See coverage/route_coverage.csv for route estimates and gaps."
            audit = dest / "route_area_audit.csv"
            if audit.exists():
                with audit.open(encoding="utf-8-sig", newline="") as f:
                    review = [r["route_id"] for r in csv.DictReader(f) if r["issue"]]
                if review:
                    report.detail += (
                        f" REVIEW | {len(review)} routes withheld. "
                        "See coverage/route_area_audit.csv."
                    )
        if report.job == "otp":
            scorecard(dest, float(cfg["otp_target_pct"]))
            report.detail += " See otp/otp_target.csv for observation coverage and readiness."
        extra = {
            "otp": "otp_target",
            "headways": "weekday_headways",
            "coverage": "coverage_summary",
        }
        if report.job in extra:
            source = dest.parent / (Path(SUMMARY_FILENAME).stem + "_runlog.txt")
            if source.exists() or REQUIRE_RUN_LOG:
                stems = [extra[report.job]]
                if report.job == "coverage":
                    stems.extend(
                        key
                        for key in (
                            "route_residents",
                            "route_coverage",
                            "coverage_stops",
                            "network_area_audit",
                            "route_area_audit",
                        )
                        if (dest / (key + ".csv")).is_file()
                    )
                for stem in stems:
                    (dest / (stem + "_runlog.txt")).write_bytes(source.read_bytes())
        report.status = "SUCCESS"
    except ERRORS as exc:
        report.detail = f"{exc} | {report.detail}".rstrip(" |")
    finally:
        report.seconds = round(time.monotonic() - start, 2)


def save_summary(path: Path, reports: list[Report]) -> None:
    """Update the batch results after preflight and after each completed job."""
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(Report.__annotations__))
        writer.writeheader()
        writer.writerows(vars(r) for r in reports)
    temp.replace(path)


def clever_exclusions(cfg: dict[str, str], folder: Path) -> list[str]:
    """Resolve short names before conversion, retaining CLEVER-only route IDs."""
    path = folder / "non_revenue_routes.txt"
    entries = route_entries(path) if path.exists() else []
    key = cfg["route_key"]
    if not entries or key == "route_id":
        return entries
    routes = feed_routes(Path(cfg["gtfs"]))
    rules = set(entries) if key == "auto" else set()
    for entry in entries:
        prefix = entry.endswith("*")
        matches = route_matches(entry, routes, key, prefix=prefix)
        if key == "auto" and len(matches) > 1 and not prefix:
            raise ValueError(f"{entry!r} matches routes {sorted(matches)}. Set route_key.")
        rules.update(matches)
    return sorted(rules)


def prepare_clever(
    root: Path,
    source: Path,
    run: Path,
    cfg: dict[str, str],
    selected: list[str],
    validate: bool,
    commands: dict[str, list[str]],
) -> Report:
    """Convert to a new run folder and enable only supported downstream reports."""
    destination = run / "clever"
    python = cfg["python_exe"] or child_python()
    cmd = [
        python,
        str(root / "scripts" / "conversion_tools" / "clever_to_tides.py"),
        "--folder",
        str(source),
        "--output",
        str(destination),
        "--gtfs",
        cfg["gtfs"],
        "--start",
        cfg["period_start"],
        "--end",
        cfg["period_end"],
        "--no-by-month",
        "--csv",
        "--no-parquet",
    ]
    if cfg["clever_routes"]:
        cmd.extend(["--routes", *split(cfg["clever_routes"])])
    if cfg["clever_crosswalk"]:
        cmd.extend(["--crosswalk", cfg["clever_crosswalk"]])
    commands["clever"] = cmd
    report = Report("clever", "READY", str(source))
    LOG.info("Reading CLEVER exports in %s", source)
    if cfg["trips_performed"] or cfg["stop_visits"]:
        report.status = "BLOCKED"
        report.detail = "Choose CLEVER or existing TIDES inputs. Clear the unused paths."
        cfg["trips_performed"] = cfg["stop_visits"] = ""
    elif "period" in setting_problems(cfg):
        report.status = "BLOCKED"
        report.detail = setting_problems(cfg)["period"]
    else:
        try:
            rules = clever_exclusions(cfg, run / "settings")
        except ERRORS as exc:
            report.status = "BLOCKED"
            report.detail = f"non_revenue_routes.txt: {exc}"
        else:
            if rules:
                cmd.extend(["--non-revenue-routes", *rules])
            execute(report, cmd, destination, cfg)
        receipt = destination / "conversion.json"
        if receipt.is_file():
            try:
                report.detail = json.loads(receipt.read_text(encoding="utf-8"))["detail"]
            except (OSError, ValueError, KeyError) as exc:
                report.status = "FAILED"
                report.detail = f"Cannot read conversion.json: {exc}"
    if report.status == "SUCCESS":
        cfg["trips_performed"] = str(destination / "trips_performed.csv")
        if (destination / "stop_visits.csv").is_file():
            cfg["stop_visits"] = str(destination / "stop_visits.csv")
        elif (
            "auto" in split(cfg["profiles"])
            and "otp" not in split(cfg["include"])
            and "otp" in selected
            and not cfg.get("explicit_otp")
        ):
            selected.remove("otp")
        if validate:
            report.status = "READY"
    LOG.info("clever | %s | %s", report.status, report.detail)
    LOG.info("CLEVER timepoints lack APC. NTD and Ridecheck reports run independently.")
    return report


def save_scope(run: Path, reports: list[Report], cfg: dict[str, str], inv: Inventory) -> None:
    """Link every job to its scope, keeping requested dates separate from actual evidence."""
    data: list[dict[str, Any]] = []
    requested = (cfg["period_start"], cfg["period_end"])
    feed = tuple(
        dt.datetime.strptime(d, "%Y%m%d").date().isoformat() if d else "" for d in inv.feed.span
    )
    period = requested if any(requested) else feed
    for report in reports:
        job = report.job
        dest = run / job
        bounds = feed
        scope = "full feed"
        detail = ""
        days = ""
        services = ""
        source = Path(cfg["gtfs"]).name
        if job in {"calendar", "headways"}:
            for item in inv.snapshots:
                if job == "headways" and item["day_type"] != "weekday":
                    continue
                note = "Listed holidays excluded" if requested[0] else "Federal holidays excluded"
                if not item["representative_date"]:
                    note = "No eligible date"
                elif item["service_patterns"] > 1:
                    note += ". Multiple service patterns. One representative date only."
                data.append(
                    dict(
                        job=job,
                        scope="snapshot",
                        start=period[0],
                        end=period[1],
                        source=source,
                        detail=note,
                        **item,
                    )
                )
            if job == "headways" and inv.snapshots:
                continue
            if job == "calendar":
                detail = "Service summary spans the feed."
            else:
                scope, bounds, detail = "snapshot", ("", ""), "Date unavailable. Check console.log."
        elif job == "ridecheck" or (job == "stop_flags" and cfg.get("_ridecheck_metric")):
            # Aggregate reports can cover an undated signup spanning several months.
            scope = cfg.get("ridecheck_period_type", "signup")
            source = Path(cfg.get("ridecheck_folder", "")).name
            bounds = ("", "")
            start = cfg.get("ridecheck_start_date", "")
            end = cfg.get("ridecheck_end_date", "")
            if start and end and report.status in {"SUCCESS", "PARTIAL", "READY"}:
                bounds = (start, end)
            days = cfg.get("_ridecheck_metric", "") if job == "stop_flags" else "Reported day types"
            detail = "See ridecheck/inventory.csv for available reports and units."
            if not bounds[0]:
                detail = "Dates unconfirmed. " + detail
        elif job == "max_load":
            scope, bounds = "external workbook", ("", "")
            source = Path(cfg["max_load_workbook"]).name
            detail = "Verify workbook dates independently before combining."
        elif job == "ntd":
            scope, bounds = "monthly workbook", requested
            days = "Reported service periods"
            source = Path(cfg["ntd_workbook"]).name
        elif job in {"coverage", "title_vi", "hours", "route_profile"}:
            scope, bounds = "period", period
            days = "All active dates"
            if job == "hours":
                detail = "Period totals in service_hours_by_period.csv."
                if report.status == "SUCCESS" and (dest / "service_hours_by_period.csv").exists():
                    totals = next(rows(dest, "service_hours_by_period.csv", "service_sets"))
                    detail += " Service sets " + totals["service_sets"]
                    with table(
                        dest, "service_hours_by_day_type.csv", "day_type service_ids"
                    ) as typical:
                        for row in typical:
                            data.append(
                                dict(
                                    job=job,
                                    scope="full feed",
                                    source=source,
                                    start=feed[0],
                                    end=feed[1],
                                    day_type=row["day_type"],
                                    service_ids=row["service_ids"],
                                    detail="Typical service set in service_hours_by_day_type.csv.",
                                )
                            )
            if job == "coverage":
                services = cfg["coverage_service_ids"]
                if services:
                    detail = "Selected service IDs only. Check before comparing with all service."
                if report.status == "SUCCESS" and (dest / "coverage_summary.csv").exists():
                    row = next(rows(dest, "coverage_summary.csv", "service_ids"))
                    services = row["service_ids"]
            if job == "route_profile":
                detail = "See Sources for the independent fiscal year and observational inputs."
                if (
                    period[0]
                    and "period" not in inv.blocked
                    and "profile_settings" not in inv.blocked
                ):
                    start = dt.date.fromisoformat(period[0])
                    month = int(cfg.get("fiscal_year_start_month") or 1)
                    first = dt.date(start.year - int(start.month < month), month, 1)
                    last = first.replace(year=first.year + 1) - dt.timedelta(days=1)
                    data.append(
                        dict(
                            job=job,
                            scope="fiscal year",
                            start=first,
                            end=last,
                            source=source,
                            detail="Check Annual hours availability in Sources.",
                        )
                    )
                path = dest / "typical_service.csv"
                if report.status == "SUCCESS" and path.exists():
                    seen = set()
                    with table(dest, path.name) as typical:
                        for row in typical:
                            if row["Day type"] not in seen:
                                day = row["Day type"].lower()
                                planned = next(
                                    (
                                        item["representative_date"]
                                        for item in inv.snapshots
                                        if item["day_type"] == day
                                    ),
                                    "",
                                )
                                mismatch = planned and planned != row["Representative date"]
                                data.append(
                                    dict(
                                        job=job,
                                        scope="snapshot",
                                        detail="Different representative date. Check holiday rules."
                                        if mismatch
                                        else "",
                                        start=bounds[0],
                                        end=bounds[1],
                                        source=source,
                                        day_type=row["Day type"].lower(),
                                        representative_date=row["Representative date"],
                                        service_ids=row["Service IDs"],
                                    )
                                )
                                seen.add(row["Day type"])
        elif job in {"tides_qaqc", "otp", "ridership", "clever"}:
            scope, bounds = "observations", requested
            dates = set()
            if report.status == "SUCCESS" and job in {"otp", "ridership"}:
                groups = set()
                ids = set()
                for row in rows(dest, "date_classification.csv", "service_date day_type excluded"):
                    if row["excluded"].lower() == "false":
                        dates.add(row["service_date"])
                        groups.add(row["day_type"])
                        ids.update(filter(None, row.get("gtfs_services", "").split(";")))
                days, services = ", ".join(sorted(groups)), "; ".join(sorted(ids))
                bounds = (min(dates), max(dates)) if dates else ("", "")
                detail = f"{len(dates)} included dates. See {job}/date_classification.csv."
            if job == "tides_qaqc" and report.status == "SUCCESS" and not requested[0]:
                log = dest / "analysis_readiness_runlog.txt"
                if log.is_file():
                    settings = log.read_text(encoding="utf-8").partition("Effective settings")[2]
                    limits = dict(
                        re.findall(r"(?m)^(start_date|end_date) = '(\d{4}-\d{2}-\d{2})'$", settings)
                    )
                    bounds = (limits.get("start_date", ""), limits.get("end_date", ""))
            if bounds != period:
                detail += (
                    " Observation window differs from schedule period. Check before comparing."
                )
            if cfg.get("tides_routes") and job != "clever":
                detail += " Selected routes only. Check tides_routes in run_settings.txt."
        elif job in {"census", "stop_survey", "stop_flags", "archive", "route_diff", "stop_diff"}:
            scope, bounds = "independent inputs", ("", "")
            detail = "See job inputs in the run log."
        data.append(
            dict(
                job=job,
                scope=scope,
                start=bounds[0],
                end=bounds[1],
                source=source,
                day_type=days,
                service_ids=services,
                detail=detail.strip(),
            )
        )
    path = run / "run_scope.csv"
    fields: str = (
        "job status scope start end day_type representative_date service_ids candidate_dates "
        "service_patterns trip_count source gtfs gtfs_start gtfs_end "
        "requested_start requested_end detail"
    )
    statuses = {report.job: report.status for report in reports}
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer: csv.DictWriter[str] = csv.DictWriter(f, fieldnames=fields.split())
        writer.writeheader()
        for record in data:
            writer.writerow(
                dict(
                    record,
                    status=statuses[record["job"]],
                    gtfs=Path(cfg["gtfs"]).name,
                    gtfs_start=feed[0],
                    gtfs_end=feed[1],
                    requested_start=requested[0],
                    requested_end=requested[1],
                )
            )
    log = run / (Path(SUMMARY_FILENAME).stem + "_runlog.txt")
    if log.exists() or REQUIRE_RUN_LOG:
        path.with_name("run_scope_runlog.txt").write_bytes(log.read_bytes())
    for report in reports:
        report.scope_file = path.name


def plan_snapshots(root: Path, cfg: dict[str, str], inv: Inventory) -> None:
    """Resolve dates in the configured Python, including for headways alone."""
    script = root / "scripts" / (JOBS["calendar"].script + ".py")
    options = dict(
        gtfs_path=cfg["gtfs"],
        start=cfg["period_start"],
        end=cfg["period_end"],
        holidays=inv.holidays,
        excluded=inv.excluded,
    )
    result = subprocess.run(
        [cfg["python_exe"] or child_python(), "-c", ADAPTER, str(script), json.dumps(options)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        why = result.stderr.strip().splitlines()
        raise ValueError(why[-1] if why else "Calendar inspection failed.")
    snapshots = json.loads(result.stdout)
    if {r["day_type"] for r in snapshots} != {"weekday", "saturday", "sunday"}:
        raise ValueError("Incomplete calendar snapshot selection.")
    inv.snapshots = snapshots


def run_batch(
    root: Path,
    folder: Path,
    cfg: dict[str, str],
    selected: list[str],
    output: Path,
    validate: bool,
    source: Optional[Path] = None,
) -> int:
    """Plan first, then run only eligible tools. Preserve all independent successes."""
    global run_folder
    if "route_profile" in selected:
        cfg = dict(cfg, _route_profile="true")
    now = dt.datetime.now().astimezone()
    run = output / now.strftime("run_%Y%m%d_%H%M%S_%f")
    run.mkdir(parents=True)
    run_folder = run
    LOG.info("Run folder: %s", run)
    if {"ridecheck", "stop_flags"} <= set(selected) and cfg.get("ridecheck_stop_flags") == "true":
        cfg = dict(cfg, _ridecheck_stops=str(run / "ridecheck" / "stop_ridership.csv"))
    summary = run / SUMMARY_FILENAME
    sidecar = summary.with_name(summary.stem + "_runlog.txt")
    snapshot = run / "settings"
    snapshot.mkdir()
    for item in (*DEFAULTS, *LISTS, "time_periods", STANDARDS_FILE):
        src = folder / (item + ".txt")
        if src.is_file():
            (snapshot / src.name).write_bytes(src.read_bytes())
    # Make runner paths reusable even if the original settings used relative paths.
    (snapshot / "input_paths.txt").write_text(
        "".join(f"{k} = {cfg[k]}\n" for k in DEFAULTS["input_paths"]), encoding="utf-8"
    )
    census = None
    if "coverage" in selected and (raw_census(cfg) or cfg.get("resume_coverage")):
        try:
            data = (folder / "county_fips.txt").read_bytes()
        except FileNotFoundError:
            pass
        except OSError as exc:
            # Fail closed even when all counties were explicitly allowed.
            cfg = dict(cfg, census_error=f"Cannot read county_fips.txt: {exc}")
        else:
            (snapshot / "county_fips.txt").write_bytes(data)
    reports: list[Report] = []
    commands: dict[str, list[str]] = {}
    conversion = None
    if source is not None:
        cfg = cfg.copy()
        selected = selected.copy()
        conversion = prepare_clever(root, source, run, cfg, selected, validate, commands)
    audit: dict[str, Any] = dict(
        timestamp=now.isoformat(),
        repo=str(root),
        settings=cfg,
        source="pasted notebook cell" if _PASTED else str(_SCRIPT),
        jobs=selected,
        clever_folder=str(source) if source else None,
        validate_only=validate,
        commands=commands,
    )
    inv = Inventory(Feed())
    try:
        inv = inventory(cfg, snapshot, selected)
    except ERRORS as exc:
        reports = [Report(name, "BLOCKED", str(exc)) for name in selected]
        audit["error"] = str(exc)
    else:
        feed = inv.feed
        if {"calendar", "headways"} & set(selected) or (
            "route_profile" in selected and cfg["period_start"]
        ):
            try:
                if "period" not in inv.blocked and "exclusions" not in inv.blocked:
                    plan_snapshots(root, cfg, inv)
            except (*ERRORS, subprocess.SubprocessError) as exc:
                if cfg["period_start"]:
                    inv.blocked["snapshots"] = f"Calendar snapshot selection failed. {exc}"
                else:
                    LOG.warning("Could not preview feed-wide representative dates. %s", exc)
        audit.update(
            representative_dates=inv.snapshots,
            routes=inv.routes,
            excluded=inv.excluded,
            holidays=inv.holidays,
            gtfs_span=feed.span,
            period=inv.period,
            notes=feed.notes,
            inputs=inv.notes,
            routes_count=len(feed.routes),
            trips=len(feed.trips),
            blocks=len(feed.blocks),
            stop_standards=inv.standards,
        )
        LOG.info(
            "%s | %s routes, %s trips | %s to %s",
            cfg["agency"],
            len(feed.routes),
            len(feed.trips),
            *feed.span,
        )
        for note in feed.notes:
            LOG.warning("%s", note)
        with (run / "route_lists.csv").open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=ROUTE_LIST_COLUMNS)
            writer.writeheader()
            writer.writerows(inv.route_entries)
        for name in selected:
            if (
                name == "ridership"
                and "apc" in inv.blocked
                and not cfg.get("explicit_selection")
                and "auto" in split(cfg["profiles"])
                and "ridership" not in split(cfg["include"])
                and "ridership" not in split(cfg["profiles"])
            ):
                LOG.info("ridership | SKIPPED | %s", inv.blocked["apc"])
                reports.append(Report(name, "SKIPPED", inv.blocked["apc"]))
                continue
            if (
                name == "stop_flags"
                and not cfg.get("stop_ridership")
                and not cfg.get("_ridecheck_stops")
                and not cfg.get("explicit_selection")
                and "auto" in split(cfg["profiles"])
                and "stop_flags" not in split(cfg["include"])
                and "facilities" not in split(cfg["profiles"])
            ):
                detail = "No stop_ridership file. The stop survey still runs."
                LOG.info("stop_flags | SKIPPED | %s", detail)
                reports.append(Report(name, "SKIPPED", detail))
                continue
            needs = JOBS[name].needs.split()
            if name in ("calendar", "headways"):
                needs += ["period", "snapshots"]
                if cfg["period_start"]:
                    needs.append("holidays")
            if name == "route_profile" and cfg["period_start"]:
                needs.append("snapshots")
            if name in ("headways", "hours", "interlining"):
                needs.append("fixed")
            issues = [inv.blocked[n] for n in needs if n in inv.blocked]
            notes = [inv.notes[n] for n in needs if n in inv.notes]
            if inv.excluded and name in (
                "route_diff",
                "stop_diff",
            ):
                notes.append("Full feed. No route exclusions applied.")
            if name in {"calendar", "headways"} and inv.snapshots:
                for item in inv.snapshots:
                    if name == "calendar" or item["day_type"] == "weekday":
                        picked = item["representative_date"] or "no eligible date"
                        notes.append(f"{item['day_type']} {picked}")
            if name == "archive":
                notes.append(
                    "Full schedules across all dates, including non-revenue trips. "
                    "Review archive/periods.csv and archive/archive_issues.csv."
                )
            if name == "hours" and not cfg["period_start"]:
                notes.append(f"Entire GTFS range {feed.span[0]} to {feed.span[1]}.")
            if inv.excluded and name in SCHEDULE_JOBS:
                if name == "hours" and inv.operating_trips:
                    notes.append(
                        f"{len(inv.hours_view().omit_trips)} trips excluded. "
                        f"{len(inv.operating_trips)} GTFS trips retained as non-revenue work."
                    )
                else:
                    notes.append(f"{len(inv.omit_trips)} trips excluded from schedule tables.")
            if not issues:
                try:
                    if name == "coverage" and cfg.get("resume_coverage"):
                        python = cfg["gis_python_exe"] or cfg["python_exe"] or child_python()
                        saved = Path(cfg["demographics"])
                        actual = verified_counties(saved, python, cfg, inv)
                        notes.append(f"Reusing {saved}. Counties: {actual}.")
                    if name == "coverage" and (raw_census(cfg) or acs_folder(cfg)):
                        dest = run / "census"
                        prepared = dict(cfg, demographics=str(dest / "joined.shp"))
                        cmd = command(name, prepared, inv, root, snapshot, run / name)
                        commands["census"] = (
                            acs_command(root, cfg, cmd[0], dest)
                            if acs_folder(cfg)
                            else census_command(root, cfg, cmd[0], dest, inv)
                        )
                        census = Report("census", "READY", inv.notes["demographics"])
                        reports.append(census)
                        commands[name] = cmd
                    else:
                        commands[name] = command(name, cfg, inv, root, snapshot, run / name)
                    if name in {"archive", "max_load", "ntd", "ridecheck"} and validate:
                        commands[name].append("--check-only")
                except (*ERRORS, subprocess.SubprocessError) as exc:
                    issues.append(str(exc))
            reports.append(
                Report(name, "BLOCKED" if issues else "READY", " | ".join(issues + notes))
            )
    if conversion is not None:
        reports.insert(0, conversion)
    try:
        if _PASTED:
            # The edited cell can differ from the .py file on disk.
            values = {
                "PROJECT_FOLDER": str(root),
                "VALIDATE_ONLY": validate,
                "ONLY_JOBS": ONLY_JOBS,
                "RESUME_COVERAGE": RESUME_COVERAGE,
                "SETTINGS_DIR": str(folder),
                "OUTPUT_DIR": str(output),
                "REQUIRE_RUN_LOG": REQUIRE_RUN_LOG,
                "SUMMARY_FILENAME": SUMMARY_FILENAME,
            }
            block = "\n" + "".join(f"{key} = {value!r}\n" for key, value in values.items())
        else:
            src = Path(_SCRIPT) if _SCRIPT else root / "run_planning_tools.py"
            script_text = src.read_text(encoding="utf-8") if src.is_file() else ""
            block = script_text.partition("# === BEGIN CONFIG ===")[2].partition(
                "# === END CONFIG ==="
            )[0]
        sidecar.write_text(
            "# === BEGIN CONFIG ==="
            + block
            + "# === END CONFIG ===\n"
            + json.dumps(audit, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        if (run / "route_lists.csv").exists():
            (run / "route_lists_runlog.txt").write_bytes(sidecar.read_bytes())
    except OSError:
        if REQUIRE_RUN_LOG:
            raise
        LOG.warning("Unable to write %s", sidecar)

    def check_stop_source(report: Report) -> None:
        """Never run the amenity check against a missing or stale intermediate."""
        if (
            report.job != "stop_flags"
            or report.status != "READY"
            or not cfg.get("_ridecheck_stops")
        ):
            return
        job = next(r for r in reports if r.job == "ridecheck")
        issue = run / "ridecheck" / "stop_issue.txt"
        if issue.is_file():
            report.status = "BLOCKED"
            report.detail = issue.read_text(encoding="utf-8") + " See ridecheck/console.log."
        elif job.status not in {"READY", "SUCCESS", "PARTIAL"} or (
            not validate and not Path(cfg["_ridecheck_stops"]).is_file()
        ):
            report.status = "BLOCKED"
            report.detail = "No verified stop input. See ridecheck in run_summary.csv."

    if validate:
        for report in reports:
            check_stop_source(report)
            if (
                report.job in {"archive", "max_load", "ntd", "ridecheck"}
                and report.status == "READY"
            ):
                execute(report, commands[report.job], run / report.job, cfg)
                if report.status == "SUCCESS":
                    report.status = "READY"
    save_summary(summary, reports)
    for report in reports:
        if not _PASTED or report.status == "BLOCKED":
            LOG.info("%s | %s | %s", report.job, report.status, report.detail)
    if not validate:
        if SCHEDULE_JOBS & commands.keys() and inv.excluded:
            try:
                schedule_tables(Path(cfg["gtfs"]), inv, run / "schedule_tables.zip")
            except ERRORS as exc:
                for report in reports:
                    if report.status == "READY" and report.job in SCHEDULE_JOBS:
                        report.status = "FAILED"
                        report.detail = f"Schedule input preparation failed: {exc}"
                save_summary(summary, reports)
        for report in reports:
            check_stop_source(report)
            if report.status == "BLOCKED" and report.job == "stop_flags":
                save_summary(summary, reports)
            if report.status == "READY" and report.job == "hours" and inv.operating_trips:
                try:
                    schedule_tables(Path(cfg["gtfs"]), inv.hours_view(), run / "hours_tables.zip")
                except ERRORS as exc:
                    report.status = "FAILED"
                    report.detail = f"Hours input preparation failed: {exc}"
                    save_summary(summary, reports)
            if report.job == "coverage" and census and census.status != "SUCCESS":
                report.status = "BLOCKED"
                report.detail = "Census preparation failed. See census/console.log."
                save_summary(summary, reports)
            if report.status == "READY" and report.job == "route_profile":
                try:
                    save_scope(run, reports, cfg, inv)
                except (*ERRORS, KeyError) as exc:
                    report.status = "BLOCKED"
                    report.detail = f"Cannot verify input scopes in run_scope.csv. {exc}"
                    save_summary(summary, reports)
            if report.status == "READY":
                LOG.info("Running %s", report.job)
                execute(report, commands[report.job], run / report.job, cfg)
                # The paired block join uses county_fips.txt. A native ACS table
                # defines its own scope and the reader checks every requested GEOID.
                if report.job == "census" and report.status == "SUCCESS" and raw_census(cfg):
                    try:
                        verified_counties(
                            run / "census/joined.shp", commands["census"][0], cfg, inv
                        )
                    except (*ERRORS, subprocess.SubprocessError) as exc:
                        report.status = "FAILED"
                        report.detail = f"Joined layer check failed: {exc}"
                        LOG.error("%s", report.detail)
                LOG.info(
                    "%s | %s | %s warnings | %.2fs",
                    report.job,
                    report.status,
                    report.warnings,
                    report.seconds,
                )
                if report.job in {"max_load", "ntd", "ridecheck"} and not _PASTED:
                    LOG.info("%s | %s", report.job, report.detail)
                save_summary(summary, reports)
    try:
        save_scope(run, reports, cfg, inv)
        LOG.info("Report scopes: %s", run / "run_scope.csv")
    except (*ERRORS, KeyError) as exc:
        LOG.error("Could not write run_scope.csv. %s", exc)
        reports.append(Report("scope", "FAILED", f"Check run_scope.csv. {exc}"))
    save_summary(summary, reports)
    for report in reports:
        problem = report.status in {"BLOCKED", "FAILED", "PARTIAL"}
        if problem or report.warnings:
            log = run / report.folder / "console.log"
            # Preflight can block a job before there is a job folder or console log.
            target = log if report.folder and log.is_file() else summary
            detail = report.detail if problem else f"{report.warnings} warnings"
            LOG.info("%s | %s | %s", report.job, detail, target)
    LOG.info("Summary: %s", summary)
    states = {r.status for r in reports}
    return 1 if "FAILED" in states else 2 if {"BLOCKED", "PARTIAL"} & states else 0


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


def build_arg_parser() -> argparse.ArgumentParser:
    """Expose setup, selection and preflight to shell and notebook callers."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--repo-dir", type=Path, default=REPO_DIR, help="Repository root")
    parser.add_argument("--settings-dir", type=Path, default=SETTINGS_DIR, help="Settings folder")
    parser.add_argument("--output-dir", type=Path, help="Override the output folder")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume-coverage",
        default=RESUME_COVERAGE,
        metavar="JOINED_SHP",
        help="Run only coverage using a saved Census join, relative to the repository root.",
    )
    mode.add_argument(
        "--coverage-log", metavar="RUN_FOLDER", help="Show a prior coverage log and exit"
    )
    mode.add_argument("--init", action="store_true", help="Create missing settings files only")
    mode.add_argument("--sample", action="store_true", help="Use built-in Mock DC settings")
    mode.add_argument("--list", action="store_true", help="List registered reports")
    parser.add_argument(
        "--only", default=ONLY_JOBS, help="Override selection with comma-separated job names"
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        default=VALIDATE_ONLY,
        help="Check inputs including archive validation and raw CLEVER conversion",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 for success, 1 for runtime failure and 2 for blocked inputs."""
    import tempfile

    if not _IN_KERNEL and not _PASTED:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    if args.list:
        for name, job in JOBS.items():
            LOG.info("%-12s %-14s %s.py", job.profile, name, job.script)
        return 0
    root = args.repo_dir.expanduser().resolve()
    if args.coverage_log:
        return 0 if show_coverage_log(root / Path(args.coverage_log).expanduser()) else 2
    folder = (root / args.settings_dir.expanduser()).resolve()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            if args.init:
                templates(folder)
                return 0
            if args.sample:
                folder = Path(tmp)
                templates(folder, True)
                paths = folder / "input_paths.txt"
                paths.write_text(
                    paths.read_text(encoding="utf-8").replace(
                        "../sample_data/", str(root / "sample_data") + os.sep
                    ),
                    encoding="utf-8",
                )
            cfg = settings_from(folder)
            if args.sample:
                cfg["max_load_workbook"] = str(
                    root
                    / "tests/fixtures/avl_apc_exports/mock_statistics_by_route_and_trip_dc.xlsx"
                )
            if args.resume_coverage:
                if args.only and args.only != "coverage":
                    raise ValueError(
                        "--resume-coverage runs only coverage. Remove conflicting --only."
                    )
                saved = (root / Path(args.resume_coverage).expanduser()).resolve()
                cfg.update(
                    resume_coverage=str(saved),
                    demographics=str(saved),
                    census_csv="",
                    census_shp="",
                )
                args.only = "coverage"
            selected = selection(cfg, args.only)
            source = None
            if args.only:
                cfg["explicit_selection"] = "true"
            if cfg["clever_folder"] and ("otp" in selected or "tides_qaqc" in selected):
                source = Path(cfg["clever_folder"])
                if args.only:
                    cfg["explicit_otp"] = "true"
            output = args.output_dir or (
                Path(cfg["output_dir"]) if cfg["output_dir"] else root / OUTPUT_DIR
            )
            output = output.expanduser().resolve()
            cfg["output_dir"] = str(output)
        except ERRORS as exc:
            if _PASTED:
                LOG.error("Check the files in %s. %s", folder, exc)
            else:
                LOG.error("Settings: %s. Use --init for missing files.", exc)
            return 2
        try:
            return run_batch(root, folder, cfg, selected, output, args.validate_only, source)
        except ERRORS as exc:
            LOG.error("Run failed: %s", exc)
            return 1
        except KeyboardInterrupt:
            LOG.warning("Stopped by user.")
            return 130


def run_in_notebook() -> int:
    """Run once with visible logging and restore the kernel's logging state."""
    if _PASTED:
        root = REPO_DIR.expanduser().resolve()
        missing = [p for p in (root / "scripts", root / SETTINGS_DIR) if not p.is_dir()]
        if missing:
            sys.stdout.write(
                f"Could not find {missing[0]}.\n"
                "Set PROJECT_FOLDER near the top of this cell to the extracted folder "
                "containing scripts and planning_settings. Rerun this cell.\n"
            )
            return 2
    # Use a temporary handler since Jupyter may already have configured root logging.
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    old_level, propagate, disabled = LOG.level, LOG.propagate, LOG.disabled
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    LOG.disabled = False
    LOG.addHandler(handler)
    try:
        packages.cache_clear()
        if _PASTED:
            LOG.info("Checking inputs in %s", REPO_DIR.resolve())
        # Ignore -f and other kernel arguments. Retain explicit flags passed by %run.
        try:
            return main([] if _PASTED else sys.argv[1:])
        except SystemExit as exc:
            return int(exc.code or 0)
    finally:
        LOG.removeHandler(handler)
        handler.close()
        LOG.setLevel(old_level)
        LOG.propagate, LOG.disabled = propagate, disabled


def show_coverage_log(folder: Path, job: str = "coverage") -> bool:
    """Display the last messages without starting a report or opening a GIS session."""
    log = folder / job / "console.log"
    try:
        with log.open(encoding="utf-8", errors="replace") as handle:
            sys.stdout.write(f"Last messages from {log}\n")
            sys.stdout.writelines(deque(handle, maxlen=40))
            sys.stdout.write("\n")
    except OSError as exc:
        sys.stdout.write(f"Could not read {log}: {exc}\n")
        return False
    return True


def show_notebook_results(folder: Path) -> Any:
    """Show the exact run just completed and return its summary for later cells."""
    summary = folder / SUMMARY_FILENAME
    if not summary.is_file():
        sys.stdout.write(f"No summary was written. Check the messages above and {folder}.\n")
        return None
    with summary.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        if row["status"] in ("FAILED", "BLOCKED", "PARTIAL"):
            sys.stdout.write(f"{row['job']} {row['status']}. {row['detail']}\n")
        if row["job"] in {"max_load", "ntd", "ridecheck"} and row["status"] in {"SUCCESS", "READY"}:
            sys.stdout.write(f"{row['job']} | {row['detail']}\n")
            continue
        if row["job"] in {"coverage", "census"} and row["folder"]:
            log = folder / row["folder"] / "console.log"
            if row["status"] == "FAILED":
                show_coverage_log(folder, row["job"])
                continue
            if row["job"] == "coverage" and row["status"] == "SUCCESS" and log.is_file():
                with log.open(encoding="utf-8", errors="replace") as handle:
                    lines = deque(handle, maxlen=40)
                totals = False
                for line in lines:
                    totals = totals or "Service buffer totals" in line
                    if totals:
                        sys.stdout.write(line)
        if int(row["warnings"] or 0):
            log = folder / row["folder"] / "console.log"
            if log.is_file():
                warnings = [
                    line.strip()
                    for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
                    if "WARNING" in line.upper()
                ]
                for warning in warnings[:6]:
                    sys.stdout.write(f"{row['job']} | {warning}\n")
                if len(warnings) > 6:
                    sys.stdout.write(f"Additional warnings in {log}\n")
    issues = folder / "archive" / "archive_issues.csv"
    if issues.is_file():
        with issues.open(encoding="utf-8-sig", newline="") as handle:
            for issue in csv.DictReader(handle):
                if issue["severity"] == "REVIEW":
                    sys.stdout.write(f"Review {issue['start_date']}. {issue['action']}\n")
    try:
        import pandas as pd
        from IPython.display import display  # ty: ignore[import-not-found]
    except ImportError:
        for row in rows:
            sys.stdout.write(f"{row['job']}  {row['status']}  {row['detail']}\n")
        return rows
    table = pd.DataFrame.from_records(rows)
    display(table[["job", "status", "warnings", "seconds", "folder"]])
    return table


# Clear previous results when a planner pastes and runs the cell again.
run_folder: Optional[Path] = None
run_summary: Any = None

if __name__ == "__main__":
    if _IN_KERNEL or _PASTED:
        exit_code = run_in_notebook()
        if run_folder is not None:
            run_summary = show_notebook_results(run_folder)
        if exit_code:
            sys.stdout.write(f"Runner returned {exit_code}. Check the messages above.\n")
    else:
        raise SystemExit(main())
