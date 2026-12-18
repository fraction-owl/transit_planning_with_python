"""Join ridership data to bus stop point features (GeoPandas port).

This script merges stop-level ridership data with stop locations (from a
shapefile/GeoPackage/GeoJSON/etc., or GTFS stops.txt in a feed folder or .zip),
and optionally performs a spatial join to polygons (e.g., Census Blocks) for
geographic aggregation.

Ridership can come from any of three sources (RIDERSHIP_SOURCE):

- The Ridecheck STOP_USAGE_(BY_STOP_ID).XLSX export (XBOARDINGS / XALIGHTINGS).
- The Ridecheck RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX export
  (BOARD_ALL / ALIGHT_ALL, one row per route, direction, time period and stop; the
  periods are summed to a daily total).
- TIDES stop_visits.csv and trips_performed.csv. Their counts are averaged to daily
  boardings and alightings per route_id and stop_id over the service dates kept
  (see the TIDES settings), so they read like the Ridecheck averages. TIDES stop_id
  is the GTFS stop_id, so a TIDES run joins on TIDES_GTFS_KEY_FIELD.

The boardings/alightings columns are renamed to EXCEL_BOARD_FIELD /
EXCEL_ALIGHT_FIELD on read, so every output uses the same column names whichever
source was read.

Outputs:
    Each run writes into a new OUTPUT_FOLDER/stops_ridership_<timestamp> folder,
    starting with the run log, which is written before anything is exported.

    - Stops with ridership attributes (one file, or split by route)
    - CSV summaries (per-stop and optional per-polygon aggregation)
    - ridership_reconciliation.csv (matched vs. unmatched vs. blank-STOP_ID totals;
      in-polygon, on-boundary, and outside-polygon totals when polygons are used;
      and the sum of negative values included) and unmatched_ridership.csv (the
      ridership rows that matched no stop)
    - ridership_value_issues.csv (Excel sources: every blank, malformed, or
      negative boardings/alightings cell, with its original value and the value used)
    - Optional polygon layer with aggregated ridership
    - Optional per-route boardings/alightings maps from GTFS shapes (see DRAW_PLOTS)

Multi-period mode:
    Write stop_ridership_by_period.csv and optional WGS84 GeoPackage. SPLIT_BY_ROUTE
    also writes route_stop_ridership_by_period for observed route/stop combinations.
    stop_key is the configured textual join key. Period presence columns distinguish
    workbook observations from inventory membership (not proof that a route serves
    a stop). Changes compare the first and last configured periods. Both endpoints
    must have a workbook row and a feed match. Percent changes are in percent units
    (12.5 = +12.5%) and are blank when the first period's value is zero or negative.
    Existing cell-value policies apply.
    The map uses the most recent usable location; CSV also retains unlocated rows.
    Each period has its own reconciliation and value diagnostics. Comparison mode
    uses the stop inventory directly; polygon exports and PNGs are single-period options.
    Each period's workbook is read as RIDERSHIP_SOURCE says; TIDES is not supported
    in this mode (run once per period with TIDES_START_DATE / TIDES_END_DATE).

Typical usage:
    Update the paths in the CONFIGURATION section and run from a shell or a
    Jupyter notebook with the open-source geospatial stack (geopandas) installed.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import sys
import warnings
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Iterable, Optional

import geopandas as gpd
import pandas as pd

# Path to this script's own source. Undefined in a Jupyter kernel (no __file__),
# so fall back to None; the run log handles a missing source gracefully.
try:
    SELF_PATH: Optional[Path] = Path(__file__).resolve()
except NameError:
    SELF_PATH = None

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

# INPUTS --------------------------------------------------------------------
# Bus stops can be a GTFS feed FOLDER or .zip, a GTFS stops.txt, or a vector file
# (.shp/.gpkg/.geojson/...). A .zip holding a stops.txt is read as a GTFS feed;
# any other .zip (e.g. a zipped shapefile) as a vector file. For plotting
# (DRAW_PLOTS), point this at a GTFS feed FOLDER or .zip so shapes.txt,
# trips.txt, routes.txt and stops.txt can be read.
BUS_STOPS_INPUT = Path(r"Your\File\Path\To\GTFS_folder")  # folder, .zip, stops.txt, or vector

# Which ridership input to read:
#   "stop_usage"                  - STOP_USAGE_(BY_STOP_ID).XLSX in EXCEL_FILE
#   "ridership_by_route_and_stop" - RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX
#                                   in EXCEL_FILE (all time periods are summed)
#   "tides"                       - TIDES_STOP_VISITS_PATH + TIDES_TRIPS_PERFORMED_PATH
RIDERSHIP_SOURCE: str = "stop_usage"

# Path to the Excel ridership export (either Ridecheck export).
EXCEL_FILE = Path(r"Your\File\Path\To\STOP_USAGE_(BY_STOP_ID).XLSX")

# TIDES tables (RIDERSHIP_SOURCE = "tides"). Boardings and alightings are summed
# per route_id x stop_id and divided by the number of service dates with any
# observed stop visit after the filters below, giving average daily values.
# As in ridership_from_tides.py, canceled and non-revenue trips, Skipped visits,
# exact duplicate visits, and whole trips with missing APC counts are left out.
TIDES_STOP_VISITS_PATH = Path(r"Your\File\Path\To\stop_visits.csv")
TIDES_TRIPS_PERFORMED_PATH = Path(r"Your\File\Path\To\trips_performed.csv")
# Days of the week to average over (full names or three-letter abbreviations);
# an empty list keeps every day.
TIDES_DAYS_OF_WEEK: list[str] = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
# Optional service-date range as "YYYY-MM-DD", both ends inclusive. None = no limit.
TIDES_START_DATE: Optional[str] = None
TIDES_END_DATE: Optional[str] = None
# Service dates to leave out, e.g. holidays on a weekday: ["2026-01-19"].
TIDES_EXCLUDE_DATES: list[str] = []

# Route names are compared as trimmed text, so a numeric Excel route 798
# matches "798". ROUTE_FILTER_LIST holds ROUTE_NAME values for the Excel
# sources and GTFS route_id values for TIDES.

# Multi-period comparison. Leave empty for the original single-workbook workflow.
# List comparable reports oldest first (same units, day type and route scope).
# Each tuple is (unique label, GTFS feed or point layer, ridership workbook).
# Reuse a feed path when appropriate. Labels become CSV column suffixes.
PERIOD_INPUTS: list[tuple[str, Path, Path]] = [
    # ("sep_2026", Path(r"C:/data/sep_gtfs.zip"), Path(r"C:/data/sep_weekday.xlsx")),
    # ("oct_2026", Path(r"C:/data/oct_gtfs.zip"), Path(r"C:/data/oct_weekday.xlsx")),
]
WRITE_COMPARISON_GPKG = True
MOVE_THRESHOLD_FT = 75.0  # Flag largest move between successive available locations.

ROUTE_FILTER_LIST: list[str] = []
SPLIT_BY_ROUTE = False

# Each run writes into its own new folder, OUTPUT_FOLDER/stops_ridership_<timestamp>,
# so earlier outputs are never overwritten.
OUTPUT_FOLDER = Path(r"Your\Folder\Path\To\Output")

# Subfolder names (under the run folder) for the two bulky output types.
# CSVs and the run log stay at the run folder root.
VECTOR_SUBDIR: str = "vector"
PLOT_SUBDIR: str = "plots"

# Optional polygons (set to None to disable)
# A .zip holding the shapefile also works.
POLYGON_LAYER: Optional[Path] = Path(r"Your\File\Path\To\census_blocks.shp")

# OUTPUT FORMAT
OUT_FORMAT = "shp"  # "shp" | "gpkg"

# FIELDS & JOIN KEYS --------------------------------------------------------
GTFS_KEY_FIELD = "stop_code"  # Excel sources
# TIDES stop_visits.stop_id is the GTFS stop_id, so TIDES runs join on this field.
TIDES_GTFS_KEY_FIELD = "stop_id"
# Stop layer key. It must hold the IDs your ridership source uses: the Excel
# STOP_ID, or the GTFS stop_id for TIDES.
SHAPE_KEY_FIELD = "StopId"

GTFS_SECONDARY_ID_FIELD = "stop_id"
SHAPE_SECONDARY_ID_FIELD = "StopNum"

POLYGON_JOIN_FIELD = "GEOID"
POLYGON_FIELDS_TO_KEEP = ["NAME", "GEOID", "GEOIDFQ"]

GTFS_LON_FIELD = "stop_lon"
GTFS_LAT_FIELD = "stop_lat"

# Excel fields expected (RIDERSHIP_SOURCE = "stop_usage"). These are also the
# ridership column names used in the outputs, whichever source is read.
EXCEL_STOP_ID_FIELD = "STOP_ID"
EXCEL_ROUTE_FIELD = "ROUTE_NAME"
EXCEL_BOARD_FIELD = "XBOARDINGS"
EXCEL_ALIGHT_FIELD = "XALIGHTINGS"
# Boardings/alightings columns of the RIDERSHIP_BY_ROUTE_AND_STOP export (it also
# has STOP_ID and ROUTE_NAME). They are renamed to the two fields above on read.
ROUTE_AND_STOP_BOARD_FIELD = "BOARD_ALL"
ROUTE_AND_STOP_ALIGHT_FIELD = "ALIGHT_ALL"

# Output ridership fields (short for shapefile compatibility)
OUT_BOARD = "XBOARD"
OUT_ALIGHT = "XALIGHT"
OUT_TOTAL = "XTOTAL"
# 1 = stop lies on a polygon boundary and inside no polygon (polygon joins use
# "within", so such stops get no polygon); 0 otherwise. Only when POLYGON_LAYER is set.
OUT_ON_EDGE = "POLY_EDGE"

# RIDERSHIP VALUES ----------------------------------------------------------
# Every blank, malformed, or negative boardings/alightings cell is listed in
# ridership_value_issues.csv (Excel row, field, original value, value used).
# Malformed = not blank but not a number (e.g. "n/a", "12 boards").
# "error" — stop and list them.  "zero" — count them as 0.
MALFORMED_VALUE_POLICY: str = "error"
BLANK_VALUE_POLICY: str = "zero"
# Negative values are kept as-is (they may be legitimate adjustments or errors)
# and reported with counts and sums in the log, the issues file, and the
# reconciliation's of_which_negative_values row.

# DUPLICATES ----------------------------------------------------------------
# What to do when a stop that has ridership matches more than one row after
# the joins: its key is on several points in the stop layer, or the stop is
# inside overlapping polygons. Duplicated keys without ridership are ignored.
# "error" — stop and list the affected keys.
# "split" — divide that stop's ridership evenly across its rows, so stop,
#           polygon, and reconciliation totals still add up.
DUPLICATE_STOP_POLICY: str = "error"

# PLOTTING ------------------------------------------------------------------
# Master switch for per-route boardings/alightings maps. Requires BUS_STOPS_INPUT
# to resolve to a GTFS feed folder or .zip (for shapes.txt / trips.txt / routes.txt).
DRAW_PLOTS: bool = False

# Ridership color bins: (lower_inclusive, upper_exclusive, color, legend_label).
# Half-open [lower, upper); use math.inf for the open-ended top bin. Edit freely.
# NOTE: as written green = low ridership and red = high — the inverse of the usual
# "red = alert" convention. Swap the color strings if that's not intended.
RIDERSHIP_BINS: list[tuple[float, float, str, str]] = [
    (0.0, 5.0, "green", "0–4.9"),
    (5.0, 25.0, "yellow", "5–24.9"),
    (25.0, math.inf, "red", "25+"),
]
# Missing and negative values get their own colors and legend entries instead
# of a ridership bin color. Other values outside the bins take the nearest bin.
PLOT_NO_DATA_COLOR: str = "lightgray"
PLOT_NEGATIVE_COLOR: str = "purple"

# Draw every shape_id for a route (all patterns/directions) vs. only the single
# longest representative shape. Ridership ROUTE_NAME is matched to GTFS routes on
# route_short_name (route_id for TIDES), uppercased + stripped; adjust
# normalize_route_name if needed.
PLOT_ALL_SHAPES_PER_ROUTE: bool = True

PLOT_DPI: int = 200
PLOT_MARKER_SIZE: int = 25  # stop marker area (points^2)
PLOT_EXTENT_PAD_FRAC: float = 0.05  # pad centerline bbox by this fraction

# Legend placement. "outside" pins it to the right of the map so it never covers
# data (the map gets a right margin). "best" lets matplotlib pick the in-frame
# corner that overlaps the least data — lighter, but can still land on stops when
# the route fills the frame. Any valid matplotlib loc string also works.
PLOT_LEGEND_LOC: str = "outside"

# Optional roads/basemap vector file drawn UNDER the route and stops for context.
# Set to None to skip. Read via geopandas and reprojected to WGS84 on the fly, so a
# projected roads layer (e.g. State Plane) still aligns with the GTFS lon/lat.
# It is read once and bbox-filtered to each route's extent for speed.
# Roads are kept light and thin so they recede; the darker/thicker route reads on
# top. (Darkening roads makes them blend with the route — push them lighter.)
# A .zip holding the shapefile also works.
ROADS_SHAPEFILE: Optional[Path] = None
ROADS_COLOR: str = "0.75"  # matplotlib grayscale: larger = lighter (route line is 0.4)
ROADS_LINEWIDTH: float = 0.5  # thinner than the route line (1.2)

# Route centerline styling. When USE_GTFS_ROUTE_COLOR is True and routes.txt
# supplies a route_color, that hex is used for the line; otherwise the neutral
# ROUTE_DEFAULT_COLOR is used. Default off: a colored line can clash with the
# green/yellow/red ridership encoding of the stops.
USE_GTFS_ROUTE_COLOR: bool = False
ROUTE_DEFAULT_COLOR: str = "0.4"
ROUTE_LINEWIDTH: float = 1.2

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# The run log is written first, before any export. When True, a failed run-log
# write removes the (still empty) run folder and exits 1, so the analyst is
# never left with outputs that lack a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# In a Jupyter kernel __file__ is undefined, so the run log cannot read this
# script's own source to capture the config block verbatim. Optionally point
# this at the .py on disk to restore verbatim capture. If left empty, the run
# log falls back to a snapshot of the live config values instead.
SOURCE_FILE_OVERRIDE: str = r""

# === END CONFIG ===

RIDERSHIP_SOURCES: tuple[str, ...] = ("stop_usage", "ridership_by_route_and_stop", "tides")

_WEEKDAY_NAMES: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

# =============================================================================
# HELPERS
# =============================================================================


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


def is_gtfs_txt(path: Path) -> bool:
    """Return True if input should be treated as GTFS stops.txt."""
    return path.suffix.lower() == ".txt"


def is_gtfs_zip(path: Path) -> bool:
    """Return True if *path* is a .zip holding a GTFS stops.txt (not, say, a zipped shapefile)."""
    if path.suffix.lower() != ".zip" or not path.is_file():
        return False
    try:
        with zipfile.ZipFile(path) as archive:
            return any(os.path.basename(name) == "stops.txt" for name in archive.namelist())
    except zipfile.BadZipFile:
        return False


def is_gtfs_input(path: Path) -> bool:
    """Return True if input is GTFS (a feed folder or .zip, or a stops.txt)."""
    return path.is_dir() or is_gtfs_txt(path) or is_gtfs_zip(path)


def resolve_gtfs_dir(path: Path) -> Optional[Path]:
    """Return the GTFS feed (folder or .zip) implied by *path*, or None.

    A directory or a GTFS .zip is returned as-is; a stops.txt path returns its
    parent folder; a vector file (or anything else) returns None.
    """
    if path.is_dir() or is_gtfs_zip(path):
        return path
    if is_gtfs_txt(path):
        return path.parent
    return None


def resolve_stops_table(path: Path) -> Path:
    """Return the GTFS stops table path.

    If *path* is a folder, its stops.txt is used; otherwise the input is
    returned unchanged.
    """
    if path.is_dir():
        return path / "stops.txt"
    return path


def _clean_id(value: Any) -> Optional[str]:
    """Render one identifier as a trimmed string; missing or blank -> None.

    Integral floats lose their trailing '.0' (a numeric column holding a blank
    reads 123 as 123.0), so the same ID matches whether it was read as a number
    or as text. Leading zeros in text IDs are kept.
    """
    if pd.isna(value):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    return text or None


def _safe_to_str(series: pd.Series) -> pd.Series:
    """Normalize identifier values with _clean_id, preserving NaNs."""
    return series.map(_clean_id).astype(object)


def _require_columns(df: pd.DataFrame, required: Iterable[str], context: str) -> None:
    """Raise a clear error if required columns are missing."""
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Missing required columns in {context}: {missing}")


def _to_common_crs(
    points: gpd.GeoDataFrame, polygons: gpd.GeoDataFrame
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Reproject points/polygons to a common CRS (prefers polygons CRS)."""
    if polygons.crs is None and points.crs is None:
        raise ValueError("Both points and polygons are missing CRS; cannot spatial-join safely.")
    if polygons.crs is None:
        raise ValueError("Polygon layer has no CRS; define it before running.")
    if points.crs is None:
        raise ValueError("Stop layer has no CRS; define it before running.")

    if points.crs != polygons.crs:
        points = points.to_crs(polygons.crs)

    return points, polygons


def _require_unique_polygon_ids(polygons: gpd.GeoDataFrame) -> None:
    """Raise if POLYGON_JOIN_FIELD repeats across polygon features.

    Ridership is summed per ID and attached to every feature carrying that ID,
    so a repeated ID would report the same total on each of its features.
    """
    ids = polygons[POLYGON_JOIN_FIELD].dropna()
    repeated = sorted(ids[ids.duplicated()].astype(str).unique())
    if repeated:
        raise ValueError(
            f"POLYGON_JOIN_FIELD '{POLYGON_JOIN_FIELD}' repeats across polygon features "
            f"({len(repeated)} ID(s), e.g. {repeated[:10]}); each would report the same "
            "ridership total. Dissolve the polygon layer by that field before running."
        )


def output_path(run_dir: Path, base: str, route: Optional[str] = None) -> Path:
    """Build an output file path (under run_dir/VECTOR_SUBDIR) for the chosen output format."""
    suffix = ".gpkg" if OUT_FORMAT.lower() == "gpkg" else ".shp"
    name = f"{base}_{route}{suffix}" if route else f"{base}{suffix}"
    return run_dir / VECTOR_SUBDIR / name


def new_run_dir(output_folder: Path) -> Path:
    """Create and return a new, empty folder for this run under *output_folder*.

    Raises:
        FileExistsError: A folder with this run's timestamp already exists
            (two runs started within the same second).
    """
    run_dir = output_folder / f"stops_ridership_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


def _drop_case_insensitive_duplicate_fields(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Drop later columns whose names collide case-insensitively.

    OGR field names are case-insensitive, so GPKG/SHP cannot hold, for example,
    both GTFS ``stop_id`` and Excel ``STOP_ID`` (which duplicate the stop key
    after the inner join). Keeps the first occurrence, drops later collisions,
    and logs each drop. Only affects the vector write; CSV exports keep both.
    """
    seen: dict[str, str] = {}
    drop: list[str] = []
    geom_name = gdf.geometry.name
    for col in gdf.columns:
        if col == geom_name:
            continue
        key = col.lower()
        if key in seen:
            logging.warning(
                "Dropping column '%s' from vector output: it collides "
                "case-insensitively with '%s' (OGR field names are case-insensitive).",
                col,
                seen[key],
            )
            drop.append(col)
        else:
            seen[key] = col
    return gdf.drop(columns=drop) if drop else gdf


def write_vector(gdf: gpd.GeoDataFrame, path: Path, layer: Optional[str] = None) -> None:
    """Write a GeoDataFrame to disk as GPKG or SHP (creating parent dirs)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    gdf = _drop_case_insensitive_duplicate_fields(gdf)
    if path.suffix.lower() == ".gpkg":
        gdf.to_file(path, layer=layer or "data", driver="GPKG")
    elif path.suffix.lower() == ".shp":
        gdf.to_file(path, driver="ESRI Shapefile")
    else:
        raise ValueError(f"Unsupported output format: {path.suffix}")


def _write_csv(df: pd.DataFrame, path: Path) -> None:
    """Write *df* to *path* as CSV and log it."""
    df.to_csv(path, index=False)
    logging.info("Wrote %s", path)


# =============================================================================
# RIDERSHIP SOURCES
# =============================================================================


def gtfs_key_field() -> str:
    """Return the stops.txt field the ridership stop IDs match.

    TIDES stop_visits carry the GTFS stop_id (TIDES_GTFS_KEY_FIELD); the Ridecheck
    exports carry the public stop number (GTFS_KEY_FIELD).
    """
    return TIDES_GTFS_KEY_FIELD if RIDERSHIP_SOURCE == "tides" else GTFS_KEY_FIELD


def validate_ridership_settings() -> None:
    """Check RIDERSHIP_SOURCE and the TIDES date settings before anything runs.

    Raises:
        ValueError: RIDERSHIP_SOURCE is unknown, or a TIDES day or date setting
            cannot be read.
    """
    if RIDERSHIP_SOURCE not in RIDERSHIP_SOURCES:
        raise ValueError(
            f"RIDERSHIP_SOURCE must be one of {list(RIDERSHIP_SOURCES)}, got {RIDERSHIP_SOURCE!r}."
        )
    if RIDERSHIP_SOURCE == "tides":
        _tides_weekday_numbers(TIDES_DAYS_OF_WEEK)
        _parse_setting_date(TIDES_START_DATE, "TIDES_START_DATE")
        _parse_setting_date(TIDES_END_DATE, "TIDES_END_DATE")
        for value in TIDES_EXCLUDE_DATES:
            _parse_setting_date(value, "TIDES_EXCLUDE_DATES")


def _tides_weekday_numbers(days: Iterable[str]) -> set[int]:
    """Map day names (full or three-letter, any case) to weekday numbers (Monday = 0).

    Raises:
        ValueError: A name is not a day of the week.
    """
    lookup = {name: i for i, name in enumerate(_WEEKDAY_NAMES)}
    lookup.update({name[:3]: i for i, name in enumerate(_WEEKDAY_NAMES)})
    numbers: set[int] = set()
    for day in days:
        key = str(day).strip().lower()
        if key not in lookup:
            raise ValueError(f"TIDES_DAYS_OF_WEEK has {day!r}, which is not a day of the week.")
        numbers.add(lookup[key])
    return numbers


def _parse_setting_date(value: Optional[str], setting: str) -> Optional[pd.Timestamp]:
    """Parse a "YYYY-MM-DD" setting to a midnight Timestamp; None or blank -> None.

    Raises:
        ValueError: The value is not a readable date.
    """
    if value is None or not str(value).strip():
        return None
    message = f"{setting} must be a date like '2026-01-31', got {value!r}."
    try:
        stamp = pd.Timestamp(str(value).strip())
    except ValueError as exc:
        raise ValueError(message) from exc
    if not isinstance(stamp, pd.Timestamp):  # e.g. "NaT"
        raise ValueError(message)
    return stamp.normalize()


def _parse_tides_dates(values: pd.Series) -> pd.Series:
    """Parse a TIDES service_date column to midnight timestamps (NaT where unreadable)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return pd.to_datetime(values, errors="coerce").dt.normalize()


def _tides_status(df: pd.DataFrame, column: str, blank: str) -> pd.Series:
    """Return *column* stripped and casefolded, blanks as *blank* (all *blank* if absent)."""
    if column not in df.columns:
        return pd.Series(blank, index=df.index)
    text = df[column].fillna("").astype(str).str.strip()
    return text.where(text != "", blank).str.casefold()


def load_tides_ridership(
    stop_visits_path: str | os.PathLike[str], trips_performed_path: str | os.PathLike[str]
) -> pd.DataFrame:
    """Average TIDES stop visits to daily boardings and alightings per route and stop.

    Follows ridership_from_tides.py's defaults. Stop visits join trips_performed on
    service_date + trip_id_performed (dates compared parsed, since the two exports
    may format them differently). Canceled trips, trips whose trip_type is not In
    service, Skipped visits and exact duplicate visits are left out. The two doors'
    counts are summed, a blank door counting 0 beside a filled one. A performed trip
    with any visit whose counts are missing (schedule_relationship Missing, every
    boarding or every alighting column blank, or text that is not a number) is left
    out as unobserved. The TIDES_DAYS_OF_WEEK / TIDES_START_DATE / TIDES_END_DATE /
    TIDES_EXCLUDE_DATES filters then apply, and each route x stop total is divided
    by the number of service dates with any visit left (before ROUTE_FILTER_LIST),
    so the values are average daily boardings and alightings.

    Args:
        stop_visits_path: TIDES stop_visits.csv.
        trips_performed_path: TIDES trips_performed.csv.

    Returns:
        route_id and stop_id (text; blank -> None), avg_daily_boardings and
        avg_daily_alightings, one row per route_id x stop_id.

    Raises:
        FileNotFoundError: A TIDES file does not exist.
        ValueError: A required column is missing, a setting cannot be read, or no
            stop visit is left after the filters.
    """
    weekdays = _tides_weekday_numbers(TIDES_DAYS_OF_WEEK)
    start = _parse_setting_date(TIDES_START_DATE, "TIDES_START_DATE")
    end = _parse_setting_date(TIDES_END_DATE, "TIDES_END_DATE")
    excluded = [_parse_setting_date(d, "TIDES_EXCLUDE_DATES") for d in TIDES_EXCLUDE_DATES]

    tables: dict[str, pd.DataFrame] = {}
    for name, path in (
        ("stop_visits", stop_visits_path),
        ("trips_performed", trips_performed_path),
    ):
        if not os.path.isfile(path):
            raise FileNotFoundError(f"TIDES {name} file not found: {path}")
        # Only empty cells are blank, so text such as "n/a" in a count column reads
        # as a missing count rather than an unused door.
        tables[name] = pd.read_csv(
            path, dtype=str, keep_default_na=False, na_values=[""], low_memory=False
        )
    visits, trips = tables["stop_visits"], tables["trips_performed"]
    keys = ["service_date", "trip_id_performed"]
    for name, df, required in (
        ("stop_visits", visits, [*keys, "stop_id"]),
        ("trips_performed", trips, [*keys, "route_id"]),
    ):
        missing_cols = [c for c in required if c not in df.columns]
        if missing_cols:
            raise ValueError(f"TIDES {name} has no {', '.join(missing_cols)} column(s).")
    boarding_cols = [c for c in ("boarding_1", "boarding_2") if c in visits.columns]
    alighting_cols = [c for c in ("alighting_1", "alighting_2") if c in visits.columns]
    if not boarding_cols:
        raise ValueError("TIDES stop_visits has no boarding_1 or boarding_2 column.")
    if not alighting_cols:
        logging.warning("TIDES stop_visits has no alighting_1 / alighting_2; alightings are 0.")

    n_duplicate = int(visits.duplicated().sum())
    if n_duplicate:
        logging.warning("Removed %d exact duplicate TIDES stop visit(s).", n_duplicate)
        visits = visits.drop_duplicates()

    visits = visits.assign(service_date=_parse_tides_dates(visits["service_date"]))
    trips = trips.assign(service_date=_parse_tides_dates(trips["service_date"]))
    bad_dates = visits["service_date"].isna()
    if bad_dates.any():
        logging.warning(
            "%d TIDES stop visit(s) have an unreadable service_date; they are left out.",
            int(bad_dates.sum()),
        )
        visits = visits.loc[~bad_dates]
    trips = trips.loc[trips["service_date"].notna()].drop_duplicates(keys)
    unmatched = ~pd.MultiIndex.from_frame(visits[keys]).isin(pd.MultiIndex.from_frame(trips[keys]))
    if unmatched.any():
        logging.warning(
            "%d TIDES stop visit(s) have no trips_performed row with the same service_date "
            "and trip_id_performed; they are left out.",
            int(unmatched.sum()),
        )
    canceled = _tides_status(trips, "schedule_relationship", "scheduled").isin(
        ["canceled", "cancelled"]
    )
    revenue = _tides_status(trips, "trip_type", "in service") == "in service"
    trips = trips.loc[revenue & ~canceled, [*keys, "route_id"]]
    n_matched = int((~unmatched).sum())
    df = visits.drop(columns="route_id", errors="ignore").merge(trips, on=keys, how="inner")
    if len(df) < n_matched:
        logging.info(
            "Left out %d TIDES stop visit(s) on canceled or non-revenue trips.",
            n_matched - len(df),
        )

    dates = df["service_date"]
    keep = pd.Series(True, index=df.index)
    if weekdays:
        keep &= dates.dt.dayofweek.isin(sorted(weekdays))
    if start is not None:
        keep &= dates >= start
    if end is not None:
        keep &= dates <= end
    if excluded:
        keep &= ~dates.isin(excluded)
    df = df.loc[keep]

    skipped = _tides_status(df, "schedule_relationship", "scheduled") == "skipped"
    if skipped.any():
        logging.info("Left out %d Skipped TIDES stop visit(s).", int(skipped.sum()))
        df = df.loc[~skipped]

    missing = _tides_status(df, "schedule_relationship", "scheduled") == "missing"
    counts: dict[str, pd.Series] = {}
    for target, cols in (("boardings", boarding_cols), ("alightings", alighting_cols)):
        total = pd.Series(0.0, index=df.index)
        all_blank = pd.Series(bool(cols), index=df.index)
        for col in cols:
            text = df[col].fillna("").astype(str).str.strip()
            blank = text == ""
            numbers = pd.to_numeric(text.where(~blank), errors="coerce").astype("float64")
            missing |= ~blank & numbers.isna()  # text that is not a number
            all_blank &= blank
            total += numbers.fillna(0.0)
        missing |= all_blank
        counts[target] = total
    df = df.assign(**counts)

    trip_key = df["service_date"].astype(str) + "|" + df["trip_id_performed"].astype(str)
    bad_trips = trip_key[missing].unique()
    if len(bad_trips):
        drop = trip_key.isin(bad_trips)
        logging.warning(
            "Left out %d TIDES trip(s) (%d stop visits) with missing APC counts as unobserved.",
            len(bad_trips),
            int(drop.sum()),
        )
        df = df.loc[~drop]
    if df.empty:
        raise ValueError(
            "No TIDES stop visits are left; check the TIDES paths, TIDES_DAYS_OF_WEEK, "
            "TIDES_START_DATE / TIDES_END_DATE and TIDES_EXCLUDE_DATES."
        )

    n_days = int(df["service_date"].nunique())
    logging.info(
        "TIDES ridership averaged over %d service date(s), %s to %s.",
        n_days,
        df["service_date"].min().date(),
        df["service_date"].max().date(),
    )
    df = df.assign(route_id=df["route_id"].map(_clean_id), stop_id=df["stop_id"].map(_clean_id))
    out = df.groupby(["route_id", "stop_id"], dropna=False, as_index=False)[
        ["boardings", "alightings"]
    ].sum()
    out["avg_daily_boardings"] = out["boardings"] / n_days
    out["avg_daily_alightings"] = out["alightings"] / n_days
    return out[["route_id", "stop_id", "avg_daily_boardings", "avg_daily_alightings"]]


# =============================================================================
# CORE STEPS
# =============================================================================


def load_shapefile(path: str, member: Optional[str] = None) -> gpd.GeoDataFrame:
    """Load a shapefile given a direct ``.shp`` path or a ``.zip`` archive.

    Args:
        path: Path to a ``.shp`` file, or to a ``.zip`` archive containing
            one. A zipped shapefile is opened directly via GDAL's ``zip://``
            virtual filesystem, so the archive is never extracted to disk.
        member: For a ``.zip`` containing more than one ``.shp``, the name
            of the one to load (matched case-insensitively against its
            base filename, e.g. ``"Hospitals.shp"``). Ignored when *path*
            is a direct ``.shp`` file. Required when the archive contains
            more than one shapefile. macOS metadata entries (anything under
            ``__MACOSX/`` and ``._*`` files) are not counted as shapefiles.

    Returns:
        The loaded :class:`geopandas.GeoDataFrame`.

    Raises:
        OSError: *path* does not exist.
        ValueError: *path* is neither a ``.shp`` nor a ``.zip`` file; the
            zip is unreadable/corrupt; the zip contains no shapefile; the
            zip contains more than one shapefile and *member* was not
            supplied; or *member* does not match any shapefile in the zip.
    """
    if not os.path.exists(path):
        raise OSError(f"The path '{path}' does not exist.")

    lower_path = path.lower()
    if lower_path.endswith(".shp"):
        logging.info("Reading %s", path)
        return gpd.read_file(path)

    if not lower_path.endswith(".zip"):
        raise ValueError(f"'{path}' is neither a .shp nor a .zip file.")

    try:
        with zipfile.ZipFile(path) as archive:
            # Zips made with macOS Finder add __MACOSX/._<name>.shp metadata
            # files next to the real ones; they are not shapefiles.
            shp_members = [
                name
                for name in archive.namelist()
                if name.lower().endswith(".shp")
                and not name.startswith("__MACOSX/")
                and not os.path.basename(name).startswith("._")
            ]
    except zipfile.BadZipFile as exc:
        raise ValueError(f"'{path}' is not a valid zip archive.") from exc

    if not shp_members:
        raise ValueError(f"No .shp file found inside '{path}'.")

    if member is not None:
        matches = [name for name in shp_members if os.path.basename(name).lower() == member.lower()]
        if not matches:
            raise ValueError(f"'{member}' not found inside '{path}'. Available: {shp_members}")
        chosen = matches[0]
    elif len(shp_members) == 1:
        chosen = shp_members[0]
    else:
        raise ValueError(
            f"'{path}' contains {len(shp_members)} shapefiles; pass `member=` to "
            f"choose one of: {shp_members}"
        )

    source = f"zip://{path}!{chosen}"
    logging.info("Reading %s", source)
    return gpd.read_file(source)


def load_bus_stops(source: Optional[Path] = None) -> tuple[gpd.GeoDataFrame, str]:
    """Load bus stop points as a GeoDataFrame and return (gdf, key_field).

    GTFS ID columns are read as text, so leading zeros survive and a blank
    code cannot turn the others into floats ("123.0"). The GTFS key is
    gtfs_key_field(): GTFS_KEY_FIELD, or TIDES_GTFS_KEY_FIELD for TIDES.
    """
    source = BUS_STOPS_INPUT if source is None else source
    if is_gtfs_input(source):
        stops_table = resolve_stops_table(source)
        key = gtfs_key_field()

        def _read(source: Path | IO[bytes]) -> pd.DataFrame:
            return pd.read_csv(
                source,
                dtype={key: str, GTFS_SECONDARY_ID_FIELD: str},
                keep_default_na=False,
                na_values=[""],
            )

        if is_gtfs_txt(source):
            df = _read(stops_table)
        else:
            with open_gtfs_file(source, "stops.txt") as handle:
                df = _read(handle)
        _require_columns(
            df,
            list(
                dict.fromkeys(
                    [key, GTFS_SECONDARY_ID_FIELD, "stop_name", GTFS_LON_FIELD, GTFS_LAT_FIELD]
                )
            ),
            context=f"GTFS stops file {stops_table}",
        )

        gdf = gpd.GeoDataFrame(
            df,
            geometry=gpd.points_from_xy(df[GTFS_LON_FIELD], df[GTFS_LAT_FIELD]),
            crs="EPSG:4326",
        )
        logging.info("Loaded GTFS stops.txt with %d records.", len(gdf))
        return gdf, key

    gdf = (
        load_shapefile(str(source))
        if str(source).lower().endswith(".zip")
        else gpd.read_file(source)
    )
    _require_columns(
        gdf,
        [SHAPE_KEY_FIELD, SHAPE_SECONDARY_ID_FIELD],
        context=f"stop layer {source}",
    )
    logging.info("Loaded stop layer with %d features: %s", len(gdf), source)
    return gdf, SHAPE_KEY_FIELD


def spatial_join_to_polygons(
    stops: gpd.GeoDataFrame,
) -> tuple[gpd.GeoDataFrame, Optional[gpd.GeoDataFrame]]:
    """Optionally spatial-join stops to polygons; returns (stops_joined, polygons_or_none).

    Adds OUT_ON_EDGE (1/0) flagging stops that lie on a polygon boundary but
    inside no polygon, so the reconciliation can report them separately.
    """
    if not POLYGON_LAYER:
        logging.info("POLYGON_LAYER is None; skipping spatial join.")
        return stops, None

    polygons = (
        load_shapefile(str(POLYGON_LAYER))
        if str(POLYGON_LAYER).lower().endswith(".zip")
        else gpd.read_file(POLYGON_LAYER)
    )
    _require_columns(polygons, [POLYGON_JOIN_FIELD], context=f"polygon layer {POLYGON_LAYER}")
    _require_unique_polygon_ids(polygons)

    keep = list(dict.fromkeys(POLYGON_FIELDS_TO_KEEP + [POLYGON_JOIN_FIELD]))
    keep = [c for c in keep if c in polygons.columns]
    polygons = polygons[keep + ["geometry"]].copy()

    stops, polygons = _to_common_crs(stops, polygons)

    # "within" = point must lie inside polygon. Use "intersects" if you want boundary hits.
    # Stops exactly on a boundary therefore get no polygon; they are flagged in
    # OUT_ON_EDGE and reported as matched_on_polygon_boundary in the reconciliation.
    joined = gpd.sjoin(stops, polygons, how="left", predicate="within")
    not_within = stops.loc[joined.index[joined["index_right"].isna()].unique()]
    on_edge = gpd.sjoin(not_within, polygons, how="inner", predicate="touches").index
    joined[OUT_ON_EDGE] = joined.index.isin(on_edge).astype(int)
    joined = joined.drop(
        columns=[c for c in joined.columns if c.startswith("index_")], errors="ignore"
    )

    logging.info("Spatial join complete. Stops rows: %d.", len(joined))
    return joined, polygons


def find_value_issues(df: pd.DataFrame) -> pd.DataFrame:
    """List blank, malformed, and negative boardings/alightings cells in *df*.

    Returns:
        One row per affected cell: excel_row (sheet row, header on row 1),
        STOP_ID, ROUTE_NAME, field, issue ("blank" / "malformed" /
        "negative"), original_value as read, and value_used (0 for blank or
        malformed, the value itself for negative).
    """
    columns = [
        "excel_row",
        EXCEL_STOP_ID_FIELD,
        EXCEL_ROUTE_FIELD,
        "field",
        "issue",
        "original_value",
        "value_used",
    ]
    parts: list[pd.DataFrame] = []
    for col in (EXCEL_BOARD_FIELD, EXCEL_ALIGHT_FIELD):
        original = df[col]
        values = pd.to_numeric(original, errors="coerce")
        blank = original.isna()
        checks = {"blank": blank, "malformed": values.isna() & ~blank, "negative": values < 0}
        for issue, mask in checks.items():
            if not mask.any():
                continue
            parts.append(
                pd.DataFrame(
                    {
                        "excel_row": mask[mask].index + 2,
                        EXCEL_STOP_ID_FIELD: df.loc[mask, EXCEL_STOP_ID_FIELD].to_numpy(),
                        EXCEL_ROUTE_FIELD: df.loc[mask, EXCEL_ROUTE_FIELD].to_numpy(),
                        "field": col,
                        "issue": issue,
                        "original_value": original[mask].to_numpy(),
                        "value_used": values[mask].fillna(0.0).to_numpy(),
                    }
                )
            )
    if not parts:
        return pd.DataFrame(columns=columns)
    return pd.concat(parts, ignore_index=True)[columns].sort_values(
        ["excel_row", "field"], kind="stable", ignore_index=True
    )


def read_and_filter_excel(source: Optional[Path] = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Read ridership data from Excel and optionally filter by routes; adds TOTAL.

    STOP_ID and ROUTE_NAME are read as text (only blank cells count as
    missing) and normalized with _clean_id, so "00123" keeps its zeros and a
    numeric route 798 matches "798". Rows with a blank STOP_ID are kept (as
    NaN) so the reconciliation can account for them.

    With RIDERSHIP_SOURCE = "ridership_by_route_and_stop", the
    ROUTE_AND_STOP_BOARD_FIELD / ROUTE_AND_STOP_ALIGHT_FIELD columns are read
    and renamed to EXCEL_BOARD_FIELD / EXCEL_ALIGHT_FIELD (its one row per
    direction and time period is summed later, per stop).

    Boardings/alightings are checked with find_value_issues after the route
    filter. Malformed and blank values raise or count as 0 per
    MALFORMED_VALUE_POLICY / BLANK_VALUE_POLICY; negative values are kept. Each
    kind is logged with its count and sum. TOTAL is computed afterwards, so it
    always equals boardings + alightings.

    Returns:
        (ridership rows, value issues from find_value_issues).

    Raises:
        ValueError: A policy is invalid, or values its "error" policy covers
            are present.
    """
    source = EXCEL_FILE if source is None else source
    df = pd.read_excel(
        source,
        dtype={EXCEL_STOP_ID_FIELD: str, EXCEL_ROUTE_FIELD: str},
        keep_default_na=False,
        na_values=[""],
    )

    if RIDERSHIP_SOURCE == "ridership_by_route_and_stop":
        source_board, source_alight = ROUTE_AND_STOP_BOARD_FIELD, ROUTE_AND_STOP_ALIGHT_FIELD
    else:
        source_board, source_alight = EXCEL_BOARD_FIELD, EXCEL_ALIGHT_FIELD
    renamed = {source_board: EXCEL_BOARD_FIELD, source_alight: EXCEL_ALIGHT_FIELD}
    missing = [
        c
        for c in (EXCEL_STOP_ID_FIELD, EXCEL_ROUTE_FIELD, source_board, source_alight)
        if c not in df.columns
    ]
    if missing:
        layouts = {
            "stop_usage": (EXCEL_BOARD_FIELD, EXCEL_ALIGHT_FIELD),
            "ridership_by_route_and_stop": (
                ROUTE_AND_STOP_BOARD_FIELD,
                ROUTE_AND_STOP_ALIGHT_FIELD,
            ),
        }
        hint = ""
        for other, cols in layouts.items():
            if other != RIDERSHIP_SOURCE and set(cols) <= set(df.columns):
                hint = (
                    f" It has {cols[0]} / {cols[1]}, so it looks like the other export: "
                    f"set RIDERSHIP_SOURCE = {other!r}."
                )
        raise ValueError(
            f"Missing required columns in Excel ridership file {source}: {missing} "
            f"(RIDERSHIP_SOURCE = {RIDERSHIP_SOURCE!r}).{hint}"
        )
    df = df.rename(columns=renamed)
    df[EXCEL_STOP_ID_FIELD] = _safe_to_str(df[EXCEL_STOP_ID_FIELD])
    df[EXCEL_ROUTE_FIELD] = _safe_to_str(df[EXCEL_ROUTE_FIELD])

    df = _filter_routes(df)

    issues = find_value_issues(df)
    # Report the issues under the column names in the workbook.
    issues["field"] = issues["field"].replace({v: k for k, v in renamed.items()})
    for issue, policy, setting in (
        ("malformed", MALFORMED_VALUE_POLICY, "MALFORMED_VALUE_POLICY"),
        ("blank", BLANK_VALUE_POLICY, "BLANK_VALUE_POLICY"),
    ):
        if policy not in ("error", "zero"):
            raise ValueError(f"{setting} must be 'error' or 'zero', got {policy!r}.")
        found = issues[issues["issue"] == issue]
        if policy == "error" and not found.empty:
            sample = found.head(10)[["excel_row", "field", "original_value"]].to_dict("records")
            raise ValueError(
                f"{len(found)} {issue} boardings/alightings value(s) in {source}, e.g. "
                f"{sample}. Fix them, or set {setting} = 'zero' to count them as 0 (they are "
                "then listed in ridership_value_issues.csv)."
            )
    for (field, issue), grp in issues.groupby(["field", "issue"]):
        logging.warning(
            "%s: %d %s value(s); sum of values used = %.1f (see ridership_value_issues.csv).",
            field,
            len(grp),
            issue,
            float(grp["value_used"].sum()),
        )

    for col in (EXCEL_BOARD_FIELD, EXCEL_ALIGHT_FIELD):
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
    df["TOTAL"] = df[EXCEL_BOARD_FIELD] + df[EXCEL_ALIGHT_FIELD]

    _warn_blank_stop_ids(df)
    return df, issues


def _filter_routes(df: pd.DataFrame) -> pd.DataFrame:
    """Keep only the ROUTE_FILTER_LIST routes (compared as cleaned text); empty keeps all."""
    if not ROUTE_FILTER_LIST:
        logging.info("No route filter applied.")
        return df
    before = len(df)
    wanted = {_clean_id(r) for r in ROUTE_FILTER_LIST}
    df = df[df[EXCEL_ROUTE_FIELD].isin(wanted)].copy()
    logging.info("Route filter applied. Records: %d -> %d", before, len(df))
    return df


def _warn_blank_stop_ids(df: pd.DataFrame) -> None:
    """Log the rows with a blank stop ID, which the reconciliation reports."""
    blank_ids = df[EXCEL_STOP_ID_FIELD].isna()
    if blank_ids.any():
        logging.warning(
            "%d ridership row(s) have a blank %s (boardings %.1f); they are listed in "
            "unmatched_ridership.csv and counted in the reconciliation.",
            int(blank_ids.sum()),
            EXCEL_STOP_ID_FIELD,
            float(df.loc[blank_ids, EXCEL_BOARD_FIELD].sum()),
        )


def read_and_filter_tides() -> pd.DataFrame:
    """TIDES counterpart of read_and_filter_excel: one row per route_id x stop_id.

    The average daily values from load_tides_ridership are renamed to the
    EXCEL_*_FIELD columns (route_id -> EXCEL_ROUTE_FIELD, stop_id ->
    EXCEL_STOP_ID_FIELD), filtered by ROUTE_FILTER_LIST (route_id values), and
    given TOTAL, so the rest of the pipeline treats them like workbook rows.
    """
    df = load_tides_ridership(TIDES_STOP_VISITS_PATH, TIDES_TRIPS_PERFORMED_PATH).rename(
        columns={
            "route_id": EXCEL_ROUTE_FIELD,
            "stop_id": EXCEL_STOP_ID_FIELD,
            "avg_daily_boardings": EXCEL_BOARD_FIELD,
            "avg_daily_alightings": EXCEL_ALIGHT_FIELD,
        }
    )
    df[EXCEL_STOP_ID_FIELD] = _safe_to_str(df[EXCEL_STOP_ID_FIELD])
    df[EXCEL_ROUTE_FIELD] = _safe_to_str(df[EXCEL_ROUTE_FIELD])
    df = _filter_routes(df)
    df["TOTAL"] = df[EXCEL_BOARD_FIELD] + df[EXCEL_ALIGHT_FIELD]
    _warn_blank_stop_ids(df)
    return df.reset_index(drop=True)


def read_and_filter_ridership() -> tuple[pd.DataFrame, Optional[pd.DataFrame]]:
    """Read ridership from RIDERSHIP_SOURCE.

    Returns:
        (ridership rows, value issues). The issues frame is None for TIDES,
        whose count problems are handled (and logged) by load_tides_ridership.
    """
    if RIDERSHIP_SOURCE == "tides":
        return read_and_filter_tides(), None
    return read_and_filter_excel()


def aggregate_excel_per_stop(df_excel: pd.DataFrame) -> pd.DataFrame:
    """Collapse Excel ridership rows to one row per STOP_ID."""
    return df_excel.groupby(EXCEL_STOP_ID_FIELD, as_index=False).agg(
        {
            EXCEL_BOARD_FIELD: "sum",
            EXCEL_ALIGHT_FIELD: "sum",
            "TOTAL": "sum",
        }
    )


def merge_ridership(
    stops: gpd.GeoDataFrame,
    df_excel: pd.DataFrame,
    stops_key_field: str,
) -> gpd.GeoDataFrame:
    """Inner-join per-stop ridership to stops on STOP_ID vs the chosen stop key field.

    *df_excel* must have one row per STOP_ID (aggregate_excel_per_stop). A
    stop with ridership that matches more than one row — its key is on several
    points, or it is inside overlapping polygons — is handled per
    DUPLICATE_STOP_POLICY: "error" raises and lists the keys; "split" divides
    its ridership evenly across those rows so totals are preserved. Duplicated
    keys without ridership never match, so they do not matter.
    """
    if stops_key_field not in stops.columns:
        raise ValueError(f"Stop key field '{stops_key_field}' not found in stops layer.")
    if DUPLICATE_STOP_POLICY not in ("error", "split"):
        raise ValueError(
            f"DUPLICATE_STOP_POLICY must be 'error' or 'split', got {DUPLICATE_STOP_POLICY!r}."
        )

    stops_copy = stops.copy()
    stops_copy[stops_key_field] = _safe_to_str(stops_copy[stops_key_field])

    out = stops_copy.merge(
        df_excel[df_excel[EXCEL_STOP_ID_FIELD].notna()],
        left_on=stops_key_field,
        right_on=EXCEL_STOP_ID_FIELD,
        how="inner",
        validate="many_to_one",
    )

    rows_per_stop = out[stops_key_field].map(out[stops_key_field].value_counts())
    dup_keys = sorted(out.loc[rows_per_stop > 1, stops_key_field].unique())
    if dup_keys:
        if DUPLICATE_STOP_POLICY == "error":
            raise ValueError(
                f"{len(dup_keys)} stop(s) with ridership match more than one row (the key is "
                "on several points in the stop layer, or the stop is inside overlapping "
                f"polygons): {dup_keys[:10]}. Fix the inputs, or set DUPLICATE_STOP_POLICY = "
                "'split' to divide each such stop's ridership evenly across its rows."
            )
        for col in (EXCEL_BOARD_FIELD, EXCEL_ALIGHT_FIELD, "TOTAL"):
            out[col] = out[col] / rows_per_stop
        logging.warning(
            "DUPLICATE_STOP_POLICY = 'split': ridership for %d stop(s) divided evenly across "
            "their matching rows: %s",
            len(dup_keys),
            dup_keys[:10],
        )

    logging.info("Matched stops after join: %d", len(out))
    return gpd.GeoDataFrame(out, geometry="geometry", crs=stops.crs)


def add_output_ridership_fields(stops_joined: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Create standardized output fields (XBOARD/XALIGHT/XTOTAL)."""
    out = stops_joined.copy()
    out[OUT_BOARD] = out[EXCEL_BOARD_FIELD].astype(float)
    out[OUT_ALIGHT] = out[EXCEL_ALIGHT_FIELD].astype(float)
    out[OUT_TOTAL] = out["TOTAL"].astype(float)
    return out


def aggregate_by_polygon(
    matched_stops: gpd.GeoDataFrame,
    polygons: gpd.GeoDataFrame,
) -> gpd.GeoDataFrame:
    """Aggregate stop ridership by POLYGON_JOIN_FIELD and join to polygons.

    Raises:
        ValueError: The join field is missing from *matched_stops*, or it
            repeats across polygon features (see _require_unique_polygon_ids).
    """
    if POLYGON_JOIN_FIELD not in matched_stops.columns:
        raise ValueError(
            f"Matched stops missing polygon join field '{POLYGON_JOIN_FIELD}'. "
            "Confirm the spatial join ran and that field was kept."
        )
    _require_unique_polygon_ids(polygons)

    df_agg = matched_stops.groupby(POLYGON_JOIN_FIELD, as_index=False).agg(
        {EXCEL_BOARD_FIELD: "sum", EXCEL_ALIGHT_FIELD: "sum", "TOTAL": "sum"}
    )
    df_agg = df_agg.rename(
        columns={
            EXCEL_BOARD_FIELD: "XBOARD_SUM",
            EXCEL_ALIGHT_FIELD: "XALITE_SUM",
            "TOTAL": "TOTAL_SUM",
        }
    )

    polygons_out = polygons.merge(df_agg, on=POLYGON_JOIN_FIELD, how="left")
    for c in ["XBOARD_SUM", "XALITE_SUM", "TOTAL_SUM"]:
        polygons_out[c] = polygons_out[c].fillna(0.0)

    logging.info("Polygon aggregation complete. Polygons: %d", len(polygons_out))
    return gpd.GeoDataFrame(polygons_out, geometry="geometry", crs=polygons.crs)


def build_reconciliation(
    df_excel: pd.DataFrame,
    matched: gpd.GeoDataFrame,
    stops_key_field: str,
    polygons_joined: bool,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Account for all filtered ridership and list the rows that matched no stop.

    Args:
        df_excel: Filtered row-level ridership from read_and_filter_excel.
        matched: merge_ridership output over all of *df_excel*.
        stops_key_field: Stop key the ridership was matched on.
        polygons_joined: Whether the polygon spatial join ran.

    Returns:
        (reconciliation, unmatched_rows). reconciliation has one row per
        category with boardings/alightings/TOTAL sums: matched_to_stops
        (split into matched_in_polygon / matched_on_polygon_boundary /
        matched_outside_polygons when polygons were joined), no_stop_match,
        blank_stop_id, and grand_total (the filtered input). A last row,
        of_which_negative_values, sums only the negative boardings and
        alightings already included above; it is not a separate category.
        unmatched_rows holds the input rows behind no_stop_match and
        blank_stop_id, with a 'reason' column.
    """
    metrics = [EXCEL_BOARD_FIELD, EXCEL_ALIGHT_FIELD, "TOTAL"]
    stop_ids = df_excel[EXCEL_STOP_ID_FIELD]
    blank = stop_ids.isna()
    no_match = ~blank & ~stop_ids.isin(set(matched[stops_key_field]))

    rows = [{"category": "matched_to_stops", **matched[metrics].sum().to_dict()}]
    if polygons_joined:
        in_polygon = matched[POLYGON_JOIN_FIELD].notna()
        on_edge = ~in_polygon & (matched[OUT_ON_EDGE] == 1)
        for category, mask in (
            ("matched_in_polygon", in_polygon),
            ("matched_on_polygon_boundary", on_edge),
            ("matched_outside_polygons", ~in_polygon & ~on_edge),
        ):
            rows.append({"category": category, **matched.loc[mask, metrics].sum().to_dict()})
    rows.append({"category": "no_stop_match", **df_excel.loc[no_match, metrics].sum().to_dict()})
    rows.append({"category": "blank_stop_id", **df_excel.loc[blank, metrics].sum().to_dict()})
    rows.append({"category": "grand_total", **df_excel[metrics].sum().to_dict()})
    negative_board = float(df_excel[EXCEL_BOARD_FIELD].clip(upper=0).sum())
    negative_alight = float(df_excel[EXCEL_ALIGHT_FIELD].clip(upper=0).sum())
    rows.append(
        {
            "category": "of_which_negative_values",
            EXCEL_BOARD_FIELD: negative_board,
            EXCEL_ALIGHT_FIELD: negative_alight,
            "TOTAL": negative_board + negative_alight,
        }
    )
    reconciliation = pd.DataFrame(rows, columns=["category", *metrics])

    parts = reconciliation.set_index("category").loc[
        ["matched_to_stops", "no_stop_match", "blank_stop_id"], metrics
    ]
    gap = (parts.sum() - df_excel[metrics].sum()).abs().max()
    if gap > 1e-6:
        logging.warning("Reconciliation categories differ from grand_total by %.6f.", gap)

    unmatched = df_excel[blank | no_match].copy()
    unmatched["reason"] = blank[blank | no_match].map(
        {True: "blank_stop_id", False: "no_stop_match"}
    )
    return reconciliation, unmatched


def write_reconciliation(
    run_dir: Path,
    df_excel: pd.DataFrame,
    matched: gpd.GeoDataFrame,
    stops_key_field: str,
    polygons_joined: bool,
) -> None:
    """Write ridership_reconciliation.csv and unmatched_ridership.csv, and log the totals."""
    reconciliation, unmatched = build_reconciliation(
        df_excel, matched, stops_key_field, polygons_joined
    )
    _write_csv(reconciliation, run_dir / "ridership_reconciliation.csv")
    _write_csv(unmatched, run_dir / "unmatched_ridership.csv")
    for _, row in reconciliation.iterrows():
        logging.info(
            "Reconciliation | %-27s boardings=%.1f alightings=%.1f total=%.1f",
            row["category"],
            row[EXCEL_BOARD_FIELD],
            row[EXCEL_ALIGHT_FIELD],
            row["TOTAL"],
        )
    if not unmatched.empty:
        logging.warning(
            "%d ridership row(s) matched no stop; see unmatched_ridership.csv.", len(unmatched)
        )


# =============================================================================
# PIPELINES
# =============================================================================


def validate_periods() -> None:
    """Check period labels and paths before creating a run directory."""
    if len(PERIOD_INPUTS) < 2:
        raise ValueError("Supply at least two PERIOD_INPUTS in chronological order.")
    # Reserved for the first-to-last change and percent change columns.
    labels: set[str] = {"change", "pct_change"}
    for label, stops_path, workbook in PERIOD_INPUTS:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", label) or label.casefold() in labels:
            raise ValueError(f"Invalid or duplicate period label: {label!r}")
        labels.add(label.casefold())
        for path in (stops_path, workbook):
            if not Path(path).exists():
                raise FileNotFoundError(path)
    if not math.isfinite(MOVE_THRESHOLD_FT) or MOVE_THRESHOLD_FT < 0:
        raise ValueError("MOVE_THRESHOLD_FT must be finite and nonnegative.")


def period_inventory(stops: gpd.GeoDataFrame, key: str) -> pd.DataFrame:
    """Return one WGS84 point per comparable stop key, without polygon splits."""
    geo = stops.to_crs(4326)
    geo = geo.loc[_safe_to_str(geo[key]).notna()].copy()
    valid = geo.geometry.notna() & ~geo.geometry.is_empty
    if not geo.loc[valid].geom_type.eq("Point").all():
        raise ValueError("Comparison stop layers must contain point geometries.")
    names = geo.get("stop_name", pd.Series(pd.NA, index=geo.index))
    points = geo.geometry.where(valid)
    locations = pd.DataFrame(
        {
            "stop_key": _safe_to_str(geo[key]),
            "stop_name": names,
            "longitude": points.x,
            "latitude": points.y,
        }
    )
    if (
        valid
        & locations.longitude.notna()
        & locations.latitude.notna()
        & ~(locations.longitude.between(-180, 180) & locations.latitude.between(-90, 90))
    ).any():
        raise ValueError("Comparison stop layer has unusable coordinates.")
    locations = locations.drop_duplicates(["stop_key", "longitude", "latitude"])
    ambiguous = locations.loc[locations.stop_key.duplicated(False), "stop_key"]
    if not ambiguous.empty:
        raise ValueError(
            f"Multiple locations for the same stop key: {ambiguous.unique()[:10]}. "
            "Choose a unique key or resolve those points before comparison."
        )
    return locations.set_index("stop_key")


def comparison_table(
    counts: list[pd.DataFrame], inventories: list[pd.DataFrame], by_route: bool
) -> pd.DataFrame:
    """Pivot period counts, retaining presence, comparable changes and location history."""
    from pyproj import Geod

    geod = Geod(ellps="WGS84")
    labels = [entry[0] for entry in PERIOD_INPUTS]
    index = counts[0].index
    for frame in counts[1:]:
        index = index.union(frame.index)
    if not by_route:
        for inventory in inventories:
            index = index.union(inventory.index)
    result = pd.DataFrame(index=index.sort_values()).reset_index()
    keys = result["stop_key"]
    result["longitude"] = float("nan")
    result["latitude"] = float("nan")
    result["location_period"] = pd.Series(pd.NA, index=result.index, dtype="string")
    result["stop_name"] = pd.Series(pd.NA, index=result.index, dtype="string")
    result["max_move_ft"] = float("nan")
    for label, count, inventory in zip(labels, counts, inventories):
        aligned = count.reindex(
            pd.MultiIndex.from_frame(result[["route", "stop_key"]]) if by_route else pd.Index(keys)
        )
        in_feed = keys.isin(inventory.index)
        present = aligned["boardings"].notna().to_numpy()
        result[f"in_feed_{label}"] = in_feed
        result[f"in_workbook_{label}"] = present
        for metric in ("boardings", "alightings", "total"):
            result[f"{metric}_{label}"] = aligned[metric].to_numpy()
        lon = keys.map(inventory["longitude"])
        lat = keys.map(inventory["latitude"])
        located = lon.notna() & lat.notna()
        compare = located & result["longitude"].notna()
        if compare.any():
            _, _, distance = geod.inv(
                result.loc[compare, "longitude"].to_numpy(),
                result.loc[compare, "latitude"].to_numpy(),
                lon[compare].to_numpy(),
                lat[compare].to_numpy(),
            )
            feet = pd.Series(distance / 0.3048, index=result.index[compare])
            result.loc[compare, "max_move_ft"] = pd.concat(
                [result.loc[compare, "max_move_ft"], feet], axis=1
            ).max(axis=1)
        result.loc[located, "longitude"] = lon[located]
        result.loc[located, "latitude"] = lat[located]
        result.loc[located, "location_period"] = label
        result["stop_name"] = keys.map(inventory["stop_name"]).combine_first(result["stop_name"])
    result["moved"] = (
        result.max_move_ft.gt(MOVE_THRESHOLD_FT).astype("boolean").where(result.max_move_ft.notna())
    )
    first, last = labels[0], labels[-1]
    comparable = result[f"in_feed_{first}"] & result[f"in_feed_{last}"]
    for metric in ("boardings", "alightings", "total"):
        before = result[f"{metric}_{first}"]
        change = (result[f"{metric}_{last}"] - before).where(comparable)
        result[f"{metric}_change"] = change
        # A zero or negative base has no meaningful percent change.
        result[f"{metric}_pct_change"] = change / before.where(before > 0) * 100.0
    return result


def run_period_comparison(run_dir: Path) -> None:
    """Compare workbook totals by stop and optionally by route and stop."""
    inventories = []
    stop_counts = []
    route_counts = []
    metrics = {EXCEL_BOARD_FIELD: "boardings", EXCEL_ALIGHT_FIELD: "alightings", "TOTAL": "total"}
    for label, stops_path, workbook in PERIOD_INPUTS:
        period_dir = run_dir / "periods" / label
        period_dir.mkdir(parents=True)
        stops, key = load_bus_stops(Path(stops_path))
        inventory = period_inventory(stops, key)
        data, issues = read_and_filter_excel(Path(workbook))
        totals = aggregate_excel_per_stop(data)
        matched = merge_ridership(stops, totals, key)
        write_reconciliation(period_dir, data, matched, key, False)
        _write_csv(issues, period_dir / "ridership_value_issues.csv")
        inventories.append(inventory)
        stop_counts.append(
            totals.rename(columns={EXCEL_STOP_ID_FIELD: "stop_key", **metrics}).set_index(
                "stop_key"
            )
        )
        if SPLIT_BY_ROUTE:
            if data[EXCEL_ROUTE_FIELD].isna().any():
                logging.warning("%s: blank-route rows included only in stop totals.", label)
            route_counts.append(
                data.rename(
                    columns={EXCEL_STOP_ID_FIELD: "stop_key", EXCEL_ROUTE_FIELD: "route", **metrics}
                )
                .groupby(["route", "stop_key"])[list(metrics.values())]
                .sum()
            )
    for by_route, counts, stem in [
        (False, stop_counts, "stop_ridership_by_period"),
        (True, route_counts, "route_stop_ridership_by_period"),
    ]:
        if not counts:
            continue
        table = comparison_table(counts, inventories, by_route)
        _write_csv(table, run_dir / f"{stem}.csv")
        if WRITE_COMPARISON_GPKG:
            rows = table.dropna(subset=["longitude", "latitude"]).copy()
            if not rows.empty:
                layer = gpd.GeoDataFrame(
                    rows, geometry=gpd.points_from_xy(rows.longitude, rows.latitude), crs=4326
                )
                layer.to_file(run_dir / f"{stem}.gpkg", layer=stem, driver="GPKG")


def run_single(run_dir: Path) -> None:
    """Run the non-split pipeline (one output for all matched stops)."""
    stops, stops_key_field = load_bus_stops()
    stops_joined, polygons = spatial_join_to_polygons(stops)

    df_excel, value_issues = read_and_filter_ridership()
    if value_issues is not None:
        _write_csv(value_issues, run_dir / "ridership_value_issues.csv")
    df_excel_stop = aggregate_excel_per_stop(df_excel)

    _write_csv(df_excel_stop, run_dir / "agg_ridership_per_stop.csv")

    matched = merge_ridership(stops_joined, df_excel_stop, stops_key_field)
    matched = add_output_ridership_fields(matched)

    stops_out = output_path(run_dir, "bus_stops_matched")
    layer = "bus_stops_matched" if stops_out.suffix.lower() == ".gpkg" else None
    write_vector(matched, stops_out, layer=layer)
    logging.info("Wrote %s", stops_out)

    _write_csv(matched.drop(columns="geometry"), run_dir / "bus_stops_with_polygon.csv")
    write_reconciliation(run_dir, df_excel, matched, stops_key_field, polygons is not None)

    if polygons is not None:
        poly_out = aggregate_by_polygon(matched, polygons)

        poly_out_path = output_path(run_dir, "polygon_with_ridership")
        layer = "polygon_with_ridership" if poly_out_path.suffix.lower() == ".gpkg" else None
        write_vector(poly_out, poly_out_path, layer=layer)
        logging.info("Wrote %s", poly_out_path)

        _write_csv(poly_out.drop(columns="geometry"), run_dir / "agg_ridership_by_polygon.csv")


def run_split_by_route(run_dir: Path) -> None:
    """Run the split-by-route pipeline (one output per route)."""
    stops, stops_key_field = load_bus_stops()
    stops_joined, polygons = spatial_join_to_polygons(stops)

    df_excel, value_issues = read_and_filter_ridership()
    if value_issues is not None:
        _write_csv(value_issues, run_dir / "ridership_value_issues.csv")
    unique_routes = sorted(pd.unique(df_excel[EXCEL_ROUTE_FIELD].dropna()))
    logging.info("Found %d routes.", len(unique_routes))
    n_blank_route = int(df_excel[EXCEL_ROUTE_FIELD].isna().sum())
    if n_blank_route:
        logging.warning(
            "%d ridership row(s) have a blank %s; they get no per-route output but are "
            "included in the polygon totals and the reconciliation.",
            n_blank_route,
            EXCEL_ROUTE_FIELD,
        )

    for route in unique_routes:
        df_route = df_excel[df_excel[EXCEL_ROUTE_FIELD] == route].copy()
        if df_route.empty:
            continue

        df_route_stop = aggregate_excel_per_stop(df_route)

        matched = merge_ridership(stops_joined, df_route_stop, stops_key_field)
        if matched.empty:
            logging.warning("No matched stops for route %s; skipping.", route)
            continue

        matched = add_output_ridership_fields(matched)

        stops_out = output_path(run_dir, "bus_stops_matched", route=str(route))
        layer = f"bus_stops_matched_{route}" if stops_out.suffix.lower() == ".gpkg" else None
        write_vector(matched, stops_out, layer=layer)
        logging.info("Wrote %s", stops_out)

        _write_csv(
            matched.drop(columns="geometry"),
            run_dir / f"bus_stops_with_polygon_{route}.csv",
        )

    # Reconciliation and polygon totals cover ALL filtered Excel records (not per-route)
    df_all_stop = aggregate_excel_per_stop(df_excel)
    matched_all = merge_ridership(stops_joined, df_all_stop, stops_key_field)
    matched_all = add_output_ridership_fields(matched_all)
    write_reconciliation(run_dir, df_excel, matched_all, stops_key_field, polygons is not None)

    if polygons is not None:
        poly_out = aggregate_by_polygon(matched_all, polygons)
        poly_out_path = output_path(run_dir, "polygon_with_ridership")
        layer = "polygon_with_ridership" if poly_out_path.suffix.lower() == ".gpkg" else None
        write_vector(poly_out, poly_out_path, layer=layer)
        logging.info("Wrote %s", poly_out_path)

        _write_csv(poly_out.drop(columns="geometry"), run_dir / "agg_ridership_by_polygon.csv")


# =============================================================================
# PLOTTING
# =============================================================================


def normalize_route_name(name: object) -> str:
    """Uppercase/strip a route name so ridership rows match GTFS route_short_name."""
    if name is None or (isinstance(name, float) and math.isnan(name)):
        return ""
    return str(name).strip().upper()


def _read_gtfs_table(gtfs_dir: Path, filename: str, required_cols: list[str]) -> pd.DataFrame:
    """Read a GTFS table as strings; fail loud if the file or a column is missing.

    *gtfs_dir* is a GTFS feed folder or ``.zip``.
    """
    path = gtfs_dir / filename
    try:
        with open_gtfs_file(gtfs_dir, filename) as handle:
            df = pd.read_csv(handle, dtype=str)
    except FileNotFoundError:
        logging.error("Required GTFS file not found: %s", path)
        sys.exit(1)
    missing = [c for c in required_cols if c not in df.columns]
    if missing:
        logging.error("GTFS file '%s' is missing columns: %s", path, missing)
        sys.exit(1)
    return df


def _polyline_length(pl: pd.DataFrame) -> float:
    """Cumulative length of a polyline in coordinate units (lon/lat degrees)."""
    d = (pl["lon"].diff() ** 2 + pl["lat"].diff() ** 2) ** 0.5
    return float(d.sum())


def build_route_shape_lookup(gtfs_dir: Path, route_field: str = "route_short_name") -> tuple:
    """Map normalized *route_field* -> (list of centerline polylines, color).

    Reads routes.txt, trips.txt and shapes.txt. Each polyline is a DataFrame with
    ordered 'lon'/'lat' columns. Honors PLOT_ALL_SHAPES_PER_ROUTE (all patterns vs.
    single longest representative). Routes with no usable shape are omitted.

    Args:
        gtfs_dir: GTFS feed folder or .zip.
        route_field: routes.txt column the ridership route names match:
            route_short_name for the Excel sources, route_id for TIDES.

    Returns:
        (name_to_polylines, name_to_color) where name_to_color maps each route
        name to a '#RRGGBB' string from route_color, or None when absent/invalid.
    """
    routes = _read_gtfs_table(
        gtfs_dir, "routes.txt", list(dict.fromkeys(["route_id", route_field]))
    )
    trips = _read_gtfs_table(gtfs_dir, "trips.txt", ["route_id", "shape_id"])
    shapes = _read_gtfs_table(
        gtfs_dir,
        "shapes.txt",
        ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
    )

    has_color = "route_color" in routes.columns

    shapes = shapes.dropna(subset=["shape_id", "shape_pt_lat", "shape_pt_lon"]).copy()
    shapes["shape_pt_lat"] = shapes["shape_pt_lat"].astype(float)
    shapes["shape_pt_lon"] = shapes["shape_pt_lon"].astype(float)
    shapes["shape_pt_sequence"] = shapes["shape_pt_sequence"].astype(int)

    # shape_id -> ordered polyline
    shape_polylines: dict = {}
    for shape_id, grp in shapes.sort_values("shape_pt_sequence").groupby("shape_id"):
        shape_polylines[shape_id] = (
            grp[["shape_pt_lon", "shape_pt_lat"]]
            .rename(columns={"shape_pt_lon": "lon", "shape_pt_lat": "lat"})
            .reset_index(drop=True)
        )

    # route_id -> ordered unique shape_ids
    trips_valid = trips.dropna(subset=["shape_id"])
    rid_to_sids = (
        trips_valid.groupby("route_id")["shape_id"]
        .apply(lambda s: list(dict.fromkeys(s)))
        .to_dict()
    )

    name_to_polylines: dict = {}
    name_to_color: dict = {}
    for _, r in routes.iterrows():
        norm = normalize_route_name(r[route_field])
        if not norm:
            continue
        pls = [
            shape_polylines[s] for s in rid_to_sids.get(r["route_id"], []) if s in shape_polylines
        ]
        if pls:
            name_to_polylines.setdefault(norm, []).extend(pls)
        # First valid route_color wins when several route_ids share a name.
        if has_color and name_to_color.get(norm) is None:
            hexcol = _normalize_hex_color(r["route_color"])
            if hexcol is not None:
                name_to_color[norm] = hexcol

    if not PLOT_ALL_SHAPES_PER_ROUTE:
        for norm, pls in name_to_polylines.items():
            name_to_polylines[norm] = [max(pls, key=_polyline_length)]

    return name_to_polylines, name_to_color


def load_stop_coords(gtfs_dir: Path) -> pd.DataFrame:
    """Return GTFS stop coordinates keyed by gtfs_key_field() (stop_code, or stop_id for TIDES)."""
    key = gtfs_key_field()
    stops = _read_gtfs_table(gtfs_dir, "stops.txt", [key, GTFS_LAT_FIELD, GTFS_LON_FIELD])
    stops = stops.dropna(subset=[key, GTFS_LAT_FIELD, GTFS_LON_FIELD]).copy()
    stops["stop_lat"] = stops[GTFS_LAT_FIELD].astype(float)
    stops["stop_lon"] = stops[GTFS_LON_FIELD].astype(float)
    stops[key] = _safe_to_str(stops[key])
    return stops[[key, "stop_lon", "stop_lat"]]


def _normalize_hex_color(value: object) -> Optional[str]:
    """Return a '#RRGGBB' string from a GTFS route_color value, or None if invalid.

    GTFS stores route_color as 6 hex digits without a leading '#'. Empty, missing,
    or malformed values return None so the caller can fall back to a default.
    """
    if value is None:
        return None
    s = str(value).strip().lstrip("#")
    if len(s) != 6:
        return None
    try:
        int(s, 16)
    except ValueError:
        return None
    return "#" + s


def load_road_polylines(roads_fc: Path) -> list:
    """Read an optional roads vector file into bbox-indexed lon/lat polylines.

    Read via geopandas and reprojected to WGS84 so a projected roads layer is
    aligned with the GTFS lon/lat geometry. Returns a list of
    (xmin, xmax, ymin, ymax, DataFrame[lon, lat]) tuples; the bbox lets callers
    cheaply filter to a route's extent before drawing. Fails loud if missing.
    """
    if not Path(roads_fc).exists():
        logging.error("ROADS_SHAPEFILE set but not found: %s", roads_fc)
        sys.exit(1)

    roads = (
        load_shapefile(str(roads_fc))
        if str(roads_fc).lower().endswith(".zip")
        else gpd.read_file(roads_fc)
    )
    if roads.crs is not None and roads.crs.to_epsg() != 4326:
        roads = roads.to_crs("EPSG:4326")

    indexed: list = []
    for geom in roads.geometry:
        if geom is None or geom.is_empty:
            continue
        if geom.geom_type == "LineString":
            parts = [geom]
        elif geom.geom_type == "MultiLineString":
            parts = list(geom.geoms)
        else:
            continue
        for part in parts:
            xs, ys = part.xy
            if len(xs) < 2:
                continue
            df = pd.DataFrame({"lon": list(xs), "lat": list(ys)})
            indexed.append(
                (
                    float(df["lon"].min()),
                    float(df["lon"].max()),
                    float(df["lat"].min()),
                    float(df["lat"].max()),
                    df,
                )
            )
    logging.info("Loaded %d road segments from %s.", len(indexed), roads_fc)
    return indexed


def _roads_in_extent(
    roads_indexed: list, xmin: float, xmax: float, ymin: float, ymax: float
) -> list:
    """Return road polylines whose bbox overlaps the given extent."""
    return [
        df
        for (x0, x1, y0, y1, df) in roads_indexed
        if not (x1 < xmin or x0 > xmax or y1 < ymin or y0 > ymax)
    ]


def color_for_value(value: float) -> str:
    """Return the RIDERSHIP_BINS color for a ridership *value* (half-open bins).

    Missing values get PLOT_NO_DATA_COLOR and negative values
    PLOT_NEGATIVE_COLOR, each with its own legend entry. Other values outside
    the bins take the nearest bin's color.
    """
    if value is None or math.isnan(value):
        return PLOT_NO_DATA_COLOR
    if value < 0:
        return PLOT_NEGATIVE_COLOR
    for lower, upper, color, _label in RIDERSHIP_BINS:
        if lower <= value < upper:
            return color
    if value < min(b[0] for b in RIDERSHIP_BINS):
        return min(RIDERSHIP_BINS)[2]
    return RIDERSHIP_BINS[-1][2]


def plot_route_ridership(
    route_label: str,
    stops_df: pd.DataFrame,
    polylines: list[pd.DataFrame],
    value_name: str,
    out_path: Path,
    roads_indexed: Optional[list] = None,
    route_color: Optional[str] = None,
) -> None:
    """Render one route map colored by ridership bin and save it to *out_path*.

    Draws optional roads, then the centerline(s), then stops on top colored per
    RIDERSHIP_BINS, with a bin legend and a north arrow. The view is zoomed to the
    centerline extent.

    Args:
        route_label: Route name shown in the title.
        stops_df: DataFrame with 'lon', 'lat', 'value' columns.
        polylines: Ordered centerline polylines (each with 'lon'/'lat' columns).
        value_name: "Boardings" or "Alightings" (legend title / filename stem).
        out_path: Destination PNG path.
        roads_indexed: Optional bbox-indexed roads from load_road_polylines;
            filtered to the map extent and drawn underneath.
        route_color: Optional '#RRGGBB' centerline color; falls back to
            ROUTE_DEFAULT_COLOR when None.
    """
    import matplotlib

    matplotlib.use("Agg", force=False)  # file output; leaves an active GUI backend alone
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D

    fig, ax = plt.subplots(figsize=(8, 8))

    # Compute the zoom extent from the centerline first, so roads can be filtered
    # to it before drawing.
    if polylines:
        allpts = pd.concat(polylines, ignore_index=True)
        xmin, xmax = float(allpts["lon"].min()), float(allpts["lon"].max())
        ymin, ymax = float(allpts["lat"].min()), float(allpts["lat"].max())
        padx = (xmax - xmin) * PLOT_EXTENT_PAD_FRAC or 0.001
        pady = (ymax - ymin) * PLOT_EXTENT_PAD_FRAC or 0.001
        ext_xmin, ext_xmax = xmin - padx, xmax + padx
        ext_ymin, ext_ymax = ymin - pady, ymax + pady
        center_lat = (ymin + ymax) / 2.0
    else:
        ext_xmin = ext_xmax = ext_ymin = ext_ymax = None
        center_lat = float(stops_df["lat"].mean())

    # Roads underneath everything (zorder 0), filtered to the map extent.
    if roads_indexed and ext_xmin is not None:
        for road in _roads_in_extent(roads_indexed, ext_xmin, ext_xmax, ext_ymin, ext_ymax):
            ax.plot(
                road["lon"],
                road["lat"],
                color=ROADS_COLOR,
                linewidth=ROADS_LINEWIDTH,
                zorder=0,
            )

    # Centerline(s) above roads
    line_color = route_color if route_color else ROUTE_DEFAULT_COLOR
    for pl in polylines:
        ax.plot(pl["lon"], pl["lat"], color=line_color, linewidth=ROUTE_LINEWIDTH, zorder=1)

    if ext_xmin is not None:
        ax.set_xlim(ext_xmin, ext_xmax)
        ax.set_ylim(ext_ymin, ext_ymax)

    # Draw low-ridership stops first so higher-ridership stops (of more interest)
    # render on top rather than being hidden underneath. NaN values, if any, sink
    # to the bottom.
    stops_df = stops_df.sort_values("value", na_position="first", kind="stable")

    # Stops on top, colored by bin
    colors = stops_df["value"].map(color_for_value)
    ax.scatter(
        stops_df["lon"],
        stops_df["lat"],
        c=colors,
        s=PLOT_MARKER_SIZE,
        edgecolor="black",
        linewidth=0.3,
        zorder=3,
    )

    # Keep lon/lat visually square at this latitude so "up" reads as north
    ax.set_aspect(1.0 / math.cos(math.radians(center_lat)))

    # North indicator drawn as a single point-sized text glyph (up-arrow over N).
    # A text glyph scales with fontsize (points), not with the axes box, so it
    # keeps its shape on wide, short east–west route extents where an
    # axes-fraction arrow would get vertically squashed.
    ax.annotate(
        "↑\nN",
        xy=(0.06, 0.88),
        xycoords="axes fraction",
        ha="center",
        va="center",
        fontsize=14,
        fontweight="bold",
        linespacing=0.9,
        zorder=5,
    )

    # Legend from the bins
    handles = [
        Line2D(
            [0],
            [0],
            marker="o",
            linestyle="",
            markerfacecolor=color,
            markeredgecolor="black",
            markersize=8,
            label=label,
        )
        for _lo, _hi, color, label in RIDERSHIP_BINS
    ]
    for extra_color, extra_label in (
        (PLOT_NO_DATA_COLOR, "Missing"),
        (PLOT_NEGATIVE_COLOR, "Negative (< 0)"),
    ):
        if (colors == extra_color).any():
            handles.append(
                Line2D(
                    [0],
                    [0],
                    marker="o",
                    linestyle="",
                    markerfacecolor=extra_color,
                    markeredgecolor="black",
                    markersize=8,
                    label=extra_label,
                )
            )
    if PLOT_LEGEND_LOC == "outside":
        ax.legend(
            handles=handles,
            title=value_name,
            loc="upper left",
            bbox_to_anchor=(1.02, 1.0),
            borderaxespad=0.0,
            framealpha=0.9,
        )
    else:
        ax.legend(handles=handles, title=value_name, loc=PLOT_LEGEND_LOC, framealpha=0.9)

    ax.set_title(f"Route {route_label} — {value_name}")
    ax.set_xlabel("Longitude")
    ax.set_ylabel("Latitude")
    fig.tight_layout()
    # bbox_inches="tight" ensures an outside legend is included, not clipped.
    fig.savefig(out_path, dpi=PLOT_DPI, bbox_inches="tight")
    plt.close(fig)
    logging.info("Saved plot: %s", out_path)


def generate_route_plots(run_dir: Path) -> None:
    """Render per-route boardings and alightings maps into run_dir/PLOT_SUBDIR.

    Fails loud (sys.exit(1)) if BUS_STOPS_INPUT is not a GTFS folder/.zip/stops.txt or
    if a required GTFS file is missing. Routes with no matching shape or no matching
    stop coordinates are skipped and reported, not silently dropped.
    """
    gtfs_dir = resolve_gtfs_dir(BUS_STOPS_INPUT)
    if gtfs_dir is None:
        logging.error(
            "DRAW_PLOTS is True but BUS_STOPS_INPUT is not a GTFS folder, .zip or stops.txt. "
            "Point BUS_STOPS_INPUT at a GTFS feed folder or .zip to enable plotting."
        )
        sys.exit(1)

    plot_dir = run_dir / PLOT_SUBDIR
    plot_dir.mkdir(parents=True, exist_ok=True)

    route_field = "route_id" if RIDERSHIP_SOURCE == "tides" else "route_short_name"
    name_to_polylines, name_to_color = build_route_shape_lookup(gtfs_dir, route_field)
    stop_coords = load_stop_coords(gtfs_dir)
    stop_key = gtfs_key_field()

    # Optional roads basemap, read once and reused (bbox-filtered per route).
    roads_indexed = load_road_polylines(ROADS_SHAPEFILE) if ROADS_SHAPEFILE else None

    # Route-level ridership (before the network-wide per-stop collapse used elsewhere).
    # IDs are already normalized the same way as load_stop_coords; blank IDs or
    # routes cannot be placed on a route map and drop out of the groupby.
    ridership, _issues = read_and_filter_ridership()
    ridership = ridership.groupby([EXCEL_ROUTE_FIELD, EXCEL_STOP_ID_FIELD], as_index=False).agg(
        {EXCEL_BOARD_FIELD: "sum", EXCEL_ALIGHT_FIELD: "sum"}
    )

    plotted = 0
    skipped: list[str] = []
    for route_name, grp in ridership.groupby(EXCEL_ROUTE_FIELD):
        norm = normalize_route_name(route_name)
        polylines = name_to_polylines.get(norm)
        if not polylines:
            skipped.append(str(route_name))
            continue

        route_color = name_to_color.get(norm) if USE_GTFS_ROUTE_COLOR else None

        merged = grp.merge(stop_coords, left_on=EXCEL_STOP_ID_FIELD, right_on=stop_key, how="inner")
        if merged.empty:
            logging.warning("Route %s: no GTFS stop coordinates matched; skipping.", route_name)
            skipped.append(str(route_name))
            continue

        safe = str(route_name).strip().replace("/", "_").replace("\\", "_").replace(" ", "_")
        for value_col, value_name in (
            (EXCEL_BOARD_FIELD, "Boardings"),
            (EXCEL_ALIGHT_FIELD, "Alightings"),
        ):
            stops_df = pd.DataFrame(
                {
                    "lon": merged["stop_lon"].to_numpy(),
                    "lat": merged["stop_lat"].to_numpy(),
                    "value": merged[value_col].astype(float).to_numpy(),
                }
            )
            out_path = plot_dir / f"route_{safe}_{value_name.lower()}.png"
            plot_route_ridership(
                str(route_name),
                stops_df,
                polylines,
                value_name,
                out_path,
                roads_indexed=roads_indexed,
                route_color=route_color,
            )
        plotted += 1
        logging.info("Plotted route %s (boardings + alightings).", route_name)

    logging.info("Route plots complete: %d plotted, %d skipped.", plotted, len(skipped))
    if skipped:
        logging.warning(
            "No GTFS shape/stop match for %d route(s): %s",
            len(skipped),
            ", ".join(sorted(set(skipped))),
        )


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


def _resolve_source_path() -> Optional[Path]:
    """Return a readable path to this script's source, or None.

    Prefers SOURCE_FILE_OVERRIDE (for notebook runs), then SELF_PATH (defined
    when running as a .py file). Returns None when neither is available.
    """
    override = SOURCE_FILE_OVERRIDE.strip()
    if override:
        p = Path(override)
        if p.is_file():
            return p
        logging.warning("SOURCE_FILE_OVERRIDE set but not found: %s", p)
    return SELF_PATH


def _live_config_snapshot() -> str:
    """Best-effort config record built from live module globals.

    Used when the source file is unavailable (e.g. running in a Jupyter kernel),
    so the run log still carries a record of the configuration actually used.
    Captures UPPER_SNAKE_CASE globals holding simple scalar/sequence/path values.
    """
    g = globals()
    lines: list[str] = []
    for name in sorted(g):
        if name.startswith("_") or name != name.upper():
            continue
        val = g[name]
        if isinstance(val, (str, int, float, bool, list, tuple, Path, type(None))):
            lines.append(f"{name} = {val!r}")
    return "\n".join(lines)


def write_run_log(output_folder: Path) -> bool:
    """Write a run log of the configuration into *output_folder*.

    When the script's source is readable, the config block is captured verbatim.
    Otherwise (e.g. a Jupyter kernel with no __file__) it falls back to a live
    snapshot of the config globals so a run still produces a configuration record.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = output_folder / "stops_ridership_joiner_gpd_runlog.txt"

    source_path = _resolve_source_path()
    if source_path is not None:
        try:
            config_text = extract_config_block(source_path)
            config_heading = "CONFIGURATION (verbatim from source)"
            source_label = str(source_path)
        except (OSError, ValueError) as exc:
            logging.warning(
                "Could not extract config block from '%s' (%s); falling back to a live snapshot.",
                source_path,
                exc,
            )
            config_text = _live_config_snapshot()
            config_heading = "CONFIGURATION (live snapshot — source unreadable)"
            source_label = f"{source_path} (unreadable)"
    else:
        config_text = _live_config_snapshot()
        config_heading = "CONFIGURATION (live snapshot — source file unavailable)"
        source_label = "unavailable (running without __file__, e.g. Jupyter)"

    lines: list[str] = [
        "=" * 72,
        "STOPS RIDERSHIP JOINER (GPD) RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output folder:    {output_folder}",
        f"Source script:    {source_label}",
        "",
        "-" * 72,
        config_heading,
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
    """Main entry point.

    Creates a new run folder under OUTPUT_FOLDER and writes the run log into it
    before exporting anything, so earlier outputs are never overwritten and a
    run that cannot be logged produces no outputs.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    _DEFAULT_BUS_STOPS = r"Your\File\Path\To\GTFS_folder"
    _DEFAULT_RIDERSHIP = {
        r"Your\File\Path\To\STOP_USAGE_(BY_STOP_ID).XLSX",
        r"Your\File\Path\To\stop_visits.csv",
        r"Your\File\Path\To\trips_performed.csv",
    }
    validate_ridership_settings()
    if RIDERSHIP_SOURCE == "tides":
        ridership_inputs = {
            "TIDES_STOP_VISITS_PATH": Path(TIDES_STOP_VISITS_PATH),
            "TIDES_TRIPS_PERFORMED_PATH": Path(TIDES_TRIPS_PERFORMED_PATH),
        }
    else:
        ridership_inputs = {"EXCEL_FILE": Path(EXCEL_FILE)}
    if PERIOD_INPUTS:
        if RIDERSHIP_SOURCE == "tides":
            raise ValueError(
                "PERIOD_INPUTS compares Excel workbooks; it does not read TIDES. Run once "
                "per period with TIDES_START_DATE / TIDES_END_DATE instead."
            )
        validate_periods()
    else:
        if str(BUS_STOPS_INPUT) == _DEFAULT_BUS_STOPS or any(
            str(path) in _DEFAULT_RIDERSHIP for path in ridership_inputs.values()
        ):
            logging.warning(
                "File paths are still set to their defaults. Update BUS_STOPS_INPUT and "
                "%s in the CONFIGURATION section before running.",
                " / ".join(ridership_inputs),
            )
            return 2

        if not BUS_STOPS_INPUT.exists():
            raise FileNotFoundError(f"BUS_STOPS_INPUT not found: {BUS_STOPS_INPUT}")
        for name, path in ridership_inputs.items():
            if not path.exists():
                raise FileNotFoundError(f"{name} not found: {path}")
        if POLYGON_LAYER is not None and not POLYGON_LAYER.exists():
            raise FileNotFoundError(f"POLYGON_LAYER not found: {POLYGON_LAYER}")

    logging.info("Output folder: %s", OUTPUT_FOLDER)
    logging.info("Ridership source: %s", RIDERSHIP_SOURCE)
    logging.info("Split by route: %s", SPLIT_BY_ROUTE)
    logging.info("Output format: %s", OUT_FORMAT)

    run_dir = new_run_dir(OUTPUT_FOLDER)
    logging.info("Run folder: %s", run_dir)

    # The run log records only the configuration, so it is written before any
    # export. The run folder is new, so removing it touches nothing else.
    if not write_run_log(run_dir) and REQUIRE_RUN_LOG:
        try:
            shutil.rmtree(run_dir)
            cleanup = f"removed the run folder {run_dir}"
        except OSError as exc:
            cleanup = f"could not remove the run folder {run_dir} ({exc})"
        logging.error(
            "Run log could not be written; nothing was exported and %s. Set "
            "REQUIRE_RUN_LOG = False to suppress this error when a sidecar file is "
            "genuinely impossible.",
            cleanup,
        )
        return 1

    try:
        if PERIOD_INPUTS:
            run_period_comparison(run_dir)
            return 0
        if SPLIT_BY_ROUTE:
            run_split_by_route(run_dir)
        else:
            run_single(run_dir)

        # Per-route ridership maps (independent of SPLIT_BY_ROUTE).
        if DRAW_PLOTS:
            logging.info("DRAW_PLOTS = True. Generating per-route ridership maps.")
            generate_route_plots(run_dir)
    except Exception:
        logging.error("Run failed; outputs in %s are incomplete.", run_dir)
        raise

    logging.info("Done. Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
