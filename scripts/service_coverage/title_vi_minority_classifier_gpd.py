"""Tag GTFS routes as minority or non-minority, and stops by area, for Title VI monitoring.

Reads native ACS block groups (2019–2023 by default) or a prepared layer and GTFS. It
first finds the minority share of the transit service area: the residents within
``BUFFER_MILES`` of a stop, every block in the layer, or a polygon you supply. Each Census
area at ``GEOGRAPHY_LEVEL`` (block group by default) whose minority share exceeds that figure
is predominantly minority.

Routes: under ``ROUTE_METHOD = "revenue_miles"``, the test FTA Circular 4702.1B gives for
service monitoring, a route is minority when at least ``ROUTE_MINORITY_MILE_SHARE`` (1/3) of
its revenue miles, weighted by trips, lie in predominantly minority areas. Under
``"stop_catchment"``, a route is minority when the residents near its stops have a higher
minority share than the service area. The circular defines no "minority stop", so a stop
is tagged by area: under ``STOP_METHOD = "containing_area"`` it is a minority-area stop
when it sits in a predominantly minority area; under ``"stop_catchment"``, when the
residents near it have a higher minority share than the service area. The tags are
comparison groups for monitoring, not findings; each row keeps its GTFS keys, a True/False
flag (blank when unclassified) and the basis of its tag, Census vintage and file included.

Streets often form the boundary between Census areas, and GTFS shapes and stops seldom sit
exactly on it, so each route segment and each stop is judged by a strip or circle of
``BOUNDARY_TOLERANCE_FT`` around it: a street on a boundary splits its miles between the
two sides, and a stop is in a minority area when minority areas cover at least half of its
circle. Residents within a buffer are counted in proportion to the share of each block.

Inputs
------
- GTFS feed folder or ``.zip``: routes, trips, stop_times and stops (shapes optional;
  trips without one are traced stop to stop).
- Folder of five-year ACS B03002 downloads and matching TIGER/Line block groups,
  or a prepared polygon layer (.shp, zipped shapefile or .gpkg) with counts.

Outputs
-------
- ``minority_routes.csv``: per route, revenue miles and their share in minority areas,
  residents near its stops and their minority share, and ``is_minority_route``.
- ``minority_area_stops.csv``: per stop, the routes serving it, the minority share of its
  circle and of the residents near it, and ``is_minority_area_stop``.
- ``minority_areas.csv``: per Census area, population, minority share and its flag.
- ``title_vi_minority_classification.gpkg``: the same as map layers, plus the service area.
- ``title_vi_minority_classifier_runlog.txt``: run log with the verbatim CONFIGURATION.

Limitations
-----------
- Prepared layers that allocate tract totals to blocks lose within-tract variation.
  Direct ACS inputs preserve the published differences between block groups.
- Route ridership surveys, which the circular lets agencies use alongside Census data,
  are not read. frequencies.txt is not expanded; each trips.txt row counts once.
- Trips are picked by service_id, not date; left empty, every service_id counts once.

See Also:
    - ``uscensus_tiger_join_gpd.py``
    - ``gtfs_service_demographics_gpd.py``

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass the matching CLI flags) and run
from a shell or a Jupyter notebook.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sys
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, List, NamedTuple, Optional

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from pyproj import CRS
from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry
from shapely.ops import substring

# =============================================================================
# CONFIGURATION
# =============================================================================

CONFIG_BEGIN_MARKER: str = "# === BEGIN CONFIG ==="
CONFIG_END_MARKER: str = "# === END CONFIG ==="

# === BEGIN CONFIG ===

# GTFS feed: a folder of .txt files or the published .zip.
GTFS_PATH: Path = Path(r"Path\To\Your\GTFS_Folder")  # ←–– change me

# Default: one folder with ACSDT5Y2023.B03002-Data.csv and tl_2023_SS_bg.zip
# for each state. Original Census ZIPs work too. Select all block groups served.
# Alternatively point to a prepared .shp, zipped shapefile or .gpkg with counts.
CENSUS_BLOCKS_PATH: Path = Path(r"Path\To\Your\ACS_Block_Groups")  # ←–– change me

# Fairfax Connector 2026–2029 Title VI Program, section 3.3, footnote 22.
# Applies only to the five-year ACS folder. Other agencies can change the end year.
ACS_END_YEAR: int = 2023

OUTPUT_DIR: Path = Path(r"Path\To\Your\Output_Folder")  # ←–– change me

# When CENSUS_BLOCKS_PATH is a .zip holding several shapefiles, the one to use.
CENSUS_ZIP_MEMBER: Optional[str] = None

# Prepared layers only. The defaults match uscensus_tiger_join_gpd.py; the
# ArcPy version (uscensus_tiger_join_arcpy.py) writes POP_TOT and MINOR_CNT instead.
# "minority" there is everyone except non-Hispanic white alone residents.
BLOCK_ID_FIELD: str = "GEOID20"  # 15-digit block GEOID (TIGER/Line)
POPULATION_FIELD: str = "total_pop"
MINORITY_FIELD: str = "minority"

# Optional label for prepared layers (e.g. "2020 Census DHC P9"). The folder
# workflow records the ACS period from the selected release automatically.
CENSUS_VINTAGE: str = ""

# Census areas that are tested against the service area: "block_group", "tract", or
# "block" (the layer's own polygons). Blocks are dissolved into block groups or tracts
# by GEOID. The circular names blocks, block groups and traffic analysis zones.
GEOGRAPHY_LEVEL: str = "block_group"

# How the transit service area, whose minority share every area is compared with, is
# drawn:
#   "stop_buffer"  → everything within BUFFER_MILES of a stop served by the selected trips.
#   "census_layer" → every block in CENSUS_BLOCKS_PATH (e.g. the jurisdictions served).
#   "polygon"      → the polygon(s) in SERVICE_AREA_PATH (e.g. an adopted service area).
SERVICE_AREA_METHOD: str = "stop_buffer"
SERVICE_AREA_PATH: Optional[Path] = None  # .shp, zipped shapefile or .gpkg

# Walk distance around stops, in miles: the "stop_buffer" service area and every
# "stop_catchment" test. BUFFER_MILES_BY_ROUTE_TYPE sets other distances by GTFS
# route_type, e.g. {1: 0.5, 2: 0.5} for half a mile around subway and rail stations;
# a stop served by several route types takes the largest distance.
BUFFER_MILES: float = 0.25
BUFFER_MILES_BY_ROUTE_TYPE: dict[int, float] = {}

# Route test:
#   "revenue_miles"  → minority when at least ROUTE_MINORITY_MILE_SHARE of the route's
#                      revenue miles (each trip's path length, summed) lie in
#                      predominantly minority areas. FTA C 4702.1B's definition.
#   "stop_catchment" → minority when residents within the buffer of the route's stops
#                      have a higher minority share than the service area.
ROUTE_METHOD: str = "revenue_miles"
ROUTE_MINORITY_MILE_SHARE: float = 1 / 3

# Stop test:
#   "containing_area" → minority when predominantly minority areas cover at least half
#                       of the circle of BOUNDARY_TOLERANCE_FT around the stop.
#   "stop_catchment"  → minority when residents within the stop's buffer have a higher
#                       minority share than the service area.
STOP_METHOD: str = "containing_area"

# Half-width, in feet, of the strip around each route segment (and radius of the circle
# around each stop) used to decide which Census areas it lies in. Wide enough to take in
# both sides of a street that forms a boundary, so its miles split between them. 0 uses
# the exact line and point, which puts a boundary street on whichever side its GTFS shape
# happens to fall.
BOUNDARY_TOLERANCE_FT: float = 100.0

# Optional service_id filter (values from trips.txt). Leave empty to use every trip in
# the feed; revenue miles then combine all service days.
SERVICE_IDS_TO_INCLUDE: List[str] = []

# Routes to leave out (route_id or route_short_name), e.g. non-revenue or event routes.
ROUTES_TO_EXCLUDE: List[str] = []

# Projected CRS used for distances and areas (feet or metre units both work).
# Default: Maryland State Plane, US feet (DC region). None = the feed's UTM zone.
PROJECTED_CRS: Optional[str] = "EPSG:2248"

# Output names (written inside OUTPUT_DIR). Set GEOPACKAGE_FILENAME to None to skip the
# map layers.
ROUTES_FILENAME: str = r"minority_routes.csv"
STOPS_FILENAME: str = r"minority_area_stops.csv"
AREAS_FILENAME: str = r"minority_areas.csv"
GEOPACKAGE_FILENAME: Optional[str] = r"title_vi_minority_classification.gpkg"
RUN_LOG_FILENAME: str = r"title_vi_minority_classifier_runlog.txt"

# When True, a failed run-log write aborts the script so no output is left without its
# configuration record. Set False only for read-only destinations.
REQUIRE_RUN_LOG: bool = True

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

#: GEOID digits that name each area level (state 2 + county 3 + tract 6 + block group 1).
GEOID_DIGITS: dict[str, int] = {"block": 15, "block_group": 12, "tract": 11}
SERVICE_AREA_METHODS: tuple[str, ...] = ("stop_buffer", "census_layer", "polygon")
ROUTE_METHODS: tuple[str, ...] = ("revenue_miles", "stop_catchment")
STOP_METHODS: tuple[str, ...] = ("containing_area", "stop_catchment")

CLASS_MINORITY: str = "minority"
CLASS_NON_MINORITY: str = "non-minority"
CLASS_NO_RESIDENTS: str = "no residents"
CLASS_UNCLASSIFIED: str = "unclassified"
#: Stop classifications. FTA C 4702.1B defines minority routes but not minority stops,
#: so a stop is named by the area it serves.
CLASS_MINORITY_AREA: str = "minority area"
CLASS_NON_MINORITY_AREA: str = "non-minority area"

#: Area categories that route miles and stop circles are split between. An area with no
#: residents is not predominantly minority; it is kept apart only to be reported.
CAT_MINORITY: str = "minority"
CAT_NON_MINORITY: str = "non_minority"
CAT_NO_RESIDENTS: str = "no_residents"
CAT_OUTSIDE: str = "outside"
CATEGORIES: tuple[str, ...] = (CAT_MINORITY, CAT_NON_MINORITY, CAT_NO_RESIDENTS)

#: Route paths are cut into pieces of about this length (feet) before the strip test, so
#: a path that doubles back over itself still counts every mile.
PIECE_LENGTH_FT: float = 500.0
#: Share of a route's miles outside the Census layer above which a warning is logged.
OUTSIDE_WARN_SHARE: float = 0.05
#: Stop circle shares are compared at this many decimals. GTFS coordinates carry about a
#: millimetre of rounding, which would otherwise put a stop on a boundary at 0.49998 or
#: 0.50002 of its circle at random instead of the 0.5 the "at least half" rule expects.
SHARE_DECIMALS: int = 3
FEET_PER_MILE: float = 5280.0
#: Shapefile parts read into the Census layer's fingerprint (the .dbf holds the counts).
SHAPEFILE_PARTS: tuple[str, ...] = (".shp", ".shx", ".dbf", ".prj", ".cpg")
#: Hex digits of SHA-256 kept as the fingerprint.
FINGERPRINT_DIGITS: int = 12

SOURCE_SHAPES: str = "shapes.txt"
SOURCE_STOPS: str = "stop-to-stop"

PLACEHOLDER_PATHS: frozenset[Path] = frozenset(
    {
        Path(r"Path\To\Your\GTFS_Folder"),
        Path(r"Path\To\Your\ACS_Block_Groups"),
        Path(r"Path\To\Your\blocks_plus_data.shp"),
        Path(r"Path\To\Your\Output_Folder"),
    }
)


class ConfigurationError(ValueError):
    """A setting is invalid. Reported without a traceback, with exit code 2."""


# =============================================================================
# REUSABLE FUNCTIONS (copied verbatim from utils/; see CONTRIBUTING.md)
# =============================================================================


class ServiceSelectionError(ValueError):
    """A requested GTFS service_id is not used by any trip in the feed.

    A configuration problem rather than a crash: callers report it without a
    traceback and exit with code 2.
    """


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


def stop_pattern_id(stop_ids: Iterable[object]) -> str:
    """Return a short text ID for an ordered stop pattern that is stable across runs.

    Python's built-in ``hash()`` is salted per process, so it gives the same
    pattern a different value on every run. This SHA-1 digest gives the same
    ID for the same stop sequence on every run, in every feed, and in every
    script that copies this helper, so outputs from different runs can be
    matched up by pattern.

    Args:
        stop_ids: Ordered ``stop_id`` values for one trip pattern. Order
            matters: the reversed sequence gets a different ID. Values are
            coerced to ``str``, so ``1`` and ``"1"`` give the same ID.

    Returns:
        The first 8 lowercase hex characters of the digest, e.g.
        ``"3f9a1c2e"``. Write it to Excel as text, not as a number.
    """
    # JSON-encode the list so a stop_id containing a separator can't collide
    # with a different split of the same characters (["a,b"] vs ["a", "b"]).
    payload = json.dumps([str(stop_id) for stop_id in stop_ids])
    return hashlib.sha1(payload.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]


def select_trips_by_service(
    trips_df: pd.DataFrame,
    service_ids: Sequence[str],
    *,
    default_service_ids: Sequence[str] = (),
) -> pd.DataFrame:
    """Return the trips that run on *service_ids*; every trip when it is empty.

    Warns when *service_ids* still equals *default_service_ids* (the calling
    script's shipped default), so an unedited default is noticed, and warns that an
    empty selection combines every service day.

    Args:
        trips_df: Parsed ``trips.txt`` (needs a ``service_id`` column).
        service_ids: The service_id values to keep. Empty keeps every trip.
        default_service_ids: The calling script's default, used only for the warning.

    Returns:
        The trips whose ``service_id`` is in *service_ids*.

    Raises:
        ServiceSelectionError: If a requested service_id is used by no trip. The
            message lists the feed's service_ids with their trip counts.
    """
    wanted = [str(s).strip() for s in service_ids if str(s).strip()]
    if not wanted:
        logging.warning(
            "No service_id selected: using every trip in the feed, all service days "
            "combined. Set SERVICE_IDS_TO_INCLUDE to analyze a single service day."
        )
        return trips_df
    defaults = [str(s).strip() for s in default_service_ids]
    if defaults and wanted == defaults:
        logging.warning(
            "SERVICE_IDS_TO_INCLUDE is still the default %s. Check it against calendar.txt "
            "and change it if this feed uses other service_ids or you want another day.",
            wanted,
        )
    trip_service = trips_df["service_id"].astype(str).str.strip()
    counts = trip_service.value_counts().sort_index()
    missing = [s for s in wanted if s not in counts.index]
    if missing:
        available = ", ".join(f"{sid} ({n} trips)" for sid, n in counts.items())
        raise ServiceSelectionError(
            f"service_id(s) {missing} are not used by any trip in trips.txt. This feed's "
            f"service_ids: {available}. Set SERVICE_IDS_TO_INCLUDE to the service day to "
            "analyze (calendar.txt shows which days each service_id runs)."
        )
    kept = trips_df[trip_service.isin(wanted)]
    logging.info("Service filter %s: trips %d -> %d.", wanted, len(trips_df), len(kept))
    return kept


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


# =============================================================================
# FUNCTIONS — inputs
# =============================================================================


def route_label(route_short_name: object, route_id: object) -> str:
    """Return the display label for a route: its short name, else its route_id."""
    short = "" if pd.isna(route_short_name) else str(route_short_name).strip()
    return short if short else str(route_id).strip()


def natural_sort_key(label: str) -> str:
    """Return a sort key that orders embedded numbers numerically ("2" < "10")."""
    return re.sub(r"\d+", lambda m: m.group().zfill(8), label)


def parse_route_type(value: object) -> Optional[int]:
    """Return a GTFS route_type as an int, or None when it is blank or not a number."""
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def resolve_projected_crs(crs: Optional[str], sample: gpd.GeoSeries) -> CRS:
    """Return the projected CRS for distances and areas.

    Args:
        crs: A projected CRS string, or ``None`` to use the UTM zone of *sample*.
        sample: WGS 84 geometries of the feed, used only when *crs* is ``None``.

    Raises:
        ConfigurationError: If the CRS is geographic (degrees cannot measure feet).
    """
    target = CRS.from_user_input(crs) if crs else CRS.from_user_input(sample.estimate_utm_crs())
    if not target.is_projected:
        raise ConfigurationError(
            f"PROJECTED_CRS {crs!r} is not a projected CRS; distances need one."
        )
    return target


def crs_unit_to_feet(crs: CRS) -> float:
    """Return how many feet one unit of *crs*'s x axis spans."""
    return crs.axis_info[0].unit_conversion_factor / 0.3048


def validate_settings(
    *,
    geography_level: str,
    service_area_method: str,
    service_area_path: Optional[Path],
    buffer_miles: float,
    buffer_miles_by_route_type: Mapping[int, float],
    route_method: str,
    route_minority_mile_share: float,
    boundary_tolerance_ft: float,
    stop_method: str,
) -> None:
    """Check the method settings before any input is read.

    Raises:
        ConfigurationError: Naming the first setting that is not valid.
    """
    choices = {
        "GEOGRAPHY_LEVEL": (geography_level, tuple(GEOID_DIGITS)),
        "SERVICE_AREA_METHOD": (service_area_method, SERVICE_AREA_METHODS),
        "ROUTE_METHOD": (route_method, ROUTE_METHODS),
        "STOP_METHOD": (stop_method, STOP_METHODS),
    }
    for setting, (value, allowed) in choices.items():
        if value not in allowed:
            raise ConfigurationError(
                f"{setting} must be one of {', '.join(allowed)}; got {value!r}."
            )
    if service_area_method == "polygon" and not service_area_path:
        raise ConfigurationError(
            'SERVICE_AREA_METHOD is "polygon" but SERVICE_AREA_PATH is not set.'
        )
    distances = {"BUFFER_MILES": buffer_miles}
    distances.update(
        {f"BUFFER_MILES_BY_ROUTE_TYPE[{k}]": v for k, v in buffer_miles_by_route_type.items()}
    )
    for setting, value in distances.items():
        if not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
            raise ConfigurationError(f"{setting} must be a positive number of miles; got {value}.")
    if not (0 < route_minority_mile_share <= 1):
        raise ConfigurationError(
            f"ROUTE_MINORITY_MILE_SHARE must be above 0 and at most 1; got "
            f"{route_minority_mile_share}."
        )
    if not (math.isfinite(boundary_tolerance_ft) and boundary_tolerance_ft >= 0):
        raise ConfigurationError(
            f"BOUNDARY_TOLERANCE_FT must be zero or a positive number; got {boundary_tolerance_ft}."
        )


def read_polygon_layer(
    path: Path, label: str, zip_member: Optional[str] = None
) -> gpd.GeoDataFrame:
    """Read a polygon layer (.shp, zipped shapefile or .gpkg) that has a CRS.

    Args:
        path: The layer to read.
        label: What the layer is, for messages (e.g. ``"Census layer"``).
        zip_member: Shapefile to use when *path* is a zip holding several.

    Returns:
        The polygon features, invalid geometries repaired.

    Raises:
        OSError: If *path* does not exist.
        ValueError: If it cannot be read, has no CRS, or has no polygons.
    """
    text_path = str(path)
    if not os.path.exists(text_path):
        raise OSError(f"The {label} '{text_path}' does not exist.")
    if text_path.lower().endswith((".shp", ".zip")):
        layer = load_shapefile(text_path, member=zip_member or None)
    else:
        try:
            layer = gpd.read_file(text_path)
        except Exception as exc:  # noqa: BLE001 - GDAL raises several unrelated types
            raise ValueError(f"Could not read the {label} '{text_path}': {exc}") from exc
    if layer.crs is None:
        raise ValueError(
            f"The {label} '{text_path}' has no coordinate reference system (a shapefile "
            "needs its .prj file). Define the projection in GIS and export it again."
        )
    geometry = layer.geometry
    usable = (
        geometry.notna() & ~geometry.is_empty & geometry.geom_type.isin(["Polygon", "MultiPolygon"])
    )
    n_dropped = int((~usable).sum())
    if n_dropped:
        logging.warning("%s: skipped %d feature(s) that are not polygons.", label, n_dropped)
    layer = layer[usable].reset_index(drop=True)
    if layer.empty:
        raise ValueError(f"The {label} '{text_path}' has no polygon features.")
    geoms = layer.geometry.to_numpy()
    invalid = ~shapely.is_valid(geoms)
    if invalid.any():
        geoms[invalid] = shapely.make_valid(geoms[invalid], method="structure")
        layer = layer.set_geometry(gpd.GeoSeries(geoms, index=layer.index, crs=layer.crs))
        logging.info("%s: repaired %d invalid polygon(s).", label, int(invalid.sum()))
    return layer


def normalize_geoids(ids: pd.Series) -> pd.Series:
    """Return GEOIDs as text, dropping a ``…US`` prefix (``1000000US110010001001001``)."""
    return ids.astype(str).str.strip().str.replace(r"^.*US", "", regex=True)


def assign_area_ids(geoids: pd.Series, level: str) -> pd.Series:
    """Return the id of the area at *level* that holds each block.

    Args:
        geoids: Normalized block GEOIDs (see :func:`normalize_geoids`).
        level: A key of ``GEOID_DIGITS``. ``"block"`` keeps each polygon as its own area,
            so any unique id works.

    Raises:
        ConfigurationError: If a coarser level is asked for and a GEOID is too short to
            name it (e.g. a block-group layer read at ``"block_group"`` works, but not a
            tract layer).
    """
    if level == "block":
        return geoids
    digits = GEOID_DIGITS[level]
    bad = ~geoids.str.fullmatch(rf"\d{{{digits},}}")
    if bad.any():
        examples = ", ".join(geoids[bad].head(3))
        raise ConfigurationError(
            f'GEOGRAPHY_LEVEL "{level}" needs GEOIDs of at least {digits} digits in '
            f"BLOCK_ID_FIELD, but {int(bad.sum())} value(s) are not (e.g. {examples}). "
            'Point BLOCK_ID_FIELD at the block GEOID, or use GEOGRAPHY_LEVEL "block".'
        )
    return geoids.str[:digits]


class AcsBlockGroups(NamedTuple):
    """One native block-group layer and its source information for both GTFS scenarios."""

    layer: gpd.GeoDataFrame
    vintage: str
    source: str
    fingerprint: str


def _read_b03002(path: Path, year: int) -> pd.DataFrame:
    """Read the estimate columns from a data.census.gov CSV or its original ZIP."""
    if not path.name.upper().startswith(f"ACSDT5Y{year}.B03002"):
        raise ConfigurationError(f"Expected ACSDT5Y{year}.B03002, found {path.name}.")
    pattern = rf"ACSDT5Y{year}\.B03002-Data(?: \(\d+\))?\.csv"
    columns = ["GEO_ID", "B03002_001E", "B03002_003E"]
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as archive:
                files = [
                    name
                    for name in archive.namelist()
                    if re.fullmatch(pattern, Path(name).name, re.I)
                ]
                if len(files) != 1:
                    raise ConfigurationError(
                        f"{path.name} must contain one ACSDT5Y{year}.B03002-Data.csv."
                    )
                with archive.open(files[0]) as stream:
                    data = pd.read_csv(stream, dtype=str, usecols=columns, encoding="utf-8-sig")
        except zipfile.BadZipFile as exc:
            raise ConfigurationError(f"Invalid Census ZIP: {path}") from exc
    else:
        if not re.fullmatch(pattern, path.name, re.I):
            raise ConfigurationError(f"Expected ACSDT5Y{year}.B03002-Data.csv, found {path.name}.")
        data = pd.read_csv(path, dtype=str, usecols=columns, encoding="utf-8-sig")

    # Census downloads may include a descriptive row below the machine-readable names.
    if not data.empty and str(data.iloc[0]["GEO_ID"]).strip() == "Geography":
        data = data.iloc[1:]
    ids = data["GEO_ID"].str.strip()
    if data.empty or not ids.str.fullmatch(r"1500000US[0-9]{12}", na=False).all():
        raise ConfigurationError(
            f"{path.name}: select Census block groups (1500000US + 12 digits)."
        )
    total = pd.to_numeric(data["B03002_001E"], errors="coerce")
    white = pd.to_numeric(data["B03002_003E"], errors="coerce")
    valid = np.isfinite(total) & np.isfinite(white) & (white >= 0) & (white <= total)
    if not valid.all():
        raise ConfigurationError(
            f"{path.name}: invalid B03002 total or non-Hispanic White alone estimate "
            f"for {ids[~valid].iloc[0]}. Check missing or suppressed values."
        )
    return pd.DataFrame({"GEOID": ids.str[-12:], "total_pop": total, "minority": total - white})


def read_acs_block_groups(folder: Path, year: int) -> AcsBlockGroups:
    """Join native five-year B03002 estimates directly to matching TIGER block groups.

    The table selection defines the study area, so a county download can use a
    statewide shapefile. Refuse duplicate records and missing geometries.
    """
    files = sorted(p for p in folder.iterdir() if p.is_file() and not p.name.startswith("."))
    tables = [
        p for p in files if re.fullmatch(r"ACS.*\.B03002(?:-Data.*\.csv|.*\.zip)", p.name, re.I)
    ]
    shapes = [p for p in files if re.fullmatch(r"tl_\d{4}_\d{2}_bg\.(zip|shp)", p.name, re.I)]
    if not tables or not shapes:
        raise ConfigurationError(
            f"{folder}: supply ACSDT5Y{year}.B03002-Data.csv (or its ZIP) and "
            f"tl_{year}_SS_bg.zip (or extracted shapefile) for each state."
        )
    counts = pd.concat([_read_b03002(p, year) for p in tables], ignore_index=True)
    if counts["GEOID"].duplicated().any():
        raise ConfigurationError("Duplicate B03002 block groups. Keep one copy per GEOID.")
    polygons = []
    for path in shapes:
        if not path.name.lower().startswith(f"tl_{year}_"):
            raise ConfigurationError(
                f"{path.name}: use {year} TIGER block groups with this ACS release."
            )
        layer = read_polygon_layer(path, "TIGER block groups")
        if "GEOID" not in layer:
            raise ConfigurationError(f"{path.name}: missing TIGER block-group GEOID.")
        layer["GEOID"] = layer["GEOID"].astype(str).str.strip()
        if not layer["GEOID"].str.fullmatch(r"[0-9]{12}").all():
            raise ConfigurationError(f"{path.name}: expected a 12-digit block-group GEOID.")
        polygons.append(layer[["GEOID", "geometry"]].to_crs(4326))
    boundaries = pd.concat(polygons, ignore_index=True)
    if boundaries["GEOID"].duplicated().any():
        raise ConfigurationError("Duplicate TIGER block groups. Keep one boundary file per state.")
    missing = counts.loc[~counts["GEOID"].isin(boundaries["GEOID"]), "GEOID"]
    if not missing.empty:
        raise ConfigurationError(
            f"No TIGER polygon for {len(missing)} ACS block groups, e.g. {missing.iloc[0]}."
        )
    selected = boundaries["GEOID"].str[:5].isin(counts["GEOID"].str[:5])
    omitted = selected & ~boundaries["GEOID"].isin(counts["GEOID"])
    if omitted.any():
        logging.warning(
            "B03002 omits %d block groups in selected counties. They are outside coverage.",
            int(omitted.sum()),
        )
    joined = boundaries.merge(counts, on="GEOID", how="inner", validate="one_to_one")
    sources = tables + shapes
    fingerprints = "|".join(file_fingerprint(p) for p in sources)
    return AcsBlockGroups(
        joined,
        f"ACS {year - 4}-{year} 5-year B03002",
        ", ".join(p.name for p in sources),
        hashlib.sha256(fingerprints.encode()).hexdigest()[:FINGERPRINT_DIGITS],
    )


def load_census_blocks(
    path: Path,
    crs: CRS,
    *,
    id_field: str,
    population_field: str,
    minority_field: str,
    geography_level: str,
    zip_member: Optional[str] = None,
    layer: gpd.GeoDataFrame | None = None,
) -> gpd.GeoDataFrame:
    """Read the Census block layer and project it to *crs*.

    Args:
        path: The block layer from uscensus_tiger_join_gpd.py.
        crs: The projected CRS distances and areas are measured in.
        id_field: Block GEOID field.
        population_field: Total population field.
        minority_field: Minority population field.
        geography_level: Area level the blocks are grouped into (``GEOID_DIGITS`` key).
        zip_member: Shapefile to use when *path* is a zip holding several.
        layer: Optional already joined Census polygons, reused for both feeds.

    Returns:
        GeoDataFrame with ``geoid``, ``area_id``, ``pop``, ``minority`` and geometry.

    Raises:
        OSError: If *path* does not exist.
        ConfigurationError: If a named field is missing or the GEOIDs cannot name the
            requested area level.
        ValueError: If the layer cannot be read or has no polygons.
    """
    if layer is None:
        layer = read_polygon_layer(path, "Census layer", zip_member)
    missing = [f for f in (id_field, population_field, minority_field) if f not in layer.columns]
    if missing:
        fields = ", ".join(str(c) for c in layer.columns if c != layer.geometry.name)
        raise ConfigurationError(
            f"The Census layer '{path}' has no field(s) {missing}. Its fields are: {fields}. "
            "Set BLOCK_ID_FIELD, POPULATION_FIELD and MINORITY_FIELD to its names. If it "
            "has no minority count, rerun uscensus_tiger_join_gpd.py with the P9 table."
        )
    pop = pd.to_numeric(layer[population_field], errors="coerce")
    minority = pd.to_numeric(layer[minority_field], errors="coerce")
    n_bad = int((pop.isna() | minority.isna()).sum())
    if n_bad:
        logging.warning(
            "%d block(s) have a blank or non-numeric %s or %s; counted as 0.",
            n_bad,
            population_field,
            minority_field,
        )
    pop = pop.fillna(0.0).clip(lower=0.0)
    minority = minority.fillna(0.0).clip(lower=0.0)
    # Split tract counts carry fractions, so allow half a person of rounding.
    over = minority > pop + 0.5
    if over.any():
        logging.warning(
            "%d block(s) have more minority residents than residents; capped at the "
            "population. Check %s and %s.",
            int(over.sum()),
            minority_field,
            population_field,
        )
    minority = minority.where(minority <= pop, pop)

    geoids = normalize_geoids(layer[id_field])
    n_dupes = int(geoids.duplicated().sum())
    if n_dupes:
        logging.warning(
            "%d block GEOID(s) appear more than once in the Census layer; their polygons "
            "and counts are all used. Check that no county was merged in twice.",
            n_dupes,
        )
    blocks = gpd.GeoDataFrame(
        {
            "geoid": geoids.to_numpy(),
            "area_id": assign_area_ids(geoids, geography_level).to_numpy(),
            "pop": pop.to_numpy(dtype=float),
            "minority": minority.to_numpy(dtype=float),
        },
        geometry=layer.geometry.to_crs(crs).to_numpy(),
        crs=crs,
    )
    logging.info(
        "Loaded %d Census polygon(s): %s residents, %s minority (%.1f%%).",
        len(blocks),
        f"{blocks['pop'].sum():,.0f}",
        f"{blocks['minority'].sum():,.0f}",
        100 * blocks["minority"].sum() / blocks["pop"].sum() if blocks["pop"].sum() else 0.0,
    )
    return blocks


def minority_share_varies_within_tracts(blocks: gpd.GeoDataFrame) -> Optional[bool]:
    """Return whether blocks in one tract differ in minority share (None if unknown).

    uscensus_tiger_join_gpd.py splits each tract's minority count across its blocks by
    population, which gives every block in the tract the same share. When that is so,
    block-group and block results cannot differ from tract results.
    """
    populated = blocks[(blocks["pop"] > 0) & blocks["geoid"].str.fullmatch(r"\d{15}")]
    if populated.empty:
        return None
    share = populated["minority"] / populated["pop"]
    spread = share.groupby(populated["geoid"].str[:11]).agg(lambda s: s.max() - s.min())
    return bool((spread > 1e-6).any())


def build_shape_lines(shapes: Optional[pd.DataFrame]) -> dict[str, LineString]:
    """Build one WGS 84 LineString per shape_id from shapes.txt.

    Args:
        shapes: Parsed shapes.txt, or ``None`` when the feed has none.

    Returns:
        Mapping of shape_id to LineString (lon/lat). Shapes with fewer than
        two distinct valid points are skipped with a warning. Empty when
        *shapes* is missing or lacks the required columns.
    """
    if shapes is None or shapes.empty:
        return {}
    required = ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"]
    missing = [c for c in required if c not in shapes.columns]
    if missing:
        logging.warning("shapes.txt lacks %s; tracing routes stop to stop.", missing)
        return {}

    points = shapes[required].copy()
    points["shape_id"] = points["shape_id"].astype(str).str.strip()
    for col in ("shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"):
        points[col] = pd.to_numeric(points[col], errors="coerce")
    numeric = ["shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"]
    n_bad = int(points[numeric].isna().any(axis=1).sum())
    if n_bad:
        logging.warning("Dropped %d shapes.txt row(s) with unparseable values.", n_bad)
    points = points.dropna().sort_values(["shape_id", "shape_pt_sequence"], kind="mergesort")

    lines: dict[str, LineString] = {}
    for shape_id, grp in points.groupby("shape_id", sort=False):
        coords = list(zip(grp["shape_pt_lon"], grp["shape_pt_lat"]))
        if len(set(coords)) < 2:
            logging.warning("Shape %s has fewer than two distinct points; skipped.", shape_id)
            continue
        lines[str(shape_id)] = LineString(coords)
    return lines


def build_stop_pattern_lines(
    trip_ids: Iterable[str], stop_times: pd.DataFrame, stops: pd.DataFrame
) -> tuple[dict[str, LineString], dict[str, str]]:
    """Trace stop-to-stop WGS 84 lines for trips that have no usable shape.

    Args:
        trip_ids: Trips to trace.
        stop_times: Parsed stop_times.txt (string columns).
        stops: Parsed stops.txt (string columns).

    Returns:
        ``(lines, trip_to_path)``: one LineString per distinct stop sequence,
        keyed ``stops_<pattern id>``, and each traceable trip's key. Trips
        whose stops give fewer than two distinct locations are left out.
    """
    wanted = set(trip_ids)
    times = stop_times.loc[
        stop_times["trip_id"].astype(str).str.strip().isin(wanted),
        ["trip_id", "stop_id", "stop_sequence"],
    ].copy()
    times["trip_id"] = times["trip_id"].astype(str).str.strip()
    times["stop_id"] = times["stop_id"].astype(str).str.strip()
    times["stop_sequence"] = pd.to_numeric(times["stop_sequence"], errors="coerce")
    times = times.dropna(subset=["stop_sequence"]).sort_values(
        ["trip_id", "stop_sequence"], kind="mergesort"
    )

    lat = pd.to_numeric(stops["stop_lat"], errors="coerce")
    lon = pd.to_numeric(stops["stop_lon"], errors="coerce")
    valid = lat.notna() & lon.notna()
    stop_xy = dict(
        zip(stops.loc[valid, "stop_id"].astype(str).str.strip(), zip(lon[valid], lat[valid]))
    )

    lines: dict[str, LineString] = {}
    trip_to_path: dict[str, str] = {}
    unusable: set[str] = set()
    for trip_id, seq in times.groupby("trip_id", sort=False)["stop_id"]:
        stop_ids = tuple(seq)
        path_id = f"stops_{stop_pattern_id(stop_ids)}"
        if path_id not in lines and path_id not in unusable:
            coords = [stop_xy[s] for s in stop_ids if s in stop_xy]
            deduped = [c for i, c in enumerate(coords) if i == 0 or c != coords[i - 1]]
            if len(set(deduped)) >= 2:
                lines[path_id] = LineString(deduped)
            else:
                unusable.add(path_id)
        if path_id in lines:
            trip_to_path[str(trip_id)] = path_id
    return lines, trip_to_path


def load_feed(
    gtfs_path: Path, service_ids: Sequence[str], routes_to_exclude: Sequence[str]
) -> dict[str, Any]:
    """Load the feed, select trips, and resolve one path (shape or stop trace) per trip.

    Args:
        gtfs_path: GTFS feed folder or .zip.
        service_ids: Optional service_id filter (empty = every trip).
        routes_to_exclude: route_id or route_short_name values to leave out.

    Returns:
        Dict with ``routes`` (route_id, route_short_name, route, route_long_name,
        route_type; ``route`` is the display label: short name, else route_id),
        ``trips`` (selected, with ``path_id``; NaN where no geometry could be built),
        ``route_stops`` (distinct route_id/stop_id pairs served), ``stops`` (served
        stops with stop_code, name and lon/lat; stop_code is blank when the feed has
        none), ``lines`` (WGS 84 lines by path_id) and ``sources``.

    Raises:
        OSError: If a required GTFS file is missing.
        ValueError: If no trips remain after the filters.
        ServiceSelectionError: If a requested service_id is not in trips.txt.
    """
    gtfs = load_gtfs_data(
        str(gtfs_path), files=["routes.txt", "trips.txt", "stop_times.txt", "stops.txt"]
    )
    routes, trips, stop_times, stops = (
        gtfs["routes"],
        gtfs["trips"],
        gtfs["stop_times"],
        gtfs["stops"],
    )
    for table in (routes, trips, stop_times, stops):
        for col in ("route_id", "trip_id", "shape_id", "stop_id", "service_id"):
            if col in table.columns:
                table[col] = table[col].fillna("").astype(str).str.strip()

    trips = select_trips_by_service(trips, service_ids)
    short_names = routes.get("route_short_name", pd.Series("", index=routes.index))
    short_names = short_names.fillna("").astype(str).str.strip()
    wanted = {str(r).strip() for r in routes_to_exclude if str(r).strip()}
    if wanted:
        hit = routes["route_id"].isin(wanted) | short_names.isin(wanted)
        unmatched = wanted - set(routes.loc[hit, "route_id"]) - set(short_names[hit])
        if unmatched:
            logging.warning(
                "ROUTES_TO_EXCLUDE entries match no route_id or route_short_name: %s",
                ", ".join(sorted(unmatched)),
            )
        excluded = set(routes.loc[hit, "route_id"])
        before = len(trips)
        trips = trips[~trips["route_id"].isin(excluded)]
        logging.info(
            "Excluded %d route(s) (%d trip(s)): %s",
            len(excluded),
            before - len(trips),
            ", ".join(sorted(excluded)),
        )
    if trips.empty:
        raise ValueError("No trips remain after the service and route filters.")

    try:
        shapes: Optional[pd.DataFrame] = load_gtfs_data(str(gtfs_path), files=["shapes.txt"])[
            "shapes"
        ]
    except (OSError, ValueError) as exc:
        logging.warning("shapes.txt not usable (%s); tracing routes stop to stop.", exc)
        shapes = None
    lines = build_shape_lines(shapes)
    sources = {path_id: SOURCE_SHAPES for path_id in lines}

    trips = trips.copy()
    shape_ids = trips["shape_id"] if "shape_id" in trips.columns else pd.Series("", trips.index)
    trips["path_id"] = shape_ids.where(shape_ids.isin(set(lines)))
    missing = trips.loc[trips["path_id"].isna(), "trip_id"]
    if not missing.empty:
        logging.warning(
            "%d trip(s) have no usable shape in shapes.txt; tracing them stop to stop, which "
            "follows straight lines between stops and is less exact.",
            len(missing),
        )
        stop_lines, trip_to_path = build_stop_pattern_lines(missing, stop_times, stops)
        lines.update(stop_lines)
        sources.update({path_id: SOURCE_STOPS for path_id in stop_lines})
        trips["path_id"] = trips["path_id"].fillna(trips["trip_id"].map(trip_to_path))
        n_lost = int(trips["path_id"].isna().sum())
        if n_lost:
            logging.warning(
                "%d trip(s) have neither a shape nor two located stops; their miles are not "
                "counted.",
                n_lost,
            )

    served = stop_times.loc[stop_times["trip_id"].isin(set(trips["trip_id"])), ["trip_id"]]
    served = served.assign(stop_id=stop_times.loc[served.index, "stop_id"])
    route_stops = (
        served.merge(trips[["trip_id", "route_id"]], on="trip_id", how="inner")[
            ["route_id", "stop_id"]
        ]
        .drop_duplicates()
        .reset_index(drop=True)
    )
    stops = stops.copy()
    stops["stop_lat"] = pd.to_numeric(stops.get("stop_lat"), errors="coerce")
    stops["stop_lon"] = pd.to_numeric(stops.get("stop_lon"), errors="coerce")
    for col in ("stop_code", "stop_name"):
        if col not in stops.columns:
            stops[col] = ""
        stops[col] = stops[col].fillna("").astype(str).str.strip()
    stops = stops[stops["stop_id"].isin(set(route_stops["stop_id"]))]
    unlocated = set(route_stops["stop_id"]) - set(
        stops.loc[stops["stop_lat"].notna() & stops["stop_lon"].notna(), "stop_id"]
    )
    if unlocated:
        logging.warning(
            "%d served stop(s) are missing from stops.txt or have no coordinates; left out "
            "(e.g. %s).",
            len(unlocated),
            ", ".join(sorted(unlocated)[:5]),
        )
        stops = stops[~stops["stop_id"].isin(unlocated)]
        route_stops = route_stops[~route_stops["stop_id"].isin(unlocated)]
    stops = stops.drop_duplicates("stop_id")[
        ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"]
    ]

    route_info = pd.DataFrame(
        {
            "route_id": routes["route_id"],
            "route_short_name": short_names,
            "route": [route_label(s, r) for s, r in zip(short_names, routes["route_id"])],
            "route_long_name": routes.get(
                "route_long_name", pd.Series("", index=routes.index)
            ).fillna(""),
            "route_type": [
                parse_route_type(v)
                for v in routes.get("route_type", pd.Series("", index=routes.index))
            ],
        }
    ).drop_duplicates("route_id")
    route_info = route_info[route_info["route_id"].isin(set(trips["route_id"]))]
    return {
        "routes": route_info.reset_index(drop=True),
        "trips": trips,
        "route_stops": route_stops,
        "stops": stops.reset_index(drop=True),
        "lines": lines,
        "sources": sources,
    }


# =============================================================================
# FUNCTIONS — geometry and apportionment
# =============================================================================


def _as_geometry_array(geoms: Iterable[BaseGeometry]) -> np.ndarray:
    """Return *geoms* as a 1-D object array (numpy cannot infer one from geometries)."""
    items = list(geoms)
    out = np.empty(len(items), dtype=object)
    out[:] = items
    return out


def _intersections(
    zones: np.ndarray, blocks: gpd.GeoDataFrame
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(zone_index, block_index, overlap_area)`` for every zone/block overlap."""
    if len(zones) == 0 or blocks.empty:
        empty = np.array([], dtype=int)
        return empty, empty, np.array([], dtype=float)
    zone_idx, block_idx = blocks.sindex.query(zones, predicate="intersects")
    block_geoms = blocks.geometry.to_numpy()
    overlap = shapely.area(shapely.intersection(zones[zone_idx], block_geoms[block_idx]))
    keep = overlap > 0
    return zone_idx[keep], block_idx[keep], overlap[keep]


def apportion_population(zones: np.ndarray, blocks: gpd.GeoDataFrame) -> pd.DataFrame:
    """Count the residents and minority residents inside each zone.

    Each block's counts are taken in proportion to the share of the block's area that
    the zone covers, i.e. residents are assumed spread evenly over the block.

    Args:
        zones: Polygons in the blocks' CRS.
        blocks: The Census blocks (``pop``, ``minority``).

    Returns:
        One row per zone, in order, with ``pop`` and ``minority``.
    """
    n = len(zones)
    zone_idx, block_idx, overlap = _intersections(zones, blocks)
    block_area = shapely.area(blocks.geometry.to_numpy())[block_idx]
    weight = np.divide(overlap, block_area, out=np.zeros_like(overlap), where=block_area > 0)
    weight = np.minimum(weight, 1.0)
    return pd.DataFrame(
        {
            "pop": np.bincount(
                zone_idx, weights=blocks["pop"].to_numpy()[block_idx] * weight, minlength=n
            ),
            "minority": np.bincount(
                zone_idx, weights=blocks["minority"].to_numpy()[block_idx] * weight, minlength=n
            ),
        }
    )


def category_area_shares(zones: np.ndarray, blocks: gpd.GeoDataFrame) -> pd.DataFrame:
    """Return the share of each zone's area in each area category, and outside the layer.

    Args:
        zones: Polygons in the blocks' CRS.
        blocks: The Census blocks with a ``category`` column (``CATEGORIES``).

    Returns:
        One row per zone, in order, with a column per ``CATEGORIES`` entry plus
        ``CAT_OUTSIDE``; each row sums to 1 (0 for a zone with no area).
    """
    n = len(zones)
    zone_idx, block_idx, overlap = _intersections(zones, blocks)
    cats = blocks["category"].to_numpy()[block_idx]
    areas = {
        cat: np.bincount(zone_idx[cats == cat], weights=overlap[cats == cat], minlength=n)
        for cat in CATEGORIES
    }
    covered = np.sum(list(areas.values()), axis=0) if n else np.zeros(0)
    zone_area = shapely.area(zones) if n else np.zeros(0)
    total = np.maximum(zone_area, covered)
    areas[CAT_OUTSIDE] = np.clip(zone_area - covered, 0.0, None)
    shares = pd.DataFrame(areas)
    return shares.div(np.where(total > 0, total, np.nan), axis=0).fillna(0.0)


def split_into_pieces(line: LineString, piece_length: float) -> list[LineString]:
    """Cut *line* into equal pieces no longer than *piece_length* (CRS units)."""
    total = line.length
    if total <= 0:
        return []
    count = max(1, math.ceil(total / piece_length))
    step = total / count
    pieces = (substring(line, i * step, (i + 1) * step) for i in range(count))
    return [p for p in pieces if p.geom_type == "LineString" and p.length > 0]


def path_category_lengths(
    paths: gpd.GeoSeries, blocks: gpd.GeoDataFrame, tolerance: float, piece_length: float
) -> pd.DataFrame:
    """Split each path's length between the area categories it runs through.

    Each path is cut into pieces, and each piece's length is shared out in proportion to
    the area of its flat-ended strip (``tolerance`` either side) in each category. With
    ``tolerance`` 0 the exact line is used instead, so each piece follows the area its
    line crosses (and a piece lying on a boundary goes to either side).

    Args:
        paths: Projected route paths indexed by path_id.
        blocks: The Census blocks with ``category``.
        tolerance: Strip half-width in CRS units.
        piece_length: Piece length in CRS units.

    Returns:
        One row per path_id with ``length`` and a length per category and ``CAT_OUTSIDE``.
    """
    columns = ["length", *CATEGORIES, CAT_OUTSIDE]
    piece_paths: list[str] = []
    pieces: list[LineString] = []
    for path_id, line in paths.items():
        for piece in split_into_pieces(line, piece_length):
            pieces.append(piece)
            piece_paths.append(str(path_id))
    if not pieces:
        return pd.DataFrame(columns=columns, dtype=float)
    piece_geoms = _as_geometry_array(pieces)
    lengths = shapely.length(piece_geoms)
    if tolerance > 0:
        shares = category_area_shares(
            shapely.buffer(piece_geoms, tolerance, cap_style="flat"), blocks
        )
    else:
        shares = _line_category_shares(piece_geoms, blocks)
    by_piece = shares.mul(lengths, axis=0)
    by_piece["length"] = lengths
    by_piece["path_id"] = piece_paths
    return by_piece.groupby("path_id")[columns].sum()


def _line_category_shares(lines: np.ndarray, blocks: gpd.GeoDataFrame) -> pd.DataFrame:
    """Like :func:`category_area_shares`, but by length of line inside each block."""
    n = len(lines)
    zone_idx, block_idx = blocks.sindex.query(lines, predicate="intersects")
    inside = shapely.length(
        shapely.intersection(lines[zone_idx], blocks.geometry.to_numpy()[block_idx])
    )
    cats = blocks["category"].to_numpy()[block_idx]
    lengths = {
        cat: np.bincount(zone_idx[cats == cat], weights=inside[cats == cat], minlength=n)
        for cat in CATEGORIES
    }
    covered = np.sum(list(lengths.values()), axis=0)
    total_len = shapely.length(lines)
    # A line on a shared boundary lies inside both blocks; scale so it counts once.
    scale = np.where(covered > total_len, total_len / np.where(covered > 0, covered, 1), 1.0)
    for cat in CATEGORIES:
        lengths[cat] = lengths[cat] * scale
    lengths[CAT_OUTSIDE] = np.clip(total_len - covered * scale, 0.0, None)
    shares = pd.DataFrame(lengths)
    return shares.div(np.where(total_len > 0, total_len, np.nan), axis=0).fillna(0.0)


def stop_buffer_miles(
    route_stops: pd.DataFrame,
    routes: pd.DataFrame,
    buffer_miles: float,
    by_route_type: Mapping[int, float],
) -> tuple[pd.Series, pd.Series]:
    """Return the walk distance (miles) for each route and each stop.

    A route takes the distance for its route_type, or *buffer_miles*; a stop takes the
    largest distance among the routes that serve it.
    """
    route_miles = pd.Series(
        [
            by_route_type.get(rt, buffer_miles) if rt is not None else buffer_miles
            for rt in routes["route_type"]
        ],
        index=routes["route_id"],
        dtype=float,
    )
    stop_miles = (
        route_stops.assign(miles=route_stops["route_id"].map(route_miles).fillna(buffer_miles))
        .groupby("stop_id")["miles"]
        .max()
    )
    return route_miles, stop_miles


def classify_areas(
    blocks: gpd.GeoDataFrame, service_area_share: float, *, inclusive: bool = False
) -> pd.DataFrame:
    """Sum the blocks into areas and classify each against the service-area share.

    An area is predominantly minority when its minority share *exceeds*
    *service_area_share*, or equals an explicit inclusive cutoff. Empty areas never qualify.

    Returns:
        One row per ``area_id`` with ``pop``, ``minority``, ``share_minority``,
        ``classification`` and ``category``.
    """
    areas = blocks.groupby("area_id", sort=True)[["pop", "minority"]].sum()
    populated = areas["pop"] > 0
    share = areas["minority"].div(areas["pop"].where(populated))
    is_minority = populated & (
        (share >= service_area_share) if inclusive else (share > service_area_share)
    )
    areas["share_minority"] = share
    areas["classification"] = np.select(
        [~populated, is_minority], [CLASS_NO_RESIDENTS, CLASS_MINORITY], CLASS_NON_MINORITY
    )
    areas["category"] = np.select(
        [~populated, is_minority], [CAT_NO_RESIDENTS, CAT_MINORITY], CAT_NON_MINORITY
    )
    return areas.reset_index()


def classify_by_catchment(pop: pd.Series, minority: pd.Series, threshold: float) -> pd.Series:
    """Minority where the catchment's minority share exceeds *threshold*.

    Catchments without residents are ``CLASS_UNCLASSIFIED``.
    """
    share = minority.div(pop.where(pop > 0))
    return pd.Series(
        np.select(
            [pop <= 0, share > threshold], [CLASS_UNCLASSIFIED, CLASS_MINORITY], CLASS_NON_MINORITY
        ),
        index=pop.index,
    )


# =============================================================================
# FUNCTIONS — routes and stops
# =============================================================================


def summarize_routes(
    routes: pd.DataFrame,
    trips: pd.DataFrame,
    path_lengths: pd.DataFrame,
    sources: Mapping[str, str],
    unit_to_ft: float,
) -> pd.DataFrame:
    """Total each route's revenue miles and split them between area categories.

    Each trip contributes its path's length, so a pattern run 40 times weighs 40 times
    as much as one run once.

    Returns:
        One row per route with trip counts, ``revenue_miles``, ``minority_miles`` and the
        shares of miles in minority areas, areas with no residents and outside the layer.
    """
    to_miles = unit_to_ft / FEET_PER_MILE
    n_trips = trips.groupby("route_id")["trip_id"].size()
    usage = (
        trips.dropna(subset=["path_id"])
        .groupby(["route_id", "path_id"])
        .size()
        .rename("n_trips")
        .reset_index()
    )
    usage = usage.join(path_lengths, on="path_id")
    value_cols = ["length", *CATEGORIES, CAT_OUTSIDE]
    usage[value_cols] = usage[value_cols].fillna(0.0).mul(usage["n_trips"], axis=0)
    usage["stop_traced"] = usage["path_id"].map(sources).eq(SOURCE_STOPS)
    per_route = usage.groupby("route_id").agg(
        n_trips_mapped=("n_trips", "sum"),
        stop_traced=("stop_traced", "any"),
        **{col: (col, "sum") for col in value_cols},
    )
    out = routes.set_index("route_id")
    out["n_trips"] = n_trips.reindex(out.index).fillna(0).astype(int)
    per_route = per_route.reindex(out.index)
    out["n_trips_mapped"] = per_route["n_trips_mapped"].fillna(0).astype(int)
    length = per_route["length"].fillna(0.0)
    has_miles = length > 0
    out["revenue_miles"] = length * to_miles
    out["minority_miles"] = per_route[CAT_MINORITY].fillna(0.0) * to_miles

    def _share(col: str) -> pd.Series:
        return per_route[col].div(length.where(has_miles))

    out["share_minority_miles"] = _share(CAT_MINORITY)
    out["share_miles_no_residents"] = _share(CAT_NO_RESIDENTS)
    out["share_miles_outside_census"] = _share(CAT_OUTSIDE)
    out["stop_traced"] = per_route["stop_traced"].fillna(False).astype(bool)
    return out.reset_index()


def route_notes(table: pd.DataFrame) -> pd.Series:
    """Return a short review note per route (empty when nothing needs checking)."""
    notes: list[str] = []
    for n_trips, n_mapped, outside, stop_traced, catchment_pop in zip(
        table["n_trips"].to_numpy(dtype=int),
        table["n_trips_mapped"].to_numpy(dtype=int),
        table["share_miles_outside_census"].to_numpy(dtype=float),
        table["stop_traced"].to_numpy(dtype=bool),
        table["catchment_pop"].to_numpy(dtype=float),
    ):
        parts: list[str] = []
        if n_mapped == 0:
            parts.append("no trip has a shape or two located stops")
        elif n_mapped < n_trips:
            parts.append(f"{n_trips - n_mapped} trip(s) without geometry")
        if outside > OUTSIDE_WARN_SHARE:  # NaN compares False
            parts.append(f"{outside:.0%} of miles outside the Census layer")
        if stop_traced:
            parts.append("some paths traced stop to stop")
        if catchment_pop <= 0:
            parts.append("no residents near its stops")
        notes.append("; ".join(parts))
    return pd.Series(notes, index=table.index)


def stop_containing_area(
    points: np.ndarray, blocks: gpd.GeoDataFrame, tolerance: float
) -> pd.DataFrame:
    """Find the area each stop sits in, and how much of its circle is minority.

    Returns:
        One row per stop with ``area_id`` (the area holding the stop point),
        ``share_minority_circle`` (share of the circle's covered part in predominantly
        minority areas) and ``share_circle_outside_census``. With *tolerance* 0 the
        point alone decides: the share is 1 or 0.
    """
    n = len(points)
    point_idx, block_idx = blocks.sindex.query(points, predicate="intersects")
    first = pd.Series(block_idx).groupby(point_idx).first()
    area_id = pd.Series(blocks["area_id"].to_numpy()[first.to_numpy()], index=first.index)
    area_id = area_id.reindex(range(n))
    if tolerance > 0:
        shares = category_area_shares(shapely.buffer(points, tolerance), blocks)
        outside = shares[CAT_OUTSIDE]
        covered = 1.0 - outside
        minority = shares[CAT_MINORITY].div(covered.where(covered > 0))
    else:
        cats = pd.Series(blocks["category"].to_numpy()[first.to_numpy()], index=first.index)
        cats = cats.reindex(range(n))
        minority = cats.eq(CAT_MINORITY).astype(float).where(cats.notna())
        outside = cats.isna().astype(float)
    return pd.DataFrame(
        {
            "area_id": area_id.to_numpy(),
            "share_minority_circle": minority.to_numpy(),
            "share_circle_outside_census": outside.to_numpy(),
        }
    )


def classify_stops_by_area(share_minority_circle: pd.Series) -> pd.Series:
    """Minority area when minority areas cover at least half of the stop's circle.

    Shares are rounded to ``SHARE_DECIMALS`` first, so a stop on a boundary is in a
    minority area.
    """
    share = share_minority_circle.round(SHARE_DECIMALS)
    return pd.Series(
        np.select(
            [share.isna(), share >= 0.5],
            [CLASS_UNCLASSIFIED, CLASS_MINORITY_AREA],
            CLASS_NON_MINORITY_AREA,
        ),
        index=share_minority_circle.index,
    )


def classification_flag(classification: pd.Series, positive: str, negative: str) -> pd.Series:
    """Return True for *positive*, False for *negative*, and NA for anything else.

    Unclassified rows stay NA (blank in the CSV) so they don't fall into either group.
    """
    flag = pd.Series(pd.NA, index=classification.index, dtype="boolean")
    flag[classification.eq(positive).to_numpy()] = True
    flag[classification.eq(negative).to_numpy()] = False
    return flag


def file_fingerprint(path: Path) -> str:
    """Return the first ``FINGERPRINT_DIGITS`` hex digits of SHA-256 over *path*.

    For a ``.shp`` the sidecar parts in ``SHAPEFILE_PARTS`` are read too, since the
    counts live in the ``.dbf``. Any rewrite of the file(s) changes the value, even with
    the same data (a GeoPackage records write times).
    """
    parts = [path]
    if path.suffix.lower() == ".shp":
        parts = [path.with_suffix(ext) for ext in SHAPEFILE_PARTS]
        parts = [part for part in parts if part.is_file()] or [path]
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.suffix.lower().encode("utf-8"))
        with part.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    return digest.hexdigest()[:FINGERPRINT_DIGITS]


# =============================================================================
# FUNCTIONS — outputs and run log
# =============================================================================


def _extract_config_from_text(source_text: str, source_label: str) -> str:
    """Return the text between the CONFIG markers in *source_text*.

    Same slicing as :func:`extract_config_block`, for source that is already
    in memory (a notebook cell) rather than on disk.

    Raises:
        ValueError: If either marker is missing or they appear out of order.
    """
    lines = source_text.splitlines()
    begin_idx: Optional[int] = None
    end_idx: Optional[int] = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if begin_idx is None and stripped == CONFIG_BEGIN_MARKER:
            begin_idx = i
        elif begin_idx is not None and stripped == CONFIG_END_MARKER:
            end_idx = i
            break
    if begin_idx is None or end_idx is None:
        raise ValueError(
            f"Config markers not found in '{source_label}'. "
            f"Expected '{CONFIG_BEGIN_MARKER}' and '{CONFIG_END_MARKER}'."
        )
    return "\n".join(lines[begin_idx + 1 : end_idx])


def _notebook_path(ip: Any) -> Optional[str]:
    """Return the notebook file path from the IPython kernel namespace, or None.

    Tries the known frontend-specific variables in order:
      * ``__vsc_ipynb_file__``  – VS Code / Pylance Jupyter extension
      * ``__session__``         – JupyterLab ≥ 4 kernel session path

    Returns None when running in an environment that doesn't expose a path
    (ArcGIS Pro notebooks, classic Notebook, plain IPython console, etc.).
    """
    for var in ("__vsc_ipynb_file__", "__session__"):
        val = ip.user_ns.get(var)
        if val:
            return str(val)
    return None


def resolve_config_source() -> tuple[str, str]:
    """Return ``(config_text, source_label)`` for the running configuration.

    Resolution order:

    1. **Jupyter / IPython kernel** – walks the ``In`` cell history in reverse
       and uses the most recent cell that contains both CONFIG markers, so
       pasting this whole script into a cell still yields a faithful run log.
       ``__file__`` does not exist in a kernel, which is why this comes first.
    2. **Plain script / imported module** – reads ``__file__``.

    Raises:
        RuntimeError: If neither source can be located.
        ValueError: If the located source has no CONFIG markers.
        OSError: If the source file cannot be read.
    """
    # IPython registers itself in sys.modules when a kernel starts; avoid a
    # direct import so the dependency stays optional. get_ipython() returns
    # None outside a live kernel.
    _ipython = sys.modules.get("IPython")
    ip = _ipython.get_ipython() if _ipython is not None else None  # type: ignore[attr-defined]
    if ip is not None:
        history: List[str] = ip.user_ns.get("In", [])
        for cell in reversed(history):
            if CONFIG_BEGIN_MARKER in cell and CONFIG_END_MARKER in cell:
                label = _notebook_path(ip) or "<Jupyter cell>"
                return _extract_config_from_text(cell, label), label

    file_attr: Optional[str] = globals().get("__file__")
    if file_attr is not None:
        source_path = Path(file_attr).resolve()
        return extract_config_block(source_path), str(source_path)

    raise RuntimeError(
        "Cannot locate the script source for the run log: __file__ is not defined "
        "and no notebook cell containing the CONFIG markers was found. Run the cell "
        "that holds the CONFIGURATION block (or the whole script) before writing output."
    )


def write_run_log(
    output_dir: Path, summary_lines: List[str], config_text: str, source_label: str
) -> bool:
    """Write the verbatim config block plus a run summary into *output_dir*.

    Args:
        output_dir: Folder that receives ``RUN_LOG_FILENAME``.
        summary_lines: Human-readable lines describing this run.
        config_text: The CONFIG block, from :func:`resolve_config_source`.
        source_label: Where the config came from (file path or notebook).

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = output_dir / RUN_LOG_FILENAME
    lines: List[str] = [
        "=" * 72,
        "TITLE VI MINORITY ROUTE AND STOP CLASSIFIER RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output directory: {output_dir}",
        f"Source script:    {source_label}",
        "",
        "-" * 72,
        "RUN SUMMARY",
        "-" * 72,
        *summary_lines,
        "",
        "-" * 72,
        "CONFIGURATION (verbatim)",
        "-" * 72,
        CONFIG_BEGIN_MARKER,
        config_text,
        CONFIG_END_MARKER,
        "",
    ]
    try:
        log_path.write_text("\n".join(lines), encoding="utf-8")
    except OSError as exc:
        logging.error("Could not write run log '%s': %s", log_path, exc)
        return False
    logging.info("Run log written → %s", log_path)
    return True


def write_geopackage(
    path: Path,
    layers: Mapping[str, gpd.GeoDataFrame],
) -> None:
    """Write each non-empty layer to one GeoPackage, replacing any earlier file."""
    if path.exists():
        path.unlink()
    for name, layer in layers.items():
        if layer is not None and not layer.empty:
            layer.to_file(path, layer=name, driver="GPKG")
    logging.info("Wrote map layers (%s) → %s", ", ".join(layers), path)


def _round(table: pd.DataFrame, digits: Mapping[str, int]) -> pd.DataFrame:
    """Round the named float columns of *table* in place and return it."""
    for col, places in digits.items():
        if col in table.columns:
            table[col] = table[col].astype(float).round(places)
    return table


# =============================================================================
# ORCHESTRATION
# =============================================================================


def apply_stop_votes(
    routes: pd.DataFrame,
    calls: pd.DataFrame,
    stops: pd.DataFrame,
    stop_routes: Sequence[str],
) -> None:
    """Apply the optional distinct-stop rule before writing tables and GIS layers."""
    flags = stops.set_index("stop_id")["is_minority_area_stop"]
    for index in routes.index[routes["route_id"].isin(stop_routes)]:
        route = routes.loc[index, "route_id"]
        ids = calls.loc[calls["route_id"] == route, "stop_id"].unique()
        votes = flags.reindex(ids)
        count = int(votes.sum())
        complete = len(votes) > 0 and votes.notna().all()
        qualifies = 2 * count >= len(votes)
        label = CLASS_MINORITY if qualifies else CLASS_NON_MINORITY
        routes.loc[index, "classification"] = label if complete else CLASS_UNCLASSIFIED
        routes.loc[index, "is_minority_route"] = qualifies if complete else pd.NA
        routes.loc[index, "route_method"] = "stop_count"
        routes.loc[index, "route_minority_mile_share"] = np.nan
        note = f"{count}/{len(votes)} minority stops, {votes.isna().sum()} unknown. Ties qualify."
        routes.loc[index, "note"] = f"{routes.loc[index, 'note']} {note}".strip()


def run(
    gtfs_path: Path | None = None,
    census_blocks_path: Path | None = None,
    output_dir: Path | None = None,
    census_zip_member: Optional[str] = None,
    block_id_field: Optional[str] = None,
    population_field: Optional[str] = None,
    minority_field: Optional[str] = None,
    census_vintage: Optional[str] = None,
    geography_level: Optional[str] = None,
    service_area_method: Optional[str] = None,
    service_area_path: Optional[Path] = None,
    buffer_miles: Optional[float] = None,
    buffer_miles_by_route_type: Optional[Mapping[int, float]] = None,
    route_method: Optional[str] = None,
    route_minority_mile_share: Optional[float] = None,
    stop_method: Optional[str] = None,
    boundary_tolerance_ft: Optional[float] = None,
    service_ids: Optional[Sequence[str]] = None,
    routes_to_exclude: Optional[Sequence[str]] = None,
    projected_crs: Optional[str] = None,
    acs_end_year: int | None = None,
    acs_data: AcsBlockGroups | None = None,
    area_threshold: float | None = None,
    stop_routes: Sequence[str] = (),
) -> dict[str, pd.DataFrame]:
    """Classify the feed's routes and stops and write the outputs.

    Unset args fall back to the CONFIGURATION block, so ``m.GTFS_PATH = ...; m.run()``
    works after a plain import.

    Returns:
        ``{"routes": ..., "stops": ..., "areas": ...}``, the tables as written.

    Raises:
        ConfigurationError: If a setting is invalid.
        OSError: If an input is missing, or the run log is required but cannot be written.
        ValueError: If an input cannot be used.
        ServiceSelectionError: If a requested service_id is not in trips.txt.
    """
    gtfs_path = GTFS_PATH if gtfs_path is None else Path(gtfs_path)
    census_blocks_path = (
        CENSUS_BLOCKS_PATH if census_blocks_path is None else Path(census_blocks_path)
    )
    output_dir = OUTPUT_DIR if output_dir is None else Path(output_dir)
    census_zip_member = (
        CENSUS_ZIP_MEMBER if census_zip_member is None else (census_zip_member or None)
    )
    block_id_field = BLOCK_ID_FIELD if block_id_field is None else block_id_field
    population_field = POPULATION_FIELD if population_field is None else population_field
    minority_field = MINORITY_FIELD if minority_field is None else minority_field
    census_vintage = CENSUS_VINTAGE if census_vintage is None else census_vintage
    geography_level = GEOGRAPHY_LEVEL if geography_level is None else geography_level
    service_area_method = (
        SERVICE_AREA_METHOD if service_area_method is None else service_area_method
    )
    service_area_path = SERVICE_AREA_PATH if service_area_path is None else service_area_path
    buffer_miles = BUFFER_MILES if buffer_miles is None else float(buffer_miles)
    by_route_type = dict(
        BUFFER_MILES_BY_ROUTE_TYPE
        if buffer_miles_by_route_type is None
        else buffer_miles_by_route_type
    )
    route_method = ROUTE_METHOD if route_method is None else route_method
    mile_share = (
        ROUTE_MINORITY_MILE_SHARE
        if route_minority_mile_share is None
        else float(route_minority_mile_share)
    )
    stop_method = STOP_METHOD if stop_method is None else stop_method
    tolerance_ft = (
        BOUNDARY_TOLERANCE_FT if boundary_tolerance_ft is None else float(boundary_tolerance_ft)
    )
    service_ids = SERVICE_IDS_TO_INCLUDE if service_ids is None else service_ids
    routes_to_exclude = ROUTES_TO_EXCLUDE if routes_to_exclude is None else routes_to_exclude
    projected_crs = PROJECTED_CRS if projected_crs is None else (projected_crs or None)

    validate_settings(
        geography_level=geography_level,
        service_area_method=service_area_method,
        service_area_path=service_area_path,
        buffer_miles=buffer_miles,
        buffer_miles_by_route_type=by_route_type,
        route_method=route_method,
        route_minority_mile_share=mile_share,
        boundary_tolerance_ft=tolerance_ft,
        stop_method=stop_method,
    )

    # Locate the CONFIG block first so an untraceable run aborts before any output is
    # written (REQUIRE_RUN_LOG), not after.
    try:
        config_text, source_label = resolve_config_source()
    except (OSError, ValueError, RuntimeError) as exc:
        if REQUIRE_RUN_LOG:
            raise OSError(f"Run log source unavailable and REQUIRE_RUN_LOG is True: {exc}") from exc
        logging.warning("Run log will not record the configuration: %s", exc)
        config_text = "(config block unavailable — see warning in the console log)"
        source_label = "<unknown>"

    # ---- GTFS --------------------------------------------------------------------
    feed = load_feed(gtfs_path, service_ids, routes_to_exclude)
    routes, trips, route_stops, stops = (
        feed["routes"],
        feed["trips"],
        feed["route_stops"],
        feed["stops"],
    )
    lines, sources = feed["lines"], feed["sources"]
    used_paths = sorted(set(trips["path_id"].dropna()))
    lonlat_paths = gpd.GeoSeries([lines[p] for p in used_paths], index=used_paths, crs=4326)
    stop_points_ll = gpd.GeoSeries.from_xy(stops["stop_lon"], stops["stop_lat"], crs=4326)
    crs = resolve_projected_crs(
        projected_crs, lonlat_paths if not lonlat_paths.empty else stop_points_ll
    )
    unit_to_ft = crs_unit_to_feet(crs)
    logging.info("Measuring distances in %s (%s).", crs.name, crs.to_string())
    paths = lonlat_paths.to_crs(crs)
    stop_points = _as_geometry_array(stop_points_ll.to_crs(crs))

    # ---- Census ------------------------------------------------------------------
    if acs_data is None and census_blocks_path.is_dir():
        year = ACS_END_YEAR if acs_end_year is None else acs_end_year
        acs_data = read_acs_block_groups(census_blocks_path, year)
    if acs_data is not None:
        if geography_level == "block":
            raise ConfigurationError("ACS block groups cannot support block-level classification.")
        if census_vintage and census_vintage != acs_data.vintage:
            raise ConfigurationError(
                f"ACS folder supplies {acs_data.vintage}. Leave CENSUS_VINTAGE blank."
            )
        block_id_field, population_field, minority_field = "GEOID", "total_pop", "minority"
        census_vintage = acs_data.vintage
        census_source = acs_data.source
        census_fingerprint = acs_data.fingerprint
    else:
        census_source = census_blocks_path.name
        if census_zip_member:
            census_source += f" ({census_zip_member})"
        census_fingerprint = file_fingerprint(census_blocks_path)
    blocks = load_census_blocks(
        census_blocks_path,
        crs,
        id_field=block_id_field,
        population_field=population_field,
        minority_field=minority_field,
        geography_level=geography_level,
        zip_member=census_zip_member,
        layer=acs_data.layer if acs_data is not None else None,
    )
    if geography_level != "tract" and minority_share_varies_within_tracts(blocks) is False:
        logging.info(
            "Every block in a tract has the same minority share in this layer "
            "(uscensus_tiger_join_gpd.py splits each tract's count by population), so "
            "%s results match tract results.",
            geography_level.replace("_", " "),
        )

    # ---- Service area ------------------------------------------------------------
    route_miles, stop_miles = stop_buffer_miles(route_stops, routes, buffer_miles, by_route_type)
    per_mile = FEET_PER_MILE / unit_to_ft
    stop_radius = stops["stop_id"].map(stop_miles).fillna(buffer_miles).to_numpy() * per_mile
    stop_zones = shapely.buffer(stop_points, stop_radius)
    service_area: Optional[BaseGeometry] = None
    if service_area_method == "stop_buffer":
        service_area = shapely.union_all(stop_zones)
    elif service_area_method == "polygon":
        polygon_layer = read_polygon_layer(Path(str(service_area_path)), "service area layer")
        service_area = shapely.union_all(polygon_layer.to_crs(crs).geometry.to_numpy())
    if service_area is None:
        block_share_in_sa = np.ones(len(blocks))
    else:
        _, block_idx, overlap = _intersections(_as_geometry_array([service_area]), blocks)
        block_area = shapely.area(blocks.geometry.to_numpy())
        block_share_in_sa = np.zeros(len(blocks))
        np.add.at(
            block_share_in_sa,
            block_idx,
            np.divide(
                overlap,
                block_area[block_idx],
                where=block_area[block_idx] > 0,
                out=np.zeros_like(overlap),
            ),
        )
        block_share_in_sa = np.minimum(block_share_in_sa, 1.0)
    sa_pop = float(np.sum(blocks["pop"].to_numpy() * block_share_in_sa))
    sa_minority = float(np.sum(blocks["minority"].to_numpy() * block_share_in_sa))
    if sa_pop <= 0:
        raise ValueError(
            "The service area holds no residents of the Census layer. Check that the layer "
            "covers the counties the feed serves and that both have the right CRS."
        )
    sa_share = sa_minority / sa_pop
    # What a tag rests on, written to every row so a later change of group can be traced
    # to a change in the basis rather than in the route or stop.
    basis: dict[str, Any] = {
        "geography_level": geography_level,
        "service_area_method": service_area_method,
        "service_area_share_minority": sa_share,
        "service_ids": "; ".join(service_ids) or "all",
        "census_vintage": census_vintage,
        "census_source": census_source,
        "census_fingerprint": census_fingerprint,
    }
    logging.info(
        "Service area (%s): %s residents, %s minority (%.2f%%).",
        service_area_method,
        f"{sa_pop:,.0f}",
        f"{sa_minority:,.0f}",
        100 * sa_share,
    )

    # ---- Areas -------------------------------------------------------------------
    if area_threshold is not None and not 0 < area_threshold <= 1:
        raise ConfigurationError("area_threshold must be in (0, 1].")
    cutoff = sa_share if area_threshold is None else area_threshold
    if area_threshold is not None:
        basis["area_threshold_inclusive"] = cutoff
    areas = classify_areas(blocks, cutoff, inclusive=area_threshold is not None)
    blocks["category"] = blocks["area_id"].map(areas.set_index("area_id")["category"])
    areas["pop_in_service_area"] = (
        pd.Series(blocks["pop"].to_numpy() * block_share_in_sa)
        .groupby(blocks["area_id"].to_numpy())
        .sum()
        .reindex(areas["area_id"])
        .to_numpy()
    )
    n_min_areas = int((areas["classification"] == CLASS_MINORITY).sum())
    logging.info(
        "%d of %d %s area(s) are predominantly minority (minority share %s %.2f%%).",
        n_min_areas,
        len(areas),
        geography_level.replace("_", " "),
        "above" if area_threshold is None else "at least",
        100 * cutoff,
    )

    # ---- Routes ------------------------------------------------------------------
    tolerance = tolerance_ft / unit_to_ft
    path_lengths = path_category_lengths(paths, blocks, tolerance, PIECE_LENGTH_FT / unit_to_ft)
    route_table = summarize_routes(routes, trips, path_lengths, sources, unit_to_ft)
    route_table["buffer_miles"] = route_table["route_id"].map(route_miles).to_numpy()
    stop_pos = pd.Series(range(len(stops)), index=stops["stop_id"])
    route_zones = []
    for route_id, radius_mi in zip(route_table["route_id"], route_table["buffer_miles"]):
        positions = (
            stop_pos.reindex(route_stops.loc[route_stops["route_id"] == route_id, "stop_id"])
            .dropna()
            .astype(int)
        )
        route_zones.append(
            shapely.union_all(
                shapely.buffer(stop_points[positions.to_numpy()], radius_mi * per_mile)
            )
        )
    route_catch = apportion_population(_as_geometry_array(route_zones), blocks)
    route_table["catchment_pop"] = route_catch["pop"].to_numpy()
    route_table["catchment_minority"] = route_catch["minority"].to_numpy()
    route_table["share_minority_catchment"] = route_table["catchment_minority"].div(
        route_table["catchment_pop"].where(route_table["catchment_pop"] > 0)
    )
    if route_method == "revenue_miles":
        route_table["classification"] = np.select(
            [
                route_table["share_minority_miles"].isna()
                | (route_table["share_miles_outside_census"] >= 1 - 1e-9),
                route_table["share_minority_miles"] >= mile_share - 1e-9,
            ],
            [CLASS_UNCLASSIFIED, CLASS_MINORITY],
            CLASS_NON_MINORITY,
        )
    else:
        route_table["classification"] = classify_by_catchment(
            route_table["catchment_pop"], route_table["catchment_minority"], sa_share
        )
    route_table["is_minority_route"] = classification_flag(
        route_table["classification"], CLASS_MINORITY, CLASS_NON_MINORITY
    )
    route_table["route_method"] = route_method
    route_table["route_minority_mile_share"] = (
        mile_share if route_method == "revenue_miles" else np.nan
    )
    route_table["boundary_tolerance_ft"] = tolerance_ft
    route_table = route_table.assign(**basis)
    route_table["note"] = route_notes(route_table)
    route_table = route_table.drop(columns="stop_traced")
    route_table = route_table.sort_values(
        "route", key=lambda s: s.map(natural_sort_key), kind="mergesort"
    ).reset_index(drop=True)
    for label, outside in zip(
        route_table["route"].tolist(),
        route_table["share_miles_outside_census"].to_numpy(dtype=float),
    ):
        if outside > OUTSIDE_WARN_SHARE:  # NaN compares False
            logging.warning(
                "Route %s: %.0f%% of its miles run outside the Census layer and count as "
                "non-minority. Add the missing counties to the layer.",
                label,
                100 * outside,
            )

    # ---- Stops -------------------------------------------------------------------
    stop_table = stops.copy()
    # Serving routes in label order; route_short_names falls back to the route_id where
    # the feed has no short name, so the two lists pair up position by position.
    labels = dict(zip(routes["route_id"], routes["route"]))
    serving = (
        route_stops.assign(route=route_stops["route_id"].map(labels))
        .drop_duplicates()
        .sort_values("route", key=lambda s: s.map(natural_sort_key), kind="mergesort")
        .groupby("stop_id", sort=False)
    )
    stop_table["route_ids"] = stop_table["stop_id"].map(serving["route_id"].agg("; ".join))
    stop_table["route_short_names"] = stop_table["stop_id"].map(serving["route"].agg("; ".join))
    stop_table["n_routes"] = stop_table["stop_id"].map(serving["route_id"].nunique())
    contained = stop_containing_area(stop_points, blocks, tolerance)
    for col in contained.columns:
        stop_table[col] = contained[col].to_numpy()
    share_circle = stop_table["share_minority_circle"]
    rounded = share_circle.round(SHARE_DECIMALS)
    stop_table["near_boundary"] = (rounded > 0) & (rounded < 1)
    stop_table["buffer_miles"] = stop_table["stop_id"].map(stop_miles).to_numpy()
    stop_catch = apportion_population(stop_zones, blocks)
    stop_table["catchment_pop"] = stop_catch["pop"].to_numpy()
    stop_table["catchment_minority"] = stop_catch["minority"].to_numpy()
    stop_table["share_minority_catchment"] = stop_table["catchment_minority"].div(
        stop_table["catchment_pop"].where(stop_table["catchment_pop"] > 0)
    )
    if stop_method == "containing_area":
        stop_table["classification"] = classify_stops_by_area(share_circle).to_numpy()
    else:
        stop_table["classification"] = (
            classify_by_catchment(
                stop_table["catchment_pop"], stop_table["catchment_minority"], sa_share
            )
            .replace(
                {CLASS_MINORITY: CLASS_MINORITY_AREA, CLASS_NON_MINORITY: CLASS_NON_MINORITY_AREA}
            )
            .to_numpy()
        )
    stop_table["is_minority_area_stop"] = classification_flag(
        stop_table["classification"], CLASS_MINORITY_AREA, CLASS_NON_MINORITY_AREA
    )
    stop_table["stop_method"] = stop_method
    stop_table["boundary_tolerance_ft"] = tolerance_ft
    stop_table = stop_table.assign(**basis)
    if stop_routes:
        apply_stop_votes(route_table, route_stops, stop_table, stop_routes)

    # ---- Write -------------------------------------------------------------------
    output_dir.mkdir(parents=True, exist_ok=True)
    areas_out = areas.drop(columns="category")
    areas_out["is_predominantly_minority"] = areas_out["classification"].eq(CLASS_MINORITY)
    areas_out = areas_out.assign(**basis)
    route_table = route_table.drop(columns="route")
    _round(
        route_table,
        {
            "revenue_miles": 3,
            "minority_miles": 3,
            "share_minority_miles": 4,
            "share_miles_no_residents": 4,
            "share_miles_outside_census": 4,
            "catchment_pop": 1,
            "catchment_minority": 1,
            "share_minority_catchment": 4,
            "service_area_share_minority": 4,
            "route_minority_mile_share": 4,
        },
    )
    _round(
        stop_table,
        {
            "share_minority_circle": 4,
            "share_circle_outside_census": 4,
            "catchment_pop": 1,
            "catchment_minority": 1,
            "share_minority_catchment": 4,
            "service_area_share_minority": 4,
        },
    )
    _round(
        areas_out,
        {
            "pop": 1,
            "minority": 1,
            "share_minority": 4,
            "pop_in_service_area": 1,
            "service_area_share_minority": 4,
        },
    )
    routes_path = output_dir / ROUTES_FILENAME
    stops_path = output_dir / STOPS_FILENAME
    areas_path = output_dir / AREAS_FILENAME
    route_table.to_csv(routes_path, index=False)
    stop_table.to_csv(stops_path, index=False)
    areas_out.to_csv(areas_path, index=False)
    logging.info("Wrote %d route(s) → %s", len(route_table), routes_path)
    logging.info("Wrote %d stop(s) → %s", len(stop_table), stops_path)
    logging.info("Wrote %d area(s) → %s", len(areas_out), areas_path)

    gpkg_path: Optional[Path] = None
    if GEOPACKAGE_FILENAME:
        gpkg_path = output_dir / GEOPACKAGE_FILENAME
        route_geoms = []
        for route_id in route_table["route_id"]:
            route_paths = sorted(set(trips.loc[trips["route_id"] == route_id, "path_id"].dropna()))
            route_geoms.append(
                shapely.multilinestrings(list(paths.loc[route_paths])) if route_paths else None
            )
        area_shapes = blocks[["area_id", "geometry"]]
        if geography_level != "block":
            area_shapes = area_shapes.dissolve(by="area_id", as_index=False)
        layers = {
            "routes": gpd.GeoDataFrame(route_table, geometry=route_geoms, crs=crs),
            "stops": gpd.GeoDataFrame(stop_table, geometry=list(stop_points), crs=crs),
            "areas": area_shapes.merge(areas_out, on="area_id", how="left"),
        }
        if service_area is not None:
            layers["service_area"] = gpd.GeoDataFrame(
                {
                    "method": [service_area_method],
                    "pop": [round(sa_pop, 1)],
                    "minority": [round(sa_minority, 1)],
                    "share_minority": [round(sa_share, 4)],
                },
                geometry=[service_area],
                crs=crs,
            )
        write_geopackage(gpkg_path, layers)

    n_min_routes = int((route_table["classification"] == CLASS_MINORITY).sum())
    n_min_stops = int((stop_table["classification"] == CLASS_MINORITY_AREA).sum())
    n_stop_paths = sum(1 for p in used_paths if sources.get(p) == SOURCE_STOPS)
    summary_lines = [
        f"GTFS feed:              {gtfs_path}",
        f"Census layer:           {census_blocks_path}",
        f"Census inputs:          {census_source}",
        f"Fields:                 id={block_id_field}, population={population_field}, "
        f"minority={minority_field}",
        f"Census vintage:         {census_vintage or '(not set)'}",
        f"Census fingerprint:     {census_fingerprint} (SHA-256, truncated)",
        f"Projected CRS:          {crs.to_string()} ({crs.name})",
        f"Service filter:         {', '.join(service_ids) or 'all service_ids'}",
        f"Routes excluded:        {', '.join(routes_to_exclude) or 'none'}",
        f"Trips used:             {len(trips)} ({int(trips['path_id'].notna().sum())} with "
        f"geometry; {len(used_paths)} paths, {n_stop_paths} traced stop to stop)",
        f"Service area:           {service_area_method}"
        + (f" ({service_area_path})" if service_area_method == "polygon" else "")
        + f"; {sa_pop:,.0f} residents, {sa_minority:,.0f} minority ({100 * sa_share:.2f}%)",
        f"Geography level:        {geography_level}; {n_min_areas} of {len(areas)} areas "
        "predominantly minority",
        f"Area rule:              {'>' if area_threshold is None else '>='} {cutoff:.8g}",
        f"Stop count route IDs:   {', '.join(stop_routes) or 'none'}",
        f"Boundary tolerance:     {tolerance_ft:g} ft",
        f"Route method:           {route_method}"
        + (
            f" (minority share of miles >= {mile_share:.4g})"
            if route_method == "revenue_miles"
            else ""
        ),
        f"Minority routes:        {n_min_routes} of {len(route_table)}",
        f"Stop method:            {stop_method}",
        f"Minority-area stops:    {n_min_stops} of {len(stop_table)}",
        f"Routes CSV:             {routes_path}",
        f"Stops CSV:              {stops_path}",
        f"Areas CSV:              {areas_path}",
        f"GeoPackage:             {gpkg_path or 'not written'}",
    ]
    if not write_run_log(output_dir, summary_lines, config_text, source_label) and REQUIRE_RUN_LOG:
        raise OSError(
            f"Run log could not be written to '{output_dir}' and REQUIRE_RUN_LOG is True."
        )

    logging.info(
        "Title VI classification completed successfully — %d of %d route(s) are minority "
        "and %d of %d stop(s) are in minority areas (service area %.2f%% minority).",
        n_min_routes,
        len(route_table),
        n_min_stops,
        len(stop_table),
        100 * sa_share,
    )
    return {"routes": route_table, "stops": stop_table, "areas": areas_out}


# =============================================================================
# MAIN
# =============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI parser; every flag defaults to its CONFIGURATION constant."""
    parser = argparse.ArgumentParser(
        description=(
            "Tag GTFS routes as minority or non-minority, and stops by whether they serve a "
            "predominantly minority area, for Title VI monitoring. Defaults come from the "
            "configuration block at the top of this file."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--gtfs-path", type=Path, default=GTFS_PATH, help="GTFS feed folder or .zip archive."
    )
    parser.add_argument(
        "--census-blocks-path",
        type=Path,
        default=CENSUS_BLOCKS_PATH,
        help="ACS B03002 and TIGER block-group folder or prepared layer (.shp, .zip, .gpkg).",
    )
    parser.add_argument(
        "--acs-end-year",
        type=int,
        default=ACS_END_YEAR,
        help="End year for five-year ACS B03002 and matching TIGER block groups.",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=OUTPUT_DIR, help="Folder for outputs and run log."
    )
    parser.add_argument(
        "--census-zip-member",
        default=CENSUS_ZIP_MEMBER,
        help="Shapefile to use when --census-blocks-path is a zip holding several.",
    )
    parser.add_argument("--block-id-field", default=BLOCK_ID_FIELD, help="Block GEOID field.")
    parser.add_argument(
        "--population-field", default=POPULATION_FIELD, help="Total population field."
    )
    parser.add_argument(
        "--minority-field", default=MINORITY_FIELD, help="Minority population field."
    )
    parser.add_argument(
        "--census-vintage",
        default=CENSUS_VINTAGE,
        help='Prepared-layer label (e.g. "2020 Census DHC P9"). Leave blank for ACS folders.',
    )
    parser.add_argument(
        "--geography-level",
        choices=list(GEOID_DIGITS),
        default=GEOGRAPHY_LEVEL,
        help="Census areas tested against the service area.",
    )
    parser.add_argument(
        "--service-area-method",
        choices=list(SERVICE_AREA_METHODS),
        default=SERVICE_AREA_METHOD,
        help="How the service area is drawn.",
    )
    parser.add_argument(
        "--service-area-path",
        type=Path,
        default=SERVICE_AREA_PATH,
        help='Service area polygon layer, for --service-area-method "polygon".',
    )
    parser.add_argument(
        "--buffer-miles", type=float, default=BUFFER_MILES, help="Walk distance around stops."
    )
    parser.add_argument(
        "--route-method", choices=list(ROUTE_METHODS), default=ROUTE_METHOD, help="Route test."
    )
    parser.add_argument(
        "--route-minority-mile-share",
        type=float,
        default=ROUTE_MINORITY_MILE_SHARE,
        help="Share of revenue miles in minority areas that makes a route minority.",
    )
    parser.add_argument(
        "--stop-method", choices=list(STOP_METHODS), default=STOP_METHOD, help="Stop test."
    )
    parser.add_argument(
        "--boundary-tolerance-ft",
        type=float,
        default=BOUNDARY_TOLERANCE_FT,
        help="Strip half-width / circle radius used to place routes and stops in areas.",
    )
    parser.add_argument(
        "--service-ids",
        nargs="*",
        default=SERVICE_IDS_TO_INCLUDE,
        metavar="SERVICE_ID",
        help="Restrict to these service_ids from trips.txt (empty = all).",
    )
    parser.add_argument(
        "--routes-to-exclude",
        nargs="*",
        default=ROUTES_TO_EXCLUDE,
        metavar="ROUTE",
        help="route_id or route_short_name values to leave out.",
    )
    parser.add_argument(
        "--projected-crs",
        default=PROJECTED_CRS,
        help="Projected CRS for distances; pass '' to use the feed's UTM zone.",
    )
    parser.add_argument(
        "--log-level",
        default=logging.getLevelName(LOG_LEVEL),
        help="DEBUG / INFO / WARNING / ERROR.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point. Defaults fall back to the config block.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required CONFIGURATION
        values are still placeholders, a setting is invalid, or a service_id is unknown.
    """
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), LOG_LEVEL),
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    if {args.gtfs_path, args.census_blocks_path, args.output_dir} & PLACEHOLDER_PATHS:
        logging.warning(
            "GTFS_PATH, CENSUS_BLOCKS_PATH and/or OUTPUT_DIR are still placeholders. Update "
            "the configuration block or pass --gtfs-path/--census-blocks-path/--output-dir "
            "before running."
        )
        return 2
    try:
        run(
            gtfs_path=args.gtfs_path,
            census_blocks_path=args.census_blocks_path,
            output_dir=args.output_dir,
            census_zip_member=args.census_zip_member,
            block_id_field=args.block_id_field,
            population_field=args.population_field,
            minority_field=args.minority_field,
            census_vintage=args.census_vintage,
            acs_end_year=args.acs_end_year,
            geography_level=args.geography_level,
            service_area_method=args.service_area_method,
            service_area_path=args.service_area_path,
            buffer_miles=args.buffer_miles,
            route_method=args.route_method,
            route_minority_mile_share=args.route_minority_mile_share,
            stop_method=args.stop_method,
            boundary_tolerance_ft=args.boundary_tolerance_ft,
            service_ids=args.service_ids,
            routes_to_exclude=args.routes_to_exclude,
            projected_crs=args.projected_crs,
        )
    except (ConfigurationError, ServiceSelectionError) as exc:
        logging.error("%s", exc)
        return 2
    except (OSError, ValueError) as exc:
        logging.error("%s", exc)
        return 1
    return 0


# Strict parsing; in a notebook, notebook_safe_argv() keeps the kernel's injected argv
# away from argparse so the config block stays in charge.
if __name__ == "__main__":
    raise SystemExit(main())
