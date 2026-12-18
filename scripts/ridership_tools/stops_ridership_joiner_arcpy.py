"""Join ridership data to bus stop features, optionally with a spatial join to polygon areas.

Designed for ArcGIS Pro workflows, this script merges stop-level ridership data with
stop locations (from a shapefile or GTFS stops.txt, in a feed folder or .zip), and
optionally joins to a polygon layer (e.g., Census Blocks) for geographic aggregation.

Ridership can come from any of three sources (RIDERSHIP_SOURCE):

- The Ridecheck STOP_USAGE_(BY_STOP_ID).XLSX export (XBOARDINGS / XALIGHTINGS).
- The Ridecheck RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX export
  (BOARD_ALL / ALIGHT_ALL, one row per route, direction, time period and stop; the
  periods are summed to a daily total).
- TIDES stop_visits.csv and trips_performed.csv. Their counts are averaged to daily
  boardings and alightings per route_id and stop_id over the service dates kept
  (see the TIDES settings), so they read like the Ridecheck averages. TIDES stop_id
  is the GTFS stop_id, so a TIDES run joins on TIDES_GTFS_KEY_FIELD.

Every source becomes one row per route and stop before the join; the XBOARDINGS /
XALIGHTINGS columns and XBOARD / XALIGHT / XTOTAL fields in the outputs carry
whichever source was read.

Outputs:
    Shapefiles land in OUTPUT_FOLDER/shapefiles/; CSVs and the run log stay at the
    OUTPUT_FOLDER root.

    - bus_stops_generated.shp: stops feature class built from GTFS stops.txt
      (when BUS_STOPS_INPUT is a GTFS feed rather than a shapefile).
    - BusStops_JoinedPolygon.shp: stops spatially joined to the polygon layer
      (when POLYGON_LAYER is set).
    - bus_stops_with_polygon.csv: stop attributes (plus polygon fields) exported
      from the joined feature class.
    - BusStops_Matched_JoinedPolygon.shp: matched stops carrying ridership fields
      (single-run mode), or one BusStops_<route>.shp per route when SPLIT_BY_ROUTE.
    - agg_ridership_per_stop.csv: network-wide ridership per stop (single-run mode).
    - agg_ridership_by_polygon.csv and polygon_with_ridership.shp: ridership
      aggregated to the polygon layer (when POLYGON_LAYER is set).
    - plots/route_<route>_<measure>.png: per-route boardings/alightings maps drawn
      from GTFS shapes (when DRAW_PLOTS is True).
    - stops_ridership_joiner_arcpy_runlog.txt: run-log sidecar capturing the
      verbatim CONFIGURATION block.
    - stops_from_zip_tmp.txt: a working copy of stops.txt for ArcPy to read
      (when BUS_STOPS_INPUT is a GTFS .zip).

Typical usage:
    Configure paths and options at the top of the script, then run inside ArcGIS Pro
    or as a standalone Python script with access to the ArcPy environment.
"""

from __future__ import annotations

import csv
import datetime as _dt  # aliased: notebooks often rebind 'datetime' to the module
import logging
import math
import os
import shutil
import sys
import time
import warnings
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Callable, Iterable, List, Optional, Tuple

import arcpy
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
# Bus stops can be a GTFS feed FOLDER or .zip, a GTFS stops.txt, or a .shp
# (unzipped; a .zip is always read as a GTFS feed). For plotting (DRAW_PLOTS),
# point this at a GTFS feed FOLDER or .zip so that shapes.txt, trips.txt,
# routes.txt and stops.txt can all be read from it.
BUS_STOPS_INPUT = r"Your\File\Path\To\GTFS_folder"  # folder, .zip, stops.txt, or .shp

# Which ridership input to read:
#   "stop_usage"                  - STOP_USAGE_(BY_STOP_ID).XLSX in EXCEL_FILE
#   "ridership_by_route_and_stop" - RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX
#                                   in EXCEL_FILE (all time periods are summed)
#   "tides"                       - TIDES_STOP_VISITS_PATH + TIDES_TRIPS_PERFORMED_PATH
RIDERSHIP_SOURCE: str = "stop_usage"

# Path to the Excel ridership export (either Ridecheck export).
EXCEL_FILE = r"Your\File\Path\To\STOP_USAGE_(BY_STOP_ID).XLSX"

# TIDES tables (RIDERSHIP_SOURCE = "tides"). Boardings and alightings are summed
# per route_id x stop_id and divided by the number of service dates with any
# observed stop visit after the filters below, giving average daily values.
# As in ridership_from_tides.py, canceled and non-revenue trips, Skipped visits,
# exact duplicate visits, and whole trips with missing APC counts are left out.
TIDES_STOP_VISITS_PATH = r"Your\File\Path\To\stop_visits.csv"
TIDES_TRIPS_PERFORMED_PATH = r"Your\File\Path\To\trips_performed.csv"
# Days of the week to average over (full names or three-letter abbreviations);
# an empty list keeps every day.
TIDES_DAYS_OF_WEEK: list[str] = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
# Optional service-date range as "YYYY-MM-DD", both ends inclusive. None = no limit.
TIDES_START_DATE: Optional[str] = None
TIDES_END_DATE: Optional[str] = None
# Service dates to leave out, e.g. holidays on a weekday: ["2026-01-19"].
TIDES_EXCLUDE_DATES: list[str] = []

# Optional: Filter the ridership data for certain routes. If empty, no filter.
# Excel sources: ROUTE_NAME values. TIDES: GTFS route_id values.
# Example: ROUTE_FILTER_LIST = ["101", "202"]
ROUTE_FILTER_LIST: list[str] = []

# Set to False to create one shapefile for all stops,
# or True to create a separate shapefile per unique route.
SPLIT_BY_ROUTE = False

# OUTPUTS -------------------------------------------------------------------
OUTPUT_FOLDER = r"Your\Folder\Path\To\Output"

# Subfolder names (under OUTPUT_FOLDER) for the two bulky output types.
# CSVs and the run log stay at the OUTPUT_FOLDER root.
SHAPEFILE_SUBDIR: str = "shapefiles"
PLOT_SUBDIR: str = "plots"

# Folders are created in main() after the placeholder guard passes, so an
# un-edited config never leaves a literal "Your\Folder\..." tree behind.
SHAPEFILE_DIR: str = os.path.join(OUTPUT_FOLDER, SHAPEFILE_SUBDIR)

# Optional: Polygon features to join ridership data to.
# If empty, the spatial-join and aggregation steps will be skipped.
POLYGON_LAYER = r"Your\File\Path\To\census_blocks.shp"

# File paths for intermediate & final outputs (shapefiles → SHAPEFILE_DIR):
GTFS_STOPS_FC = os.path.join(SHAPEFILE_DIR, "bus_stops_generated.shp")
JOINED_FC = os.path.join(SHAPEFILE_DIR, "BusStops_JoinedPolygon.shp")
MATCHED_JOINED_FC = os.path.join(SHAPEFILE_DIR, "BusStops_Matched_JoinedPolygon.shp")
OUTPUT_CSV = os.path.join(OUTPUT_FOLDER, "bus_stops_with_polygon.csv")
POLYGON_WITH_RIDERSHIP_SHP = os.path.join(SHAPEFILE_DIR, "polygon_with_ridership.shp")

# FIELDS & JOIN KEYS -------------------------------------------------------
# 1. Key fields in the bus stops data:
GTFS_KEY_FIELD = "stop_code"  # GTFS "unique" stop identifier (Excel sources)
# TIDES stop_visits.stop_id is the GTFS stop_id, so TIDES runs join on this field.
TIDES_GTFS_KEY_FIELD = "stop_id"
# Shapefile "unique" stop identifier. It must hold the IDs your ridership source
# uses: the Excel STOP_ID, or the GTFS stop_id for TIDES.
SHAPE_KEY_FIELD = "StopId"

# 2. Additional useful fields in GTFS or shapefile:
GTFS_SECONDARY_ID_FIELD = "stop_id"  # For reference, e.g. "stop_id" in stops.txt
SHAPE_SECONDARY_ID_FIELD = "StopNum"  # For reference, e.g. "StopNum" in shapefile

# 3. Polygon fields to export (and optional join field):
POLYGON_JOIN_FIELD = "GEOID"  # e.g., Census GEOID
POLYGON_FIELDS_TO_KEEP = ["NAME", "GEOID", "GEOIDFQ"]  # Must include the join field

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

# Draw every shape_id for a route (all patterns/directions) vs. only the single
# longest representative shape. Ridership ROUTE_NAME is matched to GTFS routes on
# route_short_name (route_id for TIDES), uppercased + stripped; adjust
# normalize_route_name if needed.
PLOT_ALL_SHAPES_PER_ROUTE: bool = True

PLOT_DIR: str = os.path.join(OUTPUT_FOLDER, PLOT_SUBDIR)
PLOT_DPI: int = 200
PLOT_MARKER_SIZE: int = 25  # stop marker area (points^2)
PLOT_EXTENT_PAD_FRAC: float = 0.05  # pad centerline bbox by this fraction

# Legend placement. "outside" pins it to the right of the map so it never covers
# data (the map gets a right margin). "best" lets matplotlib pick the in-frame
# corner that overlaps the least data — lighter, but can still land on stops when
# the route fills the frame. Any valid matplotlib loc string also works.
PLOT_LEGEND_LOC: str = "outside"

# Optional roads/basemap shapefile drawn UNDER the route and stops for context.
# Leave empty to skip. Read via arcpy and reprojected to WGS84 on the fly, so a
# projected roads layer (e.g. State Plane) still aligns with the GTFS lon/lat.
# It is read once and bbox-filtered to each route's extent for speed.
# Roads are kept light and thin so they recede; the darker/thicker route reads on
# top. (Darkening roads makes them blend with the route — push them lighter.)
ROADS_SHAPEFILE: str = r""
ROADS_COLOR: str = "0.75"  # matplotlib grayscale: larger = lighter (route line is 0.4)
ROADS_LINEWIDTH: float = 0.5  # thinner than the route line (1.2)

# Route centerline styling. When USE_GTFS_ROUTE_COLOR is True and routes.txt
# supplies a route_color, that hex is used for the line; otherwise the neutral
# ROUTE_DEFAULT_COLOR is used. Default off: a colored line can clash with the
# green/yellow/red ridership encoding of the stops.
USE_GTFS_ROUTE_COLOR: bool = False
ROUTE_DEFAULT_COLOR: str = "0.4"
ROUTE_LINEWIDTH: float = 1.2

# ENVIRONMENT & FLAGS ------------------------------------------------------
# A folder, .zip or .txt is treated as GTFS input; anything else (e.g. .shp) is not.
IS_GTFS_INPUT = os.path.isdir(BUS_STOPS_INPUT) or BUS_STOPS_INPUT.lower().endswith((".txt", ".zip"))
arcpy.env.overwriteOutput = True

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write aborts the script so the analyst is never
# left with outputs that lack a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# In a Jupyter kernel __file__ is undefined, so the run log cannot read this
# script's own source to capture the config block verbatim. Optionally point
# this at the .py on disk to restore verbatim capture. If left empty, the run
# log falls back to a snapshot of the live config values instead.
SOURCE_FILE_OVERRIDE: str = r""

# === END CONFIG ===

# Placeholder values that the guard in main() refuses to run with. Keys are the
# names of the path constants above; values are the shipped defaults.
_PLACEHOLDER_PATHS: dict[str, str] = {
    "BUS_STOPS_INPUT": r"Your\File\Path\To\GTFS_folder",
    "EXCEL_FILE": r"Your\File\Path\To\STOP_USAGE_(BY_STOP_ID).XLSX",
    "TIDES_STOP_VISITS_PATH": r"Your\File\Path\To\stop_visits.csv",
    "TIDES_TRIPS_PERFORMED_PATH": r"Your\File\Path\To\trips_performed.csv",
    "OUTPUT_FOLDER": r"Your\Folder\Path\To\Output",
    "POLYGON_LAYER": r"Your\File\Path\To\census_blocks.shp",
}

# Boardings / alightings columns of each Ridecheck Excel export (both also carry
# STOP_ID and ROUTE_NAME). They are renamed to XBOARDINGS / XALIGHTINGS on read.
EXCEL_RIDERSHIP_COLUMNS: dict[str, tuple[str, str]] = {
    "stop_usage": ("XBOARDINGS", "XALIGHTINGS"),
    "ridership_by_route_and_stop": ("BOARD_ALL", "ALIGHT_ALL"),
}
RIDERSHIP_SOURCES: tuple[str, ...] = (*EXCEL_RIDERSHIP_COLUMNS, "tides")

# Path settings each RIDERSHIP_SOURCE does not read (skipped by the placeholder guard).
_UNUSED_PATHS: dict[str, tuple[str, ...]] = {
    "stop_usage": ("TIDES_STOP_VISITS_PATH", "TIDES_TRIPS_PERFORMED_PATH"),
    "ridership_by_route_and_stop": ("TIDES_STOP_VISITS_PATH", "TIDES_TRIPS_PERFORMED_PATH"),
    "tides": ("EXCEL_FILE",),
}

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
# FUNCTIONS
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


def resolve_gtfs_dir(bus_stops_input: str) -> Optional[str]:
    """Return the GTFS feed (folder or .zip) implied by *bus_stops_input*, or None.

    A directory or a .zip is returned as-is; a stops.txt path returns its
    parent folder; a shapefile (or anything else) returns None.
    """
    if os.path.isdir(bus_stops_input) or bus_stops_input.lower().endswith(".zip"):
        return bus_stops_input
    if bus_stops_input.lower().endswith(".txt"):
        return os.path.dirname(bus_stops_input)
    return None


def resolve_stops_table(bus_stops_input: str) -> str:
    """Return the GTFS stops table path used by XYTableToPoint.

    If *bus_stops_input* is a folder, its stops.txt is used. XYTableToPoint
    cannot read inside a zip, so a .zip's stops.txt is copied to
    ``stops_from_zip_tmp.txt`` in OUTPUT_FOLDER and that copy is used.
    Otherwise the input is returned unchanged.
    """
    if os.path.isdir(bus_stops_input):
        return os.path.join(bus_stops_input, "stops.txt")
    if bus_stops_input.lower().endswith(".zip"):
        os.makedirs(OUTPUT_FOLDER, exist_ok=True)
        tmp_txt = os.path.join(OUTPUT_FOLDER, "stops_from_zip_tmp.txt")
        with open_gtfs_file(bus_stops_input, "stops.txt") as handle, open(tmp_txt, "wb") as out:
            shutil.copyfileobj(handle, out)
        return tmp_txt
    return bus_stops_input


def _clear_readonly(fc: str) -> None:
    """Best-effort: clear the read-only attribute on a shapefile's sidecar files.

    Some network shares create shapefile components read-only, which makes
    AddField fail with ERROR 000499 ("table is not editable").
    """
    import stat

    base = os.path.splitext(fc)[0]
    for ext in (".dbf", ".shp", ".shx", ".prj", ".cpg", ".sbn", ".sbx", ".shp.xml"):
        p = base + ext
        if os.path.isfile(p):
            try:
                os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            except OSError:
                pass


def _retry_arcpy(
    func: Callable[..., object],
    *args: object,
    what: str,
    attempts: int = 3,
    delay: float = 1.5,
) -> object:
    """Run a flaky arcpy write op with bounded retries.

    Writes to a UNC share intermittently fail with ERROR 999999 (generic) or
    000499 (schema lock), often from a transient network hiccup or a lingering
    lock. Retry a few times, then fail loud — a live ArcGIS Pro map lock can't
    be retried away.

    Args:
        func: The arcpy callable (e.g. arcpy.CopyFeatures_management).
        *args: Positional args passed to ``func``.
        what: Short description for log messages (e.g. "CopyFeatures 671").
        attempts: Max attempts before re-raising.
        delay: Seconds to wait between attempts.
    """
    for attempt in range(1, attempts + 1):
        try:
            return func(*args)
        except arcpy.ExecuteError:
            if attempt == attempts:
                logging.error(
                    "%s failed after %d attempts (ERROR 999999/000499 = generic write "
                    "failure or lock). Close any layers from the output folder in an open "
                    "ArcGIS Pro map, confirm the target is writable on the share, then re-run.",
                    what,
                    attempts,
                )
                raise
            logging.warning("%s attempt %d failed; retrying…", what, attempt)
            time.sleep(delay)
    return None


def _add_fields_with_retry(fc: str, fields: List[Tuple[str, str]]) -> None:
    """Add any missing (name, type) fields to *fc*, clearing read-only first.

    ERROR 000499 ("table is not editable") on AddField over a UNC share is
    usually a read-only sidecar file or a transient lock. Clear read-only,
    then retry a few times before failing loud.
    """
    _clear_readonly(fc)
    existing = {f.name for f in arcpy.ListFields(fc)}
    for f_name, f_type in fields:
        if f_name in existing:
            continue
        _retry_arcpy(
            arcpy.management.AddField,
            fc,
            f_name,
            f_type,
            what=f"AddField {f_name} on {os.path.basename(fc)}",
        )


def create_bus_stops_feature_class() -> Tuple[str, List[str]]:
    """Create or identify the bus stops feature class.

    If input is a GTFS stops.txt file, convert it to a point feature class.
    Otherwise, assume we have a shapefile. Returns:
      - bus_stops_fc: path to the resulting feature class
      - fields_to_export: list of fields to export (including the polygon fields)
    """
    if POLYGON_LAYER.strip():
        extra_fields = POLYGON_FIELDS_TO_KEEP
    else:
        extra_fields = []

    if IS_GTFS_INPUT:
        # Convert GTFS stops.txt to point feature class
        arcpy.management.XYTableToPoint(
            in_table=resolve_stops_table(BUS_STOPS_INPUT),
            out_feature_class=GTFS_STOPS_FC,
            x_field="stop_lon",
            y_field="stop_lat",
            coordinate_system=arcpy.SpatialReference(4326),  # WGS84
        )
        logging.info("GTFS stops feature class created at: %s", GTFS_STOPS_FC)
        bus_stops_fc = GTFS_STOPS_FC

        # Fields to export to CSV: the GTFS key field, secondary field, plus polygon
        # fields. dict.fromkeys drops the secondary field when it is the key (TIDES).
        fields_to_export = (
            list(dict.fromkeys([gtfs_key_field(), GTFS_SECONDARY_ID_FIELD, "stop_name"]))
            + extra_fields
        )

    else:
        # Using an existing shapefile of bus stops directly
        logging.info("Using existing bus stops shapefile: %s", BUS_STOPS_INPUT)
        bus_stops_fc = BUS_STOPS_INPUT

        # Fields to export to CSV: the shapefile key field, secondary field, plus polygon fields.
        fields_to_export = [
            SHAPE_KEY_FIELD,
            SHAPE_SECONDARY_ID_FIELD,
        ] + extra_fields

    return bus_stops_fc, fields_to_export


def spatial_join_bus_stops_to_polygons(bus_stops_fc: str, fields_to_export: List[str]) -> str:
    """Perform a spatial join of bus stops to polygon features (if provided)."""
    polygon_layer_str = POLYGON_LAYER.strip()
    if polygon_layer_str:
        arcpy.SpatialJoin_analysis(
            target_features=bus_stops_fc,
            join_features=polygon_layer_str,
            out_feature_class=JOINED_FC,
            join_operation="JOIN_ONE_TO_ONE",
            join_type="KEEP_ALL",
            match_option="INTERSECT",
        )
        logging.info(
            "Spatial join completed. Joined feature class created at: %s",
            JOINED_FC,
        )

        # Export joined data to CSV
        with (
            arcpy.da.SearchCursor(JOINED_FC, fields_to_export) as cursor,
            open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as csvfile,
        ):
            writer = csv.writer(csvfile)
            writer.writerow(fields_to_export)
            for row in cursor:
                writer.writerow(row)

        logging.info("CSV export completed. CSV file created at: %s", OUTPUT_CSV)
        current_fc = JOINED_FC
    else:
        logging.info("POLYGON_LAYER is empty. Skipping spatial join.")
        # Export the bus stops feature class to CSV so that merge can still work.
        with (
            arcpy.da.SearchCursor(bus_stops_fc, fields_to_export) as cursor,
            open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as csvfile,
        ):
            writer = csv.writer(csvfile)
            writer.writerow(fields_to_export)
            for row in cursor:
                writer.writerow(row)
        logging.info("CSV export completed. CSV file created at: %s", OUTPUT_CSV)
        current_fc = bus_stops_fc

    return current_fc


def gtfs_key_field() -> str:
    """Return the stops.txt field the ridership stop IDs match.

    TIDES stop_visits carry the GTFS stop_id (TIDES_GTFS_KEY_FIELD); the Ridecheck
    exports carry the public stop number (GTFS_KEY_FIELD).
    """
    return TIDES_GTFS_KEY_FIELD if RIDERSHIP_SOURCE == "tides" else GTFS_KEY_FIELD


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


def _read_excel_ridership() -> pd.DataFrame:
    """Read either Ridecheck export into ROUTE_NAME, STOP_ID, XBOARDINGS, XALIGHTINGS.

    STOP_ID and ROUTE_NAME are read as text and cleaned with _clean_id, so "00123"
    keeps its zeros and a numeric route 798 matches "798". Blank or non-numeric
    boardings/alightings count as 0 with a warning.

    Raises:
        FileNotFoundError: EXCEL_FILE does not exist.
        ValueError: A column RIDERSHIP_SOURCE needs is missing.
    """
    board_col, alight_col = EXCEL_RIDERSHIP_COLUMNS[RIDERSHIP_SOURCE]
    if not os.path.isfile(EXCEL_FILE):
        raise FileNotFoundError(f"EXCEL_FILE not found: {EXCEL_FILE}")
    df = pd.read_excel(
        EXCEL_FILE,
        dtype={"STOP_ID": str, "ROUTE_NAME": str},
        keep_default_na=False,
        na_values=[""],
    )
    missing_cols = [c for c in ("STOP_ID", "ROUTE_NAME", board_col, alight_col) if c not in df]
    if missing_cols:
        hint = ""
        for source, (other_board, other_alight) in EXCEL_RIDERSHIP_COLUMNS.items():
            if source != RIDERSHIP_SOURCE and {other_board, other_alight} <= set(df.columns):
                hint = (
                    f" It has {other_board} / {other_alight}, so it looks like the other "
                    f"export: set RIDERSHIP_SOURCE = {source!r}."
                )
        raise ValueError(
            f"EXCEL_FILE '{EXCEL_FILE}' has no {', '.join(missing_cols)} column(s), which "
            f"RIDERSHIP_SOURCE = {RIDERSHIP_SOURCE!r} needs.{hint}"
        )
    if "TIME_PERIOD" in df.columns:
        logging.info(
            "Summing ridership across time periods: %s.",
            ", ".join(sorted(df["TIME_PERIOD"].dropna().astype(str).unique())),
        )
    for col in (board_col, alight_col):
        values = pd.to_numeric(df[col], errors="coerce")
        n_bad = int(values.isna().sum())
        if n_bad:
            logging.warning("%s: %d blank or non-numeric value(s) counted as 0.", col, n_bad)
        df[col] = values.fillna(0.0)
    df["STOP_ID"] = df["STOP_ID"].map(_clean_id)
    df["ROUTE_NAME"] = df["ROUTE_NAME"].map(_clean_id)
    df = df.rename(columns={board_col: "XBOARDINGS", alight_col: "XALIGHTINGS"})
    return df[["ROUTE_NAME", "STOP_ID", "XBOARDINGS", "XALIGHTINGS"]]


def read_and_filter_ridership_data() -> pd.DataFrame:
    """Read ridership from RIDERSHIP_SOURCE and optionally filter by routes.

    Rows are collapsed to one per route and stop (the route-and-stop export has a
    row per direction and time period), so every source reaches the join in the
    same shape.

    Returns:
        ROUTE_NAME, STOP_ID (text), XBOARDINGS, XALIGHTINGS and TOTAL, one row per
        route and stop. For TIDES, ROUTE_NAME is the GTFS route_id and the values
        are average daily boardings/alightings (see load_tides_ridership).
    """
    try:
        if RIDERSHIP_SOURCE == "tides":
            df_excel = load_tides_ridership(TIDES_STOP_VISITS_PATH, TIDES_TRIPS_PERFORMED_PATH)
            df_excel = df_excel.rename(
                columns={
                    "route_id": "ROUTE_NAME",
                    "stop_id": "STOP_ID",
                    "avg_daily_boardings": "XBOARDINGS",
                    "avg_daily_alightings": "XALIGHTINGS",
                }
            )
        else:
            df_excel = _read_excel_ridership()
    except (OSError, ValueError) as exc:
        logging.error("Could not read the ridership data: %s", exc)
        sys.exit(1)

    # Optional route filter
    if ROUTE_FILTER_LIST:
        initial_count = len(df_excel)
        wanted = {_clean_id(r) for r in ROUTE_FILTER_LIST}
        df_excel = df_excel[df_excel["ROUTE_NAME"].isin(wanted)]
        logging.info("Filtered ridership data to routes in %s.", ROUTE_FILTER_LIST)
        logging.info(
            "Records reduced from %d to %d.",
            initial_count,
            len(df_excel),
        )
    else:
        logging.info("No route filter applied.")

    n_blank = int(df_excel["STOP_ID"].isna().sum())
    if n_blank:
        logging.warning(
            "%d ridership row(s) have a blank STOP_ID (boardings %.1f); they match no stop.",
            n_blank,
            float(df_excel.loc[df_excel["STOP_ID"].isna(), "XBOARDINGS"].sum()),
        )

    df_excel = df_excel.groupby(["ROUTE_NAME", "STOP_ID"], dropna=False, as_index=False)[
        ["XBOARDINGS", "XALIGHTINGS"]
    ].sum()

    # Calculate TOTAL
    df_excel["TOTAL"] = df_excel["XBOARDINGS"] + df_excel["XALIGHTINGS"]
    return df_excel


def merge_ridership_and_csv(
    df_excel: pd.DataFrame, fields_to_export: List[str]
) -> Tuple[pd.DataFrame, str]:
    """Merge ridership data (df_excel) with the CSV from the spatial join.

    Raises error if no polygon layer was provided and CSV does not exist.

    Returns:
      - df_joined: merged DataFrame
      - key_field: which field was used as the merge key (gtfs_key_field() or SHAPE_KEY_FIELD)
    """
    # Read from the CSV we created in the spatial join (or direct bus stops).
    df_csv = pd.read_csv(OUTPUT_CSV)

    # Merge on appropriate key (GTFS vs. shapefile)
    if IS_GTFS_INPUT:
        key_field = gtfs_key_field()
        df_excel["STOP_ID"] = df_excel["STOP_ID"].astype(str)
        df_csv[key_field] = df_csv[key_field].astype(str)
        df_joined = df_excel.merge(df_csv, left_on="STOP_ID", right_on=key_field, how="inner")
    else:
        df_excel["STOP_ID"] = df_excel["STOP_ID"].astype(str)
        df_csv[SHAPE_KEY_FIELD] = df_csv[SHAPE_KEY_FIELD].astype(str)
        df_joined = df_excel.merge(df_csv, left_on="STOP_ID", right_on=SHAPE_KEY_FIELD, how="inner")
        key_field = SHAPE_KEY_FIELD

    logging.info(
        "Data merged successfully. Number of matched bus stops: %d",
        len(df_joined),
    )
    return df_joined, key_field


def filter_matched_bus_stops(current_fc: str, df_joined: pd.DataFrame, key_field: str) -> str:
    """Filter the joined feature class to include only matched bus stops.

    Returns the path to the filtered shapefile.
    """
    matched_keys = df_joined[key_field].dropna().unique().tolist()
    if not matched_keys:
        logging.error("No matched bus stops found in Excel data. Exiting script.")
        sys.exit(1)

    arcpy.MakeFeatureLayer_management(current_fc, "joined_lyr")
    fields = arcpy.ListFields(current_fc, key_field)
    if not fields:
        logging.error("Field '%s' not found in '%s'. Exiting.", key_field, current_fc)
        sys.exit(1)

    field_type = fields[0].type
    field_delimited = arcpy.AddFieldDelimiters(current_fc, key_field)

    # Prepare values for WHERE clause based on field type
    if field_type in ["String", "Guid", "Date"]:
        formatted_keys = []
        for k in matched_keys:
            escaped = k.replace("'", "''")
            formatted_keys.append(f"'{escaped}'")
    elif field_type in ["Integer", "SmallInteger", "Double", "Single", "OID"]:
        formatted_keys = [str(k) for k in matched_keys]
    else:
        logging.error(
            "Unsupported field type '%s' for field '%s'. Exiting.",
            field_type,
            key_field,
        )
        sys.exit(1)

    # Due to potential large number of keys, split into chunks
    chunk_size = 999
    where_clauses = []
    for i in range(0, len(formatted_keys), chunk_size):
        chunk = formatted_keys[i : i + chunk_size]
        clause = f"{field_delimited} IN ({', '.join(chunk)})"
        where_clauses.append(clause)

    full_where_clause = " OR ".join(where_clauses)
    logging.debug(
        "Constructed WHERE clause (first 200 chars): %s",
        full_where_clause[:200],
    )

    try:
        arcpy.SelectLayerByAttribute_management("joined_lyr", "NEW_SELECTION", full_where_clause)
    except arcpy.ExecuteError:
        logging.error("Failed SelectLayerByAttribute. Check WHERE clause syntax.")
        logging.error("WHERE clause attempted: %s", full_where_clause)
        raise

    selected_count = int(arcpy.GetCount_management("joined_lyr").getOutput(0))
    if selected_count == 0:
        logging.error("No features matched the WHERE clause. Exiting script.")
        sys.exit(1)
    else:
        logging.info("Number of features selected: %d", selected_count)

    _retry_arcpy(
        arcpy.CopyFeatures_management,
        "joined_lyr",
        MATCHED_JOINED_FC,
        what="CopyFeatures matched stops",
    )
    logging.info("Filtered joined feature class created at: %s", MATCHED_JOINED_FC)

    # Release the in-memory layer so it can't hold a lock on later steps.
    arcpy.management.Delete("joined_lyr")

    return MATCHED_JOINED_FC


def update_bus_stops_ridership(current_fc: str, df_joined: pd.DataFrame, key_field: str) -> None:
    """Add ridership fields to the bus stops shapefile and update them with data from df_joined."""
    ridership_fields = [
        ("XBOARD", "DOUBLE"),
        ("XALIGHT", "DOUBLE"),
        ("XTOTAL", "DOUBLE"),
    ]

    _add_fields_with_retry(current_fc, ridership_fields)
    logging.info("Ridership fields added (if not existing).")

    # Build dictionary from the joined DataFrame
    stop_ridership_dict = {}
    for _, row in df_joined.iterrows():
        code = row[key_field] if not pd.isna(row[key_field]) else None
        if code is not None:
            stop_ridership_dict[str(code)] = {
                "XBOARD": row["XBOARDINGS"],
                "XALIGHT": row["XALIGHTINGS"],
                "XTOTAL": row["TOTAL"],
            }

    with arcpy.da.UpdateCursor(current_fc, [key_field, "XBOARD", "XALIGHT", "XTOTAL"]) as cursor:
        for r in cursor:
            code_val = str(r[0])
            if code_val in stop_ridership_dict:
                r[1] = stop_ridership_dict[code_val]["XBOARD"]
                r[2] = stop_ridership_dict[code_val]["XALIGHT"]
                r[3] = stop_ridership_dict[code_val]["XTOTAL"]
            else:
                # Should not occur if we've filtered for matched features
                r[1], r[2], r[3] = 0, 0, 0
            cursor.updateRow(r)

    logging.info("Bus stops shapefile updated with ridership data at: %s", current_fc)


def aggregate_ridership(df_joined: pd.DataFrame) -> None:
    """Aggregate ridership by the polygon join field and update the polygon layer shapefile.

    *df_joined* must already carry POLYGON_JOIN_FIELD (i.e. be the output of
    merge_ridership_and_csv, or a concatenation of such outputs).

    Also exports the aggregated data to CSV for verification.
    """
    if not POLYGON_LAYER.strip():
        logging.info("POLYGON_LAYER is empty, so aggregation steps have been skipped.")
        return

    if POLYGON_JOIN_FIELD not in df_joined.columns:
        logging.error(
            "aggregate_ridership: column '%s' not present in the joined data. "
            "Pass the merged (stop + polygon) frame, not the raw ridership export.",
            POLYGON_JOIN_FIELD,
        )
        sys.exit(1)

    # Group by the designated polygon join field, e.g. "GEOID"
    df_agg = df_joined.groupby(POLYGON_JOIN_FIELD, as_index=False).agg(
        {"XBOARDINGS": "sum", "XALIGHTINGS": "sum", "TOTAL": "sum"}
    )
    logging.info("Ridership data aggregated by %s.", POLYGON_JOIN_FIELD)

    # ─── Export aggregated ridership spreadsheet ───
    agg_polygon_csv = os.path.join(OUTPUT_FOLDER, "agg_ridership_by_polygon.csv")
    df_agg.to_csv(agg_polygon_csv, index=False)
    logging.info("Aggregated ridership by polygon exported to: %s", agg_polygon_csv)

    # Copy the source polygons so we can add fields without touching the original
    _retry_arcpy(
        arcpy.management.CopyFeatures,
        POLYGON_LAYER,
        POLYGON_WITH_RIDERSHIP_SHP,
        what="CopyFeatures polygon layer",
    )

    agg_fields = [
        ("XBOARD_SUM", "DOUBLE"),
        ("XALITE_SUM", "DOUBLE"),
        ("TOTAL_SUM", "DOUBLE"),
    ]
    _add_fields_with_retry(POLYGON_WITH_RIDERSHIP_SHP, agg_fields)
    logging.info(
        "Aggregation fields added to polygon shapefile (if not existing).",
    )

    # Build lookup dictionary for fast updates
    agg_dict = {
        row[POLYGON_JOIN_FIELD]: {
            "XBOARD_SUM": row["XBOARDINGS"],
            "XALITE_SUM": row["XALIGHTINGS"],
            "TOTAL_SUM": row["TOTAL"],
        }
        for _, row in df_agg.iterrows()
    }

    with arcpy.da.UpdateCursor(
        POLYGON_WITH_RIDERSHIP_SHP,
        [POLYGON_JOIN_FIELD, "XBOARD_SUM", "XALITE_SUM", "TOTAL_SUM"],
    ) as cursor:
        for rec in cursor:
            geoid = rec[0]
            if geoid in agg_dict:
                rec[1] = agg_dict[geoid]["XBOARD_SUM"]
                rec[2] = agg_dict[geoid]["XALITE_SUM"]
                rec[3] = agg_dict[geoid]["TOTAL_SUM"]
            else:
                rec[1], rec[2], rec[3] = 0, 0, 0
            cursor.updateRow(rec)

    logging.info(
        "Polygon shapefile updated with aggregated ridership data at: %s",
        POLYGON_WITH_RIDERSHIP_SHP,
    )


def process_stops_for_single_run(df_excel: pd.DataFrame) -> None:
    """(Helper) Original single-run flow (no splitting by route).

    Creates one shapefile for the entire network of bus stops,
    and now also exports an intermediate aggregated ridership CSV.

    Args:
        df_excel: Output of read_and_filter_ridership_data.
    """
    # Step 1: Create or identify the bus-stops feature class
    bus_stops_fc, fields_to_export = create_bus_stops_feature_class()

    # Step 2: Spatial Join (optional) → also exports CSV of bus stops (+ polygons)
    current_fc = spatial_join_bus_stops_to_polygons(bus_stops_fc, fields_to_export)

    # Step 3: Ridership (read and route-filtered in main) arrives as df_excel.

    # ─── AGGREGATE PER STOP (network-wide) ───
    # Collapse any multi-route rows down to one row per STOP_ID
    df_excel = df_excel.groupby("STOP_ID", as_index=False).agg(
        {"XBOARDINGS": "sum", "XALIGHTINGS": "sum", "TOTAL": "sum"}
    )

    # Export the intermediate aggregated ridership spreadsheet
    agg_per_stop_csv = os.path.join(OUTPUT_FOLDER, "agg_ridership_per_stop.csv")
    df_excel.to_csv(agg_per_stop_csv, index=False)
    logging.info("Aggregated ridership per stop exported to: %s", agg_per_stop_csv)

    # Step 4: Merge ridership data with CSV from spatial join
    df_joined, key_field = merge_ridership_and_csv(df_excel, fields_to_export)

    # Step 4a: Filter to matched bus stops
    filtered_fc = filter_matched_bus_stops(current_fc, df_joined, key_field)

    # Step 5: Update the bus-stops shapefile with ridership fields
    update_bus_stops_ridership(filtered_fc, df_joined, key_field)

    # Steps 6 & 7: Aggregate ridership (optional, by polygon)
    aggregate_ridership(df_joined)

    logging.info("Single-run process complete.")


def process_stops_per_route(df_excel: pd.DataFrame) -> None:
    """Per-route flow: one BusStops_<route>.shp per unique ROUTE_NAME.

    After all routes are processed, the polygon aggregation runs once over the
    concatenated per-route joined frames, so a stop served by several routes
    contributes each route's ridership to its polygon (same totals as the
    single-run collapse-then-merge path).

    Args:
        df_excel: Output of read_and_filter_ridership_data.
    """
    # Step 1: Create or identify the bus stops feature class
    bus_stops_fc, fields_to_export = create_bus_stops_feature_class()

    # Step 2: Spatial Join (Optional) -> also exports CSV
    current_fc = spatial_join_bus_stops_to_polygons(bus_stops_fc, fields_to_export)

    # Step 3: Ridership (read and route-filtered in main) arrives as df_excel.

    # Identify unique routes
    unique_routes = df_excel["ROUTE_NAME"].unique()
    logging.info("Found the following unique routes: %s", unique_routes)

    joined_frames: list[pd.DataFrame] = []

    # For each route, merge, filter, and export a shapefile
    for route in unique_routes:
        logging.info("=== Processing route: %s ===", route)
        df_route = df_excel[df_excel["ROUTE_NAME"] == route].copy()
        if df_route.empty:
            logging.warning("No ridership data for route %s. Skipping.", route)
            continue

        # Merge data
        df_joined, key_field = merge_ridership_and_csv(df_route, fields_to_export)
        if df_joined.empty:
            logging.warning(
                "No matched bus stops found for route %s. Skipping.",
                route,
            )
            continue

        # Create a route-specific feature class path
        route_output_fc = os.path.join(SHAPEFILE_DIR, f"BusStops_{route}.shp")

        matched_keys = df_joined[key_field].dropna().unique().tolist()
        if not matched_keys:
            logging.warning("No matched bus stops found. Skipping route %s.", route)
            continue

        arcpy.MakeFeatureLayer_management(current_fc, "joined_lyr_route")
        field_delimited = arcpy.AddFieldDelimiters(current_fc, key_field)

        # We have to chunk keys to avoid 'IN' clause limit
        chunk_size = 999
        where_clauses = []
        for i in range(0, len(matched_keys), chunk_size):
            chunk = matched_keys[i : i + chunk_size]
            # Quote or not quote based on field type if needed.
            # Here we'll assume string type for simplicity:
            chunk_str = ", ".join(f"'{k}'" for k in chunk)
            where_clauses.append(f"{field_delimited} IN ({chunk_str})")

        route_where_clause = " OR ".join(where_clauses)
        arcpy.SelectLayerByAttribute_management(
            "joined_lyr_route", "NEW_SELECTION", route_where_clause
        )

        selected_count = int(arcpy.GetCount_management("joined_lyr_route").getOutput(0))
        if selected_count == 0:
            logging.warning(
                "No bus stops found in FC for route %s. Skipping.",
                route,
            )
            arcpy.management.Delete("joined_lyr_route")
            continue

        _retry_arcpy(
            arcpy.CopyFeatures_management,
            "joined_lyr_route",
            route_output_fc,
            what=f"CopyFeatures {route}",
        )
        logging.info("Route-specific shapefile created at: %s", route_output_fc)

        # Release the in-memory layer so it can't hold a lock on the next iteration.
        arcpy.management.Delete("joined_lyr_route")

        # Now update ridership fields
        update_bus_stops_ridership(route_output_fc, df_joined, key_field)
        joined_frames.append(df_joined)

    # Polygon aggregation across *all* routes' matched stops.
    if joined_frames:
        aggregate_ridership(pd.concat(joined_frames, ignore_index=True))
    else:
        logging.warning("No routes produced matched stops; polygon aggregation skipped.")

    logging.info("Per-route process complete.")


# =============================================================================
# PLOTTING
# =============================================================================


def normalize_route_name(name: object) -> str:
    """Uppercase/strip a route name so ridership rows match GTFS route_short_name."""
    if name is None or (isinstance(name, float) and math.isnan(name)):
        return ""
    return str(name).strip().upper()


def _read_gtfs_table(gtfs_dir: str, filename: str, required_cols: List[str]) -> pd.DataFrame:
    """Read a GTFS table as strings; fail loud if the file or a column is missing.

    *gtfs_dir* is a GTFS feed folder or ``.zip``.
    """
    path = os.path.join(gtfs_dir, filename)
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


def build_route_shape_lookup(gtfs_dir: str, route_field: str = "route_short_name") -> tuple:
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


def load_stop_coords(gtfs_dir: str) -> pd.DataFrame:
    """Return GTFS stop coordinates keyed by gtfs_key_field() (stop_code, or stop_id for TIDES)."""
    key = gtfs_key_field()
    stops = _read_gtfs_table(gtfs_dir, "stops.txt", [key, "stop_lat", "stop_lon"])
    stops = stops.dropna(subset=[key, "stop_lat", "stop_lon"]).copy()
    stops["stop_lat"] = stops["stop_lat"].astype(float)
    stops["stop_lon"] = stops["stop_lon"].astype(float)
    stops[key] = stops[key].astype(str)
    return stops[[key, "stop_lat", "stop_lon"]]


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


def load_road_polylines(roads_fc: str) -> list:
    """Read an optional roads shapefile into bbox-indexed lon/lat polylines.

    Uses an arcpy cursor with spatial_reference=WGS84 so a projected roads layer
    is reprojected on the fly and aligns with the GTFS lon/lat geometry. Returns a
    list of (xmin, xmax, ymin, ymax, DataFrame[lon, lat]) tuples; the bbox lets
    callers cheaply filter to a route's extent before drawing. Fails loud if the
    layer is missing.
    """
    if not os.path.isfile(roads_fc) and not arcpy.Exists(roads_fc):
        logging.error("ROADS_SHAPEFILE set but not found: %s", roads_fc)
        sys.exit(1)

    sr = arcpy.SpatialReference(4326)
    indexed: list = []
    with arcpy.da.SearchCursor(roads_fc, ["SHAPE@"], spatial_reference=sr) as cursor:
        for (geom,) in cursor:
            if geom is None:
                continue
            for part in geom:
                pts = [(pnt.X, pnt.Y) for pnt in part if pnt is not None]
                if len(pts) < 2:
                    continue
                df = pd.DataFrame(pts, columns=["lon", "lat"])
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
    """Return the RIDERSHIP_BINS color for a ridership *value* (half-open bins)."""
    for lower, upper, color, _label in RIDERSHIP_BINS:
        if lower <= value < upper:
            return color
    return RIDERSHIP_BINS[-1][2]


def plot_route_ridership(
    route_label: str,
    stops_df: pd.DataFrame,
    polylines: List[pd.DataFrame],
    value_name: str,
    out_path: str,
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
    ax.scatter(
        stops_df["lon"],
        stops_df["lat"],
        c=stops_df["value"].map(color_for_value),
        s=PLOT_MARKER_SIZE,
        edgecolor="black",
        linewidth=0.3,
        zorder=3,
    )

    # Keep lon/lat visually square at this latitude so "up" reads as north
    ax.set_aspect(1.0 / math.cos(math.radians(center_lat)))

    # North indicator drawn as a single point-sized text glyph (up-arrow over N).
    # A text glyph scales with fontsize (points), not with the axes box, so it
    # keeps its shape on wide, short east–west route extents where the previous
    # axes-fraction arrow got vertically squashed.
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


def generate_route_plots(ridership: pd.DataFrame) -> None:
    """Render per-route boardings and alightings maps from GTFS shapes.

    Fails loud (sys.exit(1)) if BUS_STOPS_INPUT is not a GTFS folder/.zip/stops.txt or
    if a required GTFS file is missing. Routes with no matching shape or no matching
    stop coordinates are skipped and reported, not silently dropped.

    Args:
        ridership: Output of read_and_filter_ridership_data (route-level rows).
    """
    gtfs_dir = resolve_gtfs_dir(BUS_STOPS_INPUT)
    if gtfs_dir is None:
        logging.error(
            "DRAW_PLOTS is True but BUS_STOPS_INPUT is not a GTFS folder, .zip or stops.txt. "
            "Point BUS_STOPS_INPUT at a GTFS feed folder or .zip to enable plotting."
        )
        sys.exit(1)

    os.makedirs(PLOT_DIR, exist_ok=True)

    route_field = "route_id" if RIDERSHIP_SOURCE == "tides" else "route_short_name"
    name_to_polylines, name_to_color = build_route_shape_lookup(gtfs_dir, route_field)
    stop_coords = load_stop_coords(gtfs_dir)
    stop_key = gtfs_key_field()

    # Optional roads basemap, read once and reused (bbox-filtered per route).
    roads_indexed = load_road_polylines(ROADS_SHAPEFILE) if ROADS_SHAPEFILE.strip() else None

    # Route-level ridership (before the network-wide per-stop collapse used elsewhere)
    ridership["STOP_ID"] = ridership["STOP_ID"].astype(str)
    ridership = ridership.groupby(["ROUTE_NAME", "STOP_ID"], as_index=False).agg(
        {"XBOARDINGS": "sum", "XALIGHTINGS": "sum"}
    )

    plotted = 0
    skipped: list[str] = []
    for route_name, grp in ridership.groupby("ROUTE_NAME"):
        norm = normalize_route_name(route_name)
        polylines = name_to_polylines.get(norm)
        if not polylines:
            skipped.append(str(route_name))
            continue

        route_color = name_to_color.get(norm) if USE_GTFS_ROUTE_COLOR else None

        merged = grp.merge(stop_coords, left_on="STOP_ID", right_on=stop_key, how="inner")
        if merged.empty:
            logging.warning("Route %s: no GTFS stop coordinates matched; skipping.", route_name)
            skipped.append(str(route_name))
            continue

        safe = str(route_name).strip().replace(os.sep, "_").replace(" ", "_")
        for value_col, value_name in (("XBOARDINGS", "Boardings"), ("XALIGHTINGS", "Alightings")):
            stops_df = pd.DataFrame(
                {
                    "lon": merged["stop_lon"].to_numpy(),
                    "lat": merged["stop_lat"].to_numpy(),
                    "value": merged[value_col].astype(float).to_numpy(),
                }
            )
            out_path = os.path.join(PLOT_DIR, f"route_{safe}_{value_name.lower()}.png")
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
    Captures UPPER_SNAKE_CASE globals holding simple scalar/sequence values.
    """
    g = globals()
    lines: list[str] = []
    for name in sorted(g):
        if name.startswith("_") or name != name.upper():
            continue
        val = g[name]
        if isinstance(val, (str, int, float, bool, list, tuple, type(None))):
            lines.append(f"{name} = {val!r}")
    return "\n".join(lines)


def write_run_log(output_folder: str) -> bool:
    """Write a run log of the configuration into *output_folder*.

    When the script's source is readable, the config block is captured verbatim.
    Otherwise (e.g. a Jupyter kernel with no __file__) it falls back to a live
    snapshot of the config globals so a run still produces a configuration record.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = Path(output_folder) / "stops_ridership_joiner_arcpy_runlog.txt"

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
        "STOPS RIDERSHIP JOINER (ARCPY) RUN LOG",
        "=" * 72,
        f"Run timestamp:    {_dt.datetime.now().isoformat(timespec='seconds')}",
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
    """Main entry point for the script.

    Either processes all routes at once (creating a single shapefile) or splits
    by route (creating multiple shapefiles), depending on SPLIT_BY_ROUTE.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        validate_ridership_settings()
    except ValueError as exc:
        logging.error("%s", exc)
        return 2

    # Placeholder guard: refuse to run (and create nothing) if any path constant
    # the chosen RIDERSHIP_SOURCE reads is still at its shipped default.
    # POLYGON_LAYER = "" is a valid opt-out and is not flagged.
    unused = _UNUSED_PATHS[RIDERSHIP_SOURCE]
    still_default = [
        name
        for name, default in _PLACEHOLDER_PATHS.items()
        if name not in unused and globals()[name] == default
    ]
    if still_default:
        logging.warning(
            "File paths are still set to their defaults: %s. Update them in the "
            "CONFIGURATION section before running.",
            ", ".join(still_default),
        )
        return 2

    # Read the ridership first, so a bad ridership input stops the run before
    # any folder is created or geoprocessing runs.
    logging.info("RIDERSHIP_SOURCE = %s.", RIDERSHIP_SOURCE)
    ridership = read_and_filter_ridership_data()

    for folder in (OUTPUT_FOLDER, SHAPEFILE_DIR):
        os.makedirs(folder, exist_ok=True)

    if not SPLIT_BY_ROUTE:
        logging.info("SPLIT_BY_ROUTE = False. Running single shapefile process.")
        process_stops_for_single_run(ridership.copy())
    else:
        logging.info("SPLIT_BY_ROUTE = True. Creating one shapefile per route.")
        process_stops_per_route(ridership.copy())

    # Per-route ridership maps (independent of SPLIT_BY_ROUTE).
    if DRAW_PLOTS:
        logging.info("DRAW_PLOTS = True. Generating per-route ridership maps.")
        generate_route_plots(ridership.copy())

    if not write_run_log(OUTPUT_FOLDER) and REQUIRE_RUN_LOG:
        logging.error(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to "
            "suppress this error when a sidecar file is genuinely impossible."
        )
        return 1

    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
