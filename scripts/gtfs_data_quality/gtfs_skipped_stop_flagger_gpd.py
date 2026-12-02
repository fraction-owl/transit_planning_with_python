"""Flag likely skipped-stop errors between overlapping routes in a GTFS feed.

This module detects likely skipped-stop errors between overlapping routes in a
single GTFS feed using stop sequences only (no geometry).

At a high level, the script:

  - Loads stops.txt, trips.txt, and stop_times.txt from a GTFS folder or
    ``.zip``.
  - For each (route_id, direction_id), selects the trip with the most distinct
    stops as the representative pattern (its stop sequence and its shape).
  - Builds ordered logical stop sequences using a configurable stop key
    (stop_id or stop_code).
  - Compares every pair of route/directions that includes a target route
    (all routes by default) in both directions, so it reports stops the
    target route skips and stops the overlapping route skips. A route that
    serves the shared stops in the opposite order is not used as a reference
    by default.
  - Identifies segments bounded by shared stops where one route has a small
    number of interior stops that the other route does not serve, flagging
    these as potential skipped-stop issues.

Results are written to a CSV in OUTPUT_DIR for manual review. Configuration
options (GTFS paths, base routes, and tuning thresholds) are defined in the
Configuration section below.

Outputs
-------
All files are written under ``OUTPUT_DIR``:

- ``skipped_stop_segments.csv``: one row per detected skipped-stop segment.
- ``stop_suspicion_scores.csv``: aggregated per-stop suspicion scores (one row
  per missing route + candidate stop).
- ``intra_route_skipped_stops.csv``: intra-route trip-level skipped-stop
  findings.
- ``segment_plots/run_<timestamp>/``: PNG maps of flagged segments plus
  per-route overview plots. Each run writes to a new folder, so plots from an
  earlier run never sit beside the current CSVs.

Typical usage
-------------
Update the paths in the Configuration section and run from a shell or a
Jupyter notebook.
"""

from __future__ import annotations

import logging
import os
import re
import zipfile
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, cast

import geopandas as gpd
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.axes import Axes
from pyproj import CRS
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import substring

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# A single GTFS feed, as a folder or a .zip (files at the zip root or in one
# wrapper folder), containing:
#   - stops.txt
#   - trips.txt
#   - stop_times.txt
#   - routes.txt
#   - shapes.txt (optional; without it only the within-route check can
#     report skipped stops, and the log says which checks did not run)
GTFS_DIR = Path("/path/to/gtfs_directory")

# Output directory and filenames.
# The main CSV will contain one row per detected skipped-stop segment.
OUTPUT_DIR = Path("./output/gtfs_skipped_stop_flagger")
OUTPUT_FILENAME = "skipped_stop_segments.csv"

# Aggregated per-stop suspicion scores (one row per missing route + candidate stop).
AGGREGATE_FILENAME = "stop_suspicion_scores.csv"

# Intra-route trip-level skipped-stop findings.
INTRA_ROUTE_FILENAME = "intra_route_skipped_stops.csv"

# Subfolder for PNG plots. Each run writes its plots to a new
# run_<timestamp> folder inside it.
PLOT_DIR = OUTPUT_DIR / "segment_plots"

# CRS settings. PROJECTED_CRS must be a projected CRS. The distance settings
# below are in metres whatever its unit; they are converted to that unit (e.g.,
# US survey feet for EPSG:2283) before geometries are compared.
GTFS_CRS = "EPSG:4326"
PROJECTED_CRS = "EPSG:26918"  # NAD83 / UTM 18N (Mid-Atlantic US).

# Use stop_code vs stop_id as the logical key for stops. With stop_code, a stop
# whose stop_code is blank is keyed as "stop_id=<its stop_id>", and stops that
# share a stop_code are treated as one stop at the mean of their coordinates.
USE_STOP_CODE = True
STOP_KEY_FIELD = "stop_code" if USE_STOP_CODE else "stop_id"

# Route whitelist:
#   - Names (short_name or long_name) that should be ignored entirely
#     (e.g., express patterns that intentionally skip stops).
#   - Route IDs that should be ignored explicitly.
# Each list is the union of the inline set and an optional text file (one
# entry per line; blank lines are skipped and "#" starts a comment). Set a file
# to None to use the inline set only. sample_data/express_routes_example.txt
# lists route_ids, so it goes in ROUTE_ID_WHITELIST_FILE.
ROUTE_NAME_WHITELIST: Set[str] = set()
ROUTE_NAME_WHITELIST_FILE: Optional[str] = None
ROUTE_NAME_WHITELIST_FIELD = "route_short_name"  # or "route_long_name"
ROUTE_ID_WHITELIST: Set[str] = set()
ROUTE_ID_WHITELIST_FILE: Optional[str] = None

# Target routes: leave empty to analyze all routes, or specify a subset.
# Example: {"101"} or {"101", "202"}.
# Each pair of routes that includes a target route is checked both ways: stops
# the target route skips, and stops the other route skips that the target
# route serves.
TARGET_ROUTE_IDS: Set[str] = set()

# Minimum number of shared logical stops between two routes to consider the pair.
MIN_SHARED_STOPS_FOR_PAIR = 2

# Route pairs whose shared stops are all terminals on both routes are skipped
# when either route has no shape, because nothing can confirm that the routes
# take the same path between those terminals. When both shapes exist, the
# segment geometry checks (MAX_SHAPE_HAUSDORFF_M, MAX_STOP_TO_SHAPE_M) decide.
# Set to False to compare every such pair.
SKIP_TERMINAL_ONLY_PAIRS = True

# A reference route that serves the shared stops in the opposite order (judged
# from the stop sequences, since direction_id can differ between routes on the
# same corridor) can serve stops on the opposite curb that the route under
# review has no reason to serve. Such pairs are skipped by default. Set to True
# to compare them anyway, with the reference's stop order reversed.
COMPARE_REVERSED_REFERENCES = False

# Minimum index distance (in stops) between boundary stops to treat as a segment.
# For example, 2 means there must be at least one interior stop on at least one route.
MIN_SEGMENT_SPAN_STOPS = 2

# Maximum Hausdorff distance between representative shapes (meters) for two routes
# to be considered "same corridor". If None, no shape-based filtering is applied.
MAX_SHAPE_HAUSDORFF_M: Optional[float] = 80.0

# Maximum perpendicular distance (meters) from a stop to a route's shape to consider
# the stop as lying on that route's path. Measured against the part of the shape
# between the segment's boundary stops (padded by SEGMENT_MEASURE_PADDING_M).
MAX_STOP_TO_SHAPE_M = 30.0

# Padding (meters) around the segment extent along each shape for the "within path"
# test. This guards against small shape–stop misalignments.
SEGMENT_MEASURE_PADDING_M = 50.0

# Buffer distance (meters) used for overview plots when no flagged stops exist.
ROUTE_OVERVIEW_BUFFER_M = 30.0

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

# =============================================================================
# Plotting constants
# =============================================================================

BUFFER_ZORDER = 0
LINE_ZORDER = 1
STOP_ZORDER = 3
TEXT_ZORDER = 4
GRID_ZORDER = 0.5  # optional, to keep grid under lines but above buffer

# =============================================================================
# Types
# =============================================================================

RouteKey = Tuple[str, str]  # (route_id, direction_id)


@dataclass
class GTFSContext:
    """Container for prepared GTFS-derived objects used in QA and plotting."""

    stops_df: pd.DataFrame
    trips_df: pd.DataFrame
    stop_times_df: pd.DataFrame
    shapes_df: pd.DataFrame
    routes_df: pd.DataFrame

    stops_gdf_geo: gpd.GeoDataFrame
    stops_gdf_proj: gpd.GeoDataFrame
    stop_key_lookup: Dict[str, str]
    stop_names: Dict[str, str]

    route_sequences: Dict[RouteKey, List[str]]
    route_shapes_geo: Dict[RouteKey, LineString]
    route_shapes_proj: Dict[RouteKey, LineString]
    # Per route with a shape: distance along it of each visit in its sequence
    # (see locate_stops_along_shape).
    route_stop_measures: Dict[RouteKey, List[Optional[float]]]

    all_route_keys: List[RouteKey]
    base_route_keys: List[RouteKey]
    route_id_whitelist: Set[str]


# Output columns, so that an empty result still writes a CSV header.
SEGMENT_COLUMNS: List[str] = [
    "missing_route_id",
    "missing_route_direction_id",
    "reference_route_id",
    "reference_route_direction_id",
    "segment_start_stop_key",
    "segment_start_stop_name",
    "segment_end_stop_key",
    "segment_end_stop_name",
    "candidate_missing_stop_keys",
    "candidate_missing_stop_names",
]
AGGREGATE_COLUMNS: List[str] = [
    "missing_route_id",
    "missing_route_direction_id",
    "stop_key",
    "n_reference_routes",
    "reference_route_ids",
    "example_segments",
]
INTRA_ROUTE_COLUMNS: List[str] = [
    "route_id",
    "direction_id",
    "trip_id",
    "n_canonical_trips",
    "missing_stop_keys",
]


# =============================================================================
# GTFS helpers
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


def choose_representative_trip_ids_max_stops(
    trips_df: pd.DataFrame,
    stop_times_df: pd.DataFrame,
) -> Dict[RouteKey, str]:
    """Choose a representative trip_id per (route_id, direction_id) with most stops.

    For each (route_id, direction_id), the representative trip is the one that
    serves the largest number of distinct stop_ids.

    Args:
        trips_df: DataFrame from trips.txt.
        stop_times_df: DataFrame from stop_times.txt.

    Returns:
        Mapping from (route_id, direction_id) -> representative trip_id.
    """
    trips = trips_df[["route_id", "direction_id", "trip_id"]].copy()
    trips["route_id"] = trips["route_id"].astype(str)
    trips["direction_id"] = trips["direction_id"].astype(str)
    trips["trip_id"] = trips["trip_id"].astype(str)

    st = stop_times_df[["trip_id", "stop_id"]].copy()
    st["trip_id"] = st["trip_id"].astype(str)
    st["stop_id"] = st["stop_id"].astype(str)

    merged = st.merge(trips, on="trip_id", how="inner")

    # Count distinct stops per trip within each (route, direction).
    counts = (
        merged.groupby(["route_id", "direction_id", "trip_id"])["stop_id"]
        .nunique()
        .reset_index(name="n_stops")
    )

    # Sort so that within each (route, direction) the trip with the most stops
    # appears first.
    counts = counts.sort_values(
        ["route_id", "direction_id", "n_stops"],
        ascending=[True, True, False],
    )

    # Take the top trip per (route, direction).
    reps = counts.drop_duplicates(subset=["route_id", "direction_id"])

    result: Dict[RouteKey, str] = {}
    for _, row in reps.iterrows():
        route_id = str(row["route_id"])
        direction_id = str(row["direction_id"])
        trip_id = str(row["trip_id"])
        result[(route_id, direction_id)] = trip_id

    return result


def normalize_direction_id(series: pd.Series) -> pd.Series:
    """Normalize GTFS direction_id to string labels.

    Args:
        series: Series containing direction_id values (typically 0/1, blank,
            or NaN).

    Returns:
        Series of strings representing direction_id values; blank or
        non-numeric values become "<NA>".
    """
    numeric = pd.to_numeric(series, errors="coerce")
    text = series.astype(str).str.strip()
    invalid = numeric.isna() & series.notna() & (text != "")
    if invalid.any():
        logging.warning(
            "%d direction_id value(s) are not numbers (e.g., %s); those trips "
            "are grouped under direction '<NA>'.",
            int(invalid.sum()),
            ", ".join(text[invalid].drop_duplicates().head(3)),
        )
    return numeric.astype("Int64").astype(str)


SHAPES_COLUMNS: List[str] = ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"]


def load_gtfs_tables(gtfs_dir: Path) -> Dict[str, pd.DataFrame]:
    """Load the GTFS tables this script uses from a feed folder or ``.zip``.

    Every column is read as text, so identifiers keep their exact spelling in
    every table ("001" stays "001", "10" never becomes "10.0", and "NA" is not
    treated as missing). Coordinate and sequence fields are then converted to
    numbers explicitly. direction_id is optional; when trips.txt lacks it,
    each route's trips are treated as a single direction. shapes.txt and
    trips.txt's shape_id column are optional too; when either is absent, no
    route has a shape (see warn_about_routes_without_shapes).

    Args:
        gtfs_dir: GTFS feed folder, or a ``.zip`` of the feed.

    Returns:
        Dictionary mapping table name to DataFrame. "shapes" is an empty
        table with the shapes.txt columns when the feed has no shapes.txt.

    Raises:
        FileNotFoundError: If required GTFS files are missing.
        ValueError: If a file cannot be parsed as CSV, or *gtfs_dir* is
            neither a folder nor a valid ``.zip``.
    """
    gtfs_files = {
        "stops": "stops.txt",
        "trips": "trips.txt",
        "stop_times": "stop_times.txt",
        "shapes": "shapes.txt",
        "routes": "routes.txt",
    }
    optional_files = {"shapes"}
    numeric_fields = {
        "stops": ("stop_lat", "stop_lon"),
        "stop_times": ("stop_sequence",),
        "shapes": ("shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"),
    }

    tables: Dict[str, pd.DataFrame] = {}
    for key, filename in gtfs_files.items():
        try:
            with open_gtfs_file(gtfs_dir, filename) as handle:
                table = pd.read_csv(handle, dtype=str, keep_default_na=False)
        except FileNotFoundError as exc:
            if key not in optional_files:
                msg = f"Required GTFS file not found: {exc}"
                raise FileNotFoundError(msg) from exc
            logging.warning("%s not found; continuing without route shapes.", filename)
            table = pd.DataFrame(columns=SHAPES_COLUMNS, dtype=str)
        for column in numeric_fields.get(key, ()):
            if column in table.columns:
                table[column] = pd.to_numeric(table[column], errors="coerce")
        tables[key] = table

    trips = tables["trips"].copy()
    if "direction_id" not in trips.columns:
        logging.warning(
            "trips.txt has no direction_id column; each route's trips are "
            "analyzed as a single direction."
        )
        trips["direction_id"] = ""
    if "shape_id" not in trips.columns:
        logging.warning("trips.txt has no shape_id column; no trip has a shape.")
        trips["shape_id"] = ""

    trips["direction_id"] = normalize_direction_id(trips["direction_id"])
    trips["route_id"] = trips["route_id"].astype(str)
    trips["trip_id"] = trips["trip_id"].astype(str)
    tables["trips"] = trips

    stop_times = tables["stop_times"].copy()
    stop_times["trip_id"] = stop_times["trip_id"].astype(str)
    stop_times["stop_id"] = stop_times["stop_id"].astype(str)
    tables["stop_times"] = stop_times

    stops = tables["stops"].copy()
    stops["stop_id"] = stops["stop_id"].astype(str)
    tables["stops"] = stops

    return tables


def build_shapes_gdf(shapes_df: pd.DataFrame, crs: str) -> gpd.GeoDataFrame:
    """Build a LineString GeoDataFrame from GTFS shapes.txt.

    Args:
        shapes_df: DataFrame containing shapes.txt.
        crs: Coordinate reference system for the shapes (typically EPSG:4326).

    Returns:
        GeoDataFrame with one LineString per shape_id.

    Raises:
        ValueError: If required columns are missing.
    """
    required_cols = {
        "shape_id",
        "shape_pt_lat",
        "shape_pt_lon",
        "shape_pt_sequence",
    }
    missing = required_cols - set(shapes_df.columns)
    if missing:
        msg = f"shapes.txt is missing required columns: {sorted(missing)}"
        raise ValueError(msg)

    shapes_df = shapes_df.copy()
    shapes_df = shapes_df.sort_values(["shape_id", "shape_pt_sequence"])

    grouped = shapes_df.groupby("shape_id", sort=False)

    records: List[Dict[str, object]] = []
    for shape_id, group in grouped:
        points: List[Point] = [
            Point(lon, lat)
            for lon, lat in zip(
                group["shape_pt_lon"],
                group["shape_pt_lat"],
            )
        ]
        if len(points) < 2:
            continue
        records.append({"shape_id": str(shape_id), "geometry": LineString(points)})

    # The explicit columns keep an empty table (a feed without shapes.txt)
    # indexable by shape_id.
    shapes_gdf = gpd.GeoDataFrame(
        records, columns=["shape_id", "geometry"], geometry="geometry", crs=crs
    )
    shapes_gdf = shapes_gdf.set_index("shape_id")
    return shapes_gdf


# Stop key given to a stop whose stop key field is blank. The prefix keeps these
# keys from merging with one another or colliding with a real stop_code.
STOP_ID_FALLBACK_PREFIX = "stop_id="


def resolve_stop_keys(stops_df: pd.DataFrame, stop_key_field: str) -> pd.Series:
    """Return the logical stop key for each row of stops.txt.

    Stops whose stop key field is blank (common for stop_code) fall back to
    STOP_ID_FALLBACK_PREFIX + stop_id, so they neither merge into one shared
    key nor collide with another stop's real stop_code.

    Args:
        stops_df: DataFrame from stops.txt.
        stop_key_field: Logical stop key field, e.g., "stop_id" or "stop_code".

    Returns:
        Series of string stop keys aligned with stops_df's index.

    Raises:
        ValueError: If stop_key_field is not a column of stops_df.
    """
    if stop_key_field not in stops_df.columns:
        msg = f"stops.txt is missing the stop key field '{stop_key_field}'."
        raise ValueError(msg)

    stop_ids = stops_df["stop_id"].astype(str)
    if stop_key_field == "stop_id":
        return stop_ids

    keys = stops_df[stop_key_field].fillna("").astype(str)
    blank = keys.str.strip() == ""
    return keys.where(~blank, STOP_ID_FALLBACK_PREFIX + stop_ids)


def build_stops_gdf(
    stops_df: pd.DataFrame,
    crs: str,
    stop_key_field: str,
) -> gpd.GeoDataFrame:
    """Build a Point GeoDataFrame from GTFS stops.txt.

    The GeoDataFrame index is the logical stop key from resolve_stop_keys
    (stop_id or stop_code, as configured via stop_key_field). When several
    stop_ids share a key, the key is placed at the mean of their coordinates,
    so every key has exactly one geometry.

    Args:
        stops_df: DataFrame containing stops.txt.
        crs: Coordinate reference system for stop locations (typically EPSG:4326).
        stop_key_field: Column name to use as the logical stop key, e.g.
            "stop_id" or "stop_code".

    Returns:
        GeoDataFrame with one Point per stop key.

    Raises:
        ValueError: If required columns are missing.
    """
    required_cols = {"stop_id", "stop_lat", "stop_lon"}
    missing = required_cols - set(stops_df.columns)
    if missing:
        msg = f"stops.txt is missing required columns: {sorted(missing)}"
        raise ValueError(msg)

    if stop_key_field not in stops_df.columns:
        msg = (
            "stops.txt does not contain the configured stop key field "
            f"'{stop_key_field}'. Available columns: {sorted(stops_df.columns)}"
        )
        raise ValueError(msg)

    stops_df = stops_df.copy()
    stops_df["stop_key"] = resolve_stop_keys(stops_df, stop_key_field)

    key_counts = stops_df["stop_key"].value_counts()
    shared_keys = [str(key) for key in key_counts[key_counts > 1].index]
    if shared_keys:
        logging.warning(
            "%d %s value(s) are shared by more than one stop_id (e.g., %s); "
            "each is located at the mean of its stops' coordinates.",
            len(shared_keys),
            stop_key_field,
            ", ".join(shared_keys[:5]),
        )

    coords = stops_df.groupby("stop_key", sort=False)[["stop_lon", "stop_lat"]].mean()
    geometry = gpd.points_from_xy(coords["stop_lon"], coords["stop_lat"])
    stops_gdf = gpd.GeoDataFrame(coords, geometry=geometry, crs=crs)
    stops_gdf.index.name = stop_key_field
    return stops_gdf


def select_representative_shapes(
    trips_df: pd.DataFrame,
    rep_trip_ids: Mapping[RouteKey, str],
) -> pd.DataFrame:
    """Select a representative shape_id for each (route_id, direction_id).

    The representative shape_id is the shape of the representative trip, so a
    route's shape and its stop sequence always describe the same trip. (The
    route's most common shape can belong to a shorter pattern than its
    longest trip, which would misplace segment measures and the
    stop-to-shape tests.)

    Args:
        trips_df: DataFrame from trips.txt, including trip_id and shape_id.
        rep_trip_ids: Mapping from (route_id, direction_id) to representative
            trip_id, e.g., from choose_representative_trip_ids_max_stops.

    Returns:
        DataFrame with columns: route_id, direction_id, shape_id.

    Raises:
        ValueError: If required columns are missing.
    """
    required_cols = {"trip_id", "shape_id"}
    missing = required_cols - set(trips_df.columns)
    if missing:
        msg = f"trips.txt is missing required columns: {sorted(missing)}"
        raise ValueError(msg)

    shape_by_trip = dict(zip(trips_df["trip_id"].astype(str), trips_df["shape_id"].astype(str)))
    rows = [
        {
            "route_id": route_id,
            "direction_id": direction_id,
            "shape_id": shape_by_trip.get(str(trip_id), ""),
        }
        for (route_id, direction_id), trip_id in rep_trip_ids.items()
    ]
    return pd.DataFrame(rows, columns=["route_id", "direction_id", "shape_id"])


def build_route_shapes_from_reps(
    reps: pd.DataFrame,
    shapes_gdf: gpd.GeoDataFrame,
) -> Dict[RouteKey, LineString]:
    """Build LineString geometry per (route_id, direction_id) using reps.

    Args:
        reps: DataFrame with route_id, direction_id, shape_id.
        shapes_gdf: GeoDataFrame of shapes (index = shape_id) in a given CRS.

    Returns:
        Mapping from (route_id, direction_id) to LineString geometry.
    """
    result: Dict[RouteKey, LineString] = {}

    for _, row in reps.iterrows():
        route_id = str(row["route_id"])
        direction_id = str(row["direction_id"])
        shape_id = str(row["shape_id"])

        if shape_id not in shapes_gdf.index:
            continue

        geom = shapes_gdf.loc[shape_id, "geometry"]
        if not isinstance(geom, LineString):
            continue

        result[(route_id, direction_id)] = geom

    return result


def load_id_set(
    inline_ids: Optional[Sequence[str]] = None,
    txt_path: Optional[str] = None,
    *,
    kind: str = "id",
) -> set[str]:
    """Union an inline list and an optional text file of ids into one set.

    Used to resolve override lists (express routes, express origin stops, …) that
    a caller may supply inline, in an external file, or both — without repeating
    the parsing for each one.

    Args:
        inline_ids: Id values supplied directly (e.g. a config list). ``None`` is
            treated as empty.
        txt_path: Path to a text file with one id per line. Blank lines are
            skipped and ``#`` starts a comment (whole-line or inline). ``None``
            skips the file. A path that is set but missing is logged as a warning
            and skipped — the inline ids are still returned.
        kind: Human-readable noun used only in log messages (e.g.
            ``"express route"``, ``"express origin stop"``).

    Returns:
        The unioned set of id strings (possibly empty). Every id is coerced to a
        trimmed ``str`` so it matches GTFS values, which are read as strings.
    """
    ids: set[str] = set()

    for raw in inline_ids or ():
        text = str(raw).strip()
        if text:
            ids.add(text)

    if txt_path:
        if not os.path.exists(txt_path):
            logging.warning(
                "%s file '%s' not found; using inline ids only.", kind.capitalize(), txt_path
            )
        else:
            with open(txt_path, encoding="utf-8") as handle:
                for line in handle:
                    text = line.split("#", 1)[0].strip()
                    if text:
                        ids.add(text)
            logging.info("Loaded %s ids from '%s'.", kind, txt_path)

    logging.info("Resolved %d %s id(s).", len(ids), kind)
    return ids


def build_route_id_whitelist(
    routes_df: pd.DataFrame,
    route_name_whitelist: Set[str],
    route_name_field: str,
    route_id_whitelist: Set[str],
) -> Set[str]:
    """Build a set of route_ids to ignore based on names and explicit IDs.

    Args:
        routes_df: DataFrame from routes.txt.
        route_name_whitelist: Set of route names (e.g., short names) to ignore.
        route_name_field: Column in routes.txt used for matching route names.
        route_id_whitelist: Explicit set of route_ids to ignore.

    Returns:
        Set of route_ids to ignore.
    """
    result: Set[str] = {str(r) for r in route_id_whitelist}

    # A listed route that matches nothing is usually a list of names given as
    # route_ids (or the reverse), so say which entries were not found.
    unmatched_ids = result - set(routes_df["route_id"].astype(str))
    if unmatched_ids:
        logging.warning(
            "%d whitelisted route_id(s) are not in routes.txt and will have no "
            "effect: %s. If these are route names, list them in "
            "ROUTE_NAME_WHITELIST or ROUTE_NAME_WHITELIST_FILE instead.",
            len(unmatched_ids),
            ", ".join(sorted(unmatched_ids)),
        )

    if route_name_whitelist:
        if route_name_field not in routes_df.columns:
            logging.warning(
                "Warning: routes.txt does not contain the route name field "
                "'%s'. Route name whitelist will be ignored.",
                route_name_field,
            )
            return result

        df = routes_df.copy()
        df["route_id"] = df["route_id"].astype(str)
        df[route_name_field] = df[route_name_field].astype(str)

        mask = df[route_name_field].isin(route_name_whitelist)
        matched_ids = df.loc[mask, "route_id"].astype(str).tolist()
        result.update(matched_ids)

        unmatched_names = set(route_name_whitelist) - set(df[route_name_field])
        if unmatched_names:
            logging.warning(
                "%d whitelisted route name(s) are not in the '%s' column of "
                "routes.txt and will have no effect: %s.",
                len(unmatched_names),
                route_name_field,
                ", ".join(sorted(unmatched_names)),
            )

    return result


def build_stop_key_lookup(
    stops_df: pd.DataFrame,
    stop_key_field: str,
) -> Dict[str, str]:
    """Build a mapping from GTFS stop_id to logical stop key.

    Args:
        stops_df: DataFrame from stops.txt.
        stop_key_field: Logical stop key field, e.g., "stop_id" or "stop_code".

    Returns:
        Dictionary mapping stop_id -> logical stop key as string (see
        resolve_stop_keys for stops with a blank key).
    """
    keys = resolve_stop_keys(stops_df, stop_key_field)
    df = pd.DataFrame({"stop_id": stops_df["stop_id"].astype(str), "stop_key": keys})
    df = df.drop_duplicates("stop_id")

    return dict(zip(df["stop_id"], df["stop_key"]))


def build_stop_names_lookup(
    stops_df: pd.DataFrame,
    stop_key_field: str,
) -> Dict[str, str]:
    """Build a mapping from logical stop key to stop_name.

    Args:
        stops_df: DataFrame from stops.txt.
        stop_key_field: Logical stop key field, e.g., "stop_id" or "stop_code".

    Returns:
        Dictionary mapping logical stop key -> stop_name.
    """
    if "stop_name" not in stops_df.columns:
        msg = "stops.txt is missing the 'stop_name' column."
        raise ValueError(msg)

    keys = resolve_stop_keys(stops_df, stop_key_field)
    names = stops_df["stop_name"].astype(str)

    return dict(zip(keys, names))


def choose_representative_trip_ids(
    trips_df: pd.DataFrame,
    reps: pd.DataFrame,
) -> Dict[RouteKey, str]:
    """Choose one representative trip_id per (route_id, direction_id).

    The representative trip is chosen among trips using the representative
    shape_id for that route/direction. If none exist, fall back to any trip
    for that route/direction.

    Args:
        trips_df: DataFrame from trips.txt.
        reps: DataFrame with columns route_id, direction_id, shape_id.

    Returns:
        Mapping from (route_id, direction_id) -> representative trip_id.
    """
    df = trips_df.copy()
    df["route_id"] = df["route_id"].astype(str)
    df["direction_id"] = df["direction_id"].astype(str)
    df["shape_id"] = df["shape_id"].astype(str)
    df["trip_id"] = df["trip_id"].astype(str)

    result: Dict[RouteKey, str] = {}

    for _, row in reps.iterrows():
        route_id = str(row["route_id"])
        direction_id = str(row["direction_id"])
        shape_id = str(row["shape_id"])

        mask = (
            (df["route_id"] == route_id)
            & (df["direction_id"] == direction_id)
            & (df["shape_id"] == shape_id)
        )
        subset = df.loc[mask, "trip_id"]

        if subset.empty:
            mask2 = (df["route_id"] == route_id) & (df["direction_id"] == direction_id)
            subset = df.loc[mask2, "trip_id"]

        if subset.empty:
            continue

        rep_trip_id = str(subset.iloc[0])
        result[(route_id, direction_id)] = rep_trip_id

    return result


def build_route_sequences(
    stop_times_df: pd.DataFrame,
    stop_key_lookup: Mapping[str, str],
    rep_trip_ids: Mapping[RouteKey, str],
) -> Dict[RouteKey, List[str]]:
    """Build ordered logical stop sequences for each representative trip.

    Args:
        stop_times_df: DataFrame from stop_times.txt.
        stop_key_lookup: Mapping from stop_id to logical stop key.
        rep_trip_ids: Mapping from (route_id, direction_id) to trip_id.

    Returns:
        Mapping from (route_id, direction_id) to list of logical stop keys.
    """
    df = stop_times_df[["trip_id", "stop_id", "stop_sequence"]].copy()
    df["trip_id"] = df["trip_id"].astype(str)
    df["stop_id"] = df["stop_id"].astype(str)

    sequences: Dict[RouteKey, List[str]] = {}

    valid_trip_ids: Set[str] = {str(tid) for tid in rep_trip_ids.values()}
    df = df[df["trip_id"].isin(valid_trip_ids)]

    for key, trip_id in rep_trip_ids.items():
        trip_id_str = str(trip_id)
        sub = df[df["trip_id"] == trip_id_str].copy()
        if sub.empty:
            continue

        sub = sub.sort_values("stop_sequence")

        seq: List[str] = []
        last_key: Optional[str] = None
        for _, row in sub.iterrows():
            stop_id = str(row["stop_id"])
            stop_key = stop_key_lookup.get(stop_id)
            if stop_key is None:
                continue
            if stop_key == last_key:
                continue
            seq.append(stop_key)
            last_key = stop_key

        if len(seq) >= 2:
            sequences[key] = seq

    return sequences


def hausdorff_distance_safe(
    geom_a: Optional[LineString],
    geom_b: Optional[LineString],
) -> Optional[float]:
    """Compute Hausdorff distance between two geometries, if both exist.

    Args:
        geom_a: First LineString geometry or None.
        geom_b: Second LineString geometry or None.

    Returns:
        Hausdorff distance in geometry units (meters if projected),
        or None if either geometry is missing.
    """
    if geom_a is None or geom_b is None:
        return None
    return float(geom_a.hausdorff_distance(geom_b))


def shares_only_terminal_stops(
    base_seq: Sequence[str],
    other_seq: Sequence[str],
) -> bool:
    """Return True if all shared stops are terminals in *both* sequences.

    This treats a route pair as "overlapping only at terminals" if:
      - There is at least one shared stop, and
      - For every shared stop, it is either the first or last stop in BOTH
        sequences (no shared interior stop in either route).

    Args:
        base_seq: Ordered logical stops for the base route/direction.
        other_seq: Ordered logical stops for the other route/direction.

    Returns:
        True if they only share terminal stops, False otherwise.
    """
    shared = set(base_seq).intersection(other_seq)
    if not shared:
        return False

    base_pos: Dict[str, int] = {s: i for i, s in enumerate(base_seq)}
    other_pos: Dict[str, int] = {s: i for i, s in enumerate(other_seq)}

    base_last = len(base_seq) - 1
    other_last = len(other_seq) - 1

    for stop in shared:
        i = base_pos.get(stop)
        j = other_pos.get(stop)
        if i is None or j is None:
            # Shouldn't happen, but be defensive.
            continue

        is_base_terminal = i in (0, base_last)
        is_other_terminal = j in (0, other_last)

        # If this shared stop is interior in either sequence, they share
        # a real segment and we should NOT exclude this pair.
        if not (is_base_terminal and is_other_terminal):
            return False

    return True


def crs_metres_per_unit(crs: Any) -> float:
    """Return metres per linear unit of *crs* (1.0 for metres, ~0.3048 for feet).

    A missing CRS (``None``) is treated as metres, the historical assumption.

    Raises:
        ValueError: If *crs* is set but is not a projected CRS.
    """
    if crs is None:
        return 1.0
    parsed = CRS.from_user_input(crs)
    if not parsed.is_projected or not parsed.axis_info:
        raise ValueError(f"{parsed.name} is not a projected CRS; distances need one.")
    return float(parsed.axis_info[0].unit_conversion_factor)


# Distance along a shape from its start to each of a route's stop visits, in
# the projected CRS's units; None for a visit whose stop has no location.
VisitMeasures = List[Optional[float]]


def locate_stops_along_shape(
    seq: Sequence[str],
    shape: LineString,
    stops_gdf_proj: gpd.GeoDataFrame,
    tolerance: float,
) -> VisitMeasures:
    """Locate each stop visit along its trip's shape, in trip order.

    Projecting each stop onto the whole shape on its own puts a stop the
    route passes twice on the first pass: the closing stop of a loop that
    ends where it starts lands at the start of the shape. Instead, every
    pass of the shape that comes within *tolerance* of a stop's closest
    approach is a candidate position for that visit, and the candidates are
    chosen together (by dynamic programming) to minimise the visits'
    distances from the shape plus any distance the chosen positions run
    backwards along it. Each visit thus lands on its nearest pass unless
    that would contradict the stop order, and one stop drawn slightly closer
    to a later pass cannot pull every visit after it ahead.

    Args:
        seq: Ordered stop keys of the trip the shape belongs to.
        shape: That trip's shape, in PROJECTED_CRS.
        stops_gdf_proj: Stops GeoDataFrame in PROJECTED_CRS, indexed by stop key.
        tolerance: Distance, in PROJECTED_CRS units, by which a pass may be
            farther from a stop than its closest pass and still be a
            candidate position.

    Returns:
        One distance along the shape per visit in seq, or None for a visit
        whose stop is not in stops_gdf_proj.
    """
    coords = np.asarray(shape.coords, dtype=float)[:, :2]
    starts = coords[:-1]
    vectors = coords[1:] - starts
    lengths = np.hypot(vectors[:, 0], vectors[:, 1])
    safe_lengths = np.where(lengths > 0, lengths, 1.0)
    start_measures = np.concatenate(([0.0], np.cumsum(lengths)[:-1]))

    # Candidate (measures, distances) per visit; None for unlocated stops.
    candidates: List[Optional[Tuple[np.ndarray, np.ndarray]]] = []
    for stop_key in seq:
        if stop_key not in stops_gdf_proj.index:
            candidates.append(None)
            continue
        stop_geom = cast("Point", stops_gdf_proj.loc[stop_key, "geometry"])
        point = np.array([stop_geom.x, stop_geom.y])
        # Closest point of each shape segment to the stop.
        fraction = np.clip(((point - starts) * vectors).sum(axis=1) / safe_lengths**2, 0.0, 1.0)
        offsets = starts + fraction[:, None] * vectors - point
        distances = np.hypot(offsets[:, 0], offsets[:, 1])
        # Each run of consecutive near segments is one pass; keep its closest point.
        near = np.concatenate(([0], (distances <= distances.min() + tolerance).astype(int), [0]))
        edges = np.flatnonzero(np.diff(near))
        best = [a + int(np.argmin(distances[a:b])) for a, b in zip(edges[::2], edges[1::2])]
        candidates.append((start_measures[best] + fraction[best] * lengths[best], distances[best]))

    located = [i for i, cand in enumerate(candidates) if cand is not None]
    measures: VisitMeasures = [None] * len(seq)
    if not located:
        return measures

    # cost[c]: least total cost of the visits so far, ending at candidate c.
    back_pointers: List[np.ndarray] = []
    prev_measures = cost = np.empty(0)
    for step, i in enumerate(located):
        cand_measures, cand_distances = cast("Tuple[np.ndarray, np.ndarray]", candidates[i])
        if step == 0:
            cost = cand_distances
            back_pointers.append(np.zeros(len(cand_measures), dtype=int))
        else:
            backtrack = np.maximum(prev_measures[:, None] - cand_measures[None, :], 0.0)
            totals = cost[:, None] + backtrack
            back_pointers.append(totals.argmin(axis=0))
            cost = totals.min(axis=0) + cand_distances
        prev_measures = cand_measures

    choice = int(cost.argmin())
    for step in range(len(located) - 1, -1, -1):
        i = located[step]
        measures[i] = float(cast("Tuple[np.ndarray, np.ndarray]", candidates[i])[0][choice])
        choice = int(back_pointers[step][choice])
    return measures


def _visit_span(
    measures: Optional[Sequence[Optional[float]]], i0: int, i1: int
) -> Optional[Tuple[float, float]]:
    """Return the measures of visits i0 and i1, or None if either is unknown."""
    if measures is None:
        return None
    m0, m1 = measures[i0], measures[i1]
    if m0 is None or m1 is None:
        return None
    return m0, m1


def _shape_between_measures(
    shape: Optional[LineString],
    span: Optional[Tuple[float, float]],
    padding: float,
) -> Optional[BaseGeometry]:
    """Return the part of a shape between two measures, padded along the line.

    Args:
        shape: Projected route shape, or None.
        span: Distances along the shape of the segment's boundary visits (see
            locate_stops_along_shape), or None.
        padding: Distance (PROJECTED_CRS units) to extend the substring past
            each end, clipped to the shape.

    Returns:
        The substring geometry, or None if the shape or span is missing or
        the substring cannot be built.
    """
    if shape is None or span is None:
        return None
    lo, hi = min(span), max(span)
    try:
        segment = substring(shape, max(0.0, lo - padding), min(shape.length, hi + padding))
    except (GEOSException, ValueError, TypeError):  # defensive: geometries can be weird
        return None
    return None if segment.is_empty else segment


def segment_hausdorff_distance(
    base_shape: Optional[LineString],
    base_span: Optional[Tuple[float, float]],
    other_shape: Optional[LineString],
    other_span: Optional[Tuple[float, float]],
    padding: float,
) -> Optional[float]:
    """Compute Hausdorff distance between two route shapes over a segment.

    Each route's part of the segment runs between the distances along its
    shape of the segment's boundary visits (see locate_stops_along_shape),
    extended by *padding* on both sides and clipped to the shape.

    Args:
        base_shape: Projected shape of the base route, or None.
        base_span: Distances along base_shape of the boundary visits, or None.
        other_shape: Projected shape of the other route, or None.
        other_span: Distances along other_shape of the boundary visits, or None.
        padding: Distance (PROJECTED_CRS units) to extend each part along its
            shape.

    Returns:
        Hausdorff distance in PROJECTED_CRS units between the two parts, or
        None if a shape or span is missing or degenerate.
    """
    if base_span is None or other_span is None:
        return None
    if base_span[0] == base_span[1] or other_span[0] == other_span[1]:
        return None
    seg_base = _shape_between_measures(base_shape, base_span, padding)
    seg_other = _shape_between_measures(other_shape, other_span, padding)
    if seg_base is None or seg_other is None:
        return None
    return float(seg_base.hausdorff_distance(seg_other))


# =============================================================================
# Segment alignment and comparison
# =============================================================================


def find_aligned_common_stops(
    base_seq: Sequence[str],
    other_seq: Sequence[str],
) -> List[Tuple[int, int]]:
    """Find common stops with consistent direction between two sequences.

    Returns the longest list of (base_index, other_index) pairs that serve the
    same stop in the same order on both routes (a longest common subsequence
    of the two stop sequences). Every occurrence of a repeated stop is
    eligible, so a loop that revisits a stop can align on whichever visit
    keeps the most stops in order. Ties go to the earliest usable occurrence
    in other_seq.

    Args:
        base_seq: Ordered list of stop keys for the base route.
        other_seq: Ordered list of stop keys for the other route.

    Returns:
        List of (base_index, other_index) for aligned common stops in order.
    """
    shared = set(base_seq).intersection(other_seq)
    base_idx = [i for i, s in enumerate(base_seq) if s in shared]
    other_idx = [j for j, s in enumerate(other_seq) if s in shared]
    n_base, n_other = len(base_idx), len(other_idx)

    # lcs[a][b]: most pairs alignable between base_idx[a:] and other_idx[b:].
    lcs = [[0] * (n_other + 1) for _ in range(n_base + 1)]
    for a in range(n_base - 1, -1, -1):
        for b in range(n_other - 1, -1, -1):
            if base_seq[base_idx[a]] == other_seq[other_idx[b]]:
                lcs[a][b] = lcs[a + 1][b + 1] + 1
            else:
                lcs[a][b] = max(lcs[a + 1][b], lcs[a][b + 1])

    aligned: List[Tuple[int, int]] = []
    a = b = 0
    while a < n_base and b < n_other:
        if base_seq[base_idx[a]] == other_seq[other_idx[b]]:
            aligned.append((base_idx[a], other_idx[b]))
            a += 1
            b += 1
        elif lcs[a][b + 1] >= lcs[a + 1][b]:
            b += 1
        else:
            a += 1

    return aligned


def unique_preserve_order(items: Iterable[str]) -> List[str]:
    """Return unique items in the order of first appearance.

    Args:
        items: Iterable of strings.

    Returns:
        List of unique strings in original order.
    """
    seen: Set[str] = set()
    result: List[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _stop_near_shape(
    stop_key: str,
    shape: Optional[BaseGeometry],
    stops_gdf_proj: gpd.GeoDataFrame,
    max_dist: float,
) -> bool:
    """Return True if stop_key's projected geometry is within max_dist of shape.

    max_dist is in PROJECTED_CRS units.
    """
    if shape is None or stop_key not in stops_gdf_proj.index:
        return False
    stop_geom = cast("Point", stops_gdf_proj.loc[stop_key, "geometry"])
    return float(stop_geom.distance(shape)) <= max_dist


def compare_segments_for_route_pair(
    base_key: RouteKey,
    other_key: RouteKey,
    sequences: Mapping[RouteKey, Sequence[str]],
    stop_names: Mapping[str, str],
    shapes_proj: Mapping[RouteKey, Optional[LineString]],
    stops_gdf_proj: gpd.GeoDataFrame,
    max_shape_hausdorff_m: Optional[float],
    max_stop_to_shape_m: float,
    segment_measure_padding_m: float,
    stop_measures: Optional[Mapping[RouteKey, Sequence[Optional[float]]]] = None,
) -> List[Dict[str, object]]:
    """Compare shared segments between two routes using sequences + shapes.

    Design:
      - Use logical stop sequences to identify candidate segments:
          * consecutive shared stops (in the same order on both routes)
            define a segment boundary.
      - For each segment, optionally apply a geometry gating step:
          * Build route-substrings between the segment's boundary visits on
            each shape, located in trip order (locate_stops_along_shape), so
            the closing leg of a loop is not mistaken for its first leg.
          * If the segment Hausdorff distance exceeds max_shape_hausdorff_m,
            treat this as a divergent corridor and skip the segment.
      - For segments that pass gating, compare interior subsequences:
          * base_interior = stops between boundaries on the base.
          * other_interior = stops between boundaries on the other.
          * Any stop present only on the other route's interior is flagged,
            but only if it lies within max_stop_to_shape_m meters of the base
            route's shape between the segment's boundary stops (padded by
            segment_measure_padding_m along the shape).

    This generalizes the 2-1-2 pattern to arbitrary interior lengths. The
    three distance settings are in metres; they are converted to the units of
    stops_gdf_proj's CRS (e.g., US survey feet) before use.

    Args:
        base_key: (route_id, direction_id) for the base route.
        other_key: (route_id, direction_id) for the other route.
        sequences: Mapping from route key to ordered stop key list.
        stop_names: Mapping from stop key to stop_name.
        shapes_proj: Mapping from route key to projected LineString.
        stops_gdf_proj: Stops GeoDataFrame (PROJECTED_CRS), indexed by stop key.
        max_shape_hausdorff_m: Maximum allowed Hausdorff distance (meters)
            between the two route substrings for a segment to be considered
            "same corridor". If None, geometry gating is disabled.
        max_stop_to_shape_m: Maximum distance (meters) from a stop to the
            base route's shape, between the segment's boundary stops, for it
            to be retained as a "missing" candidate.
        segment_measure_padding_m: Padding (meters) to extend the segment on
            both sides along each shape when computing the substrings for the
            Hausdorff gate and the proximity test.
        stop_measures: Optional precomputed locate_stops_along_shape result
            per route key, aligned with *sequences* and *shapes_proj*. Routes
            missing from it are located here.

    Returns:
        List of dictionaries describing segment-level stop mismatches.

    Raises:
        ValueError: If stops_gdf_proj's CRS is set but is not projected.
    """
    base_seq = sequences.get(base_key)
    other_seq = sequences.get(other_key)
    if base_seq is None or other_seq is None:
        return []

    if not base_seq or not other_seq:
        return []

    # Shared stops must exist at all.
    shared_stops = set(base_seq).intersection(other_seq)
    if len(shared_stops) < MIN_SHARED_STOPS_FOR_PAIR:
        return []

    aligned_pairs = find_aligned_common_stops(base_seq, other_seq)
    if len(aligned_pairs) < 2:
        return []

    # Distance settings, converted from metres to the CRS's units.
    metres_per_unit = crs_metres_per_unit(stops_gdf_proj.crs)
    max_hausdorff = (
        None if max_shape_hausdorff_m is None else max_shape_hausdorff_m / metres_per_unit
    )
    max_stop_to_shape = max_stop_to_shape_m / metres_per_unit
    padding = segment_measure_padding_m / metres_per_unit

    def _route_geometry(
        key: RouteKey, seq: Sequence[str]
    ) -> Tuple[Optional[LineString], Optional[Sequence[Optional[float]]]]:
        shape = shapes_proj.get(key)
        if shape is None:
            return None, None
        if stop_measures is not None and key in stop_measures:
            return shape, stop_measures[key]
        return shape, locate_stops_along_shape(seq, shape, stops_gdf_proj, max_stop_to_shape)

    base_shape, base_measures = _route_geometry(base_key, base_seq)
    other_shape, other_measures = _route_geometry(other_key, other_seq)

    results: List[Dict[str, object]] = []
    base_route_id, base_dir = base_key
    other_route_id, other_dir = other_key

    for (i0, j0), (i1, j1) in zip(aligned_pairs[:-1], aligned_pairs[1:]):
        # The span test applies to either route: a base that runs A -> C
        # directly (span 1) still has a segment if the other runs A -> B -> C.
        if max(i1 - i0, j1 - j0) < MIN_SEGMENT_SPAN_STOPS:
            continue

        start_key = base_seq[i0]
        end_key = base_seq[i1]
        # j0, j1 are already aligned; no recheck needed
        base_span = _visit_span(base_measures, i0, i1)

        # Optional segment-level geometry gating.
        if max_hausdorff is not None:
            seg_hd = segment_hausdorff_distance(
                base_shape=base_shape,
                base_span=base_span,
                other_shape=other_shape,
                other_span=_visit_span(other_measures, j0, j1),
                padding=padding,
            )
            # If we got a valid distance and it's too large, treat this as a
            # divergent corridor and skip the segment.
            if seg_hd is not None and seg_hd > max_hausdorff:
                continue

        # Interior subsequences between the boundary stops. A loop can revisit
        # a boundary stop inside the segment; the base serves that stop at the
        # boundary, so it is never a candidate.
        boundary = (start_key, end_key)
        base_interior = [s for s in base_seq[i0 + 1 : i1] if s not in boundary]
        other_interior = [s for s in other_seq[j0 + 1 : j1] if s not in boundary]

        # Deduplicate while preserving order.
        def _unique_preserve_order(seq: Sequence[str]) -> List[str]:
            seen_local: Set[str] = set()
            out: List[str] = []
            for x in seq:
                if x in seen_local:
                    continue
                seen_local.add(x)
                out.append(x)
            return out

        base_interior_u = _unique_preserve_order(base_interior)
        other_interior_u = _unique_preserve_order(other_interior)

        # If both interiors are empty, nothing to compare.
        if not base_interior_u and not other_interior_u:
            continue

        set_base_int = set(base_interior_u)
        set_other_int = set(other_interior_u)

        stops_only_on_base = [s for s in base_interior_u if s not in set_other_int]
        stops_only_on_other = [s for s in other_interior_u if s not in set_base_int]

        # If there are no unique stops, this segment is consistent.
        if not stops_only_on_base and not stops_only_on_other:
            continue

        # Filter false-positive candidates: a stop is only a real "miss" if it
        # physically lies near the base route's path through this segment,
        # not merely near some other part of the base's shape.
        base_segment_proj = _shape_between_measures(base_shape, base_span, padding)

        stops_only_on_other = [
            s
            for s in stops_only_on_other
            if _stop_near_shape(s, base_segment_proj, stops_gdf_proj, max_stop_to_shape)
        ]

        if not stops_only_on_other:  # nothing missing from base in this segment
            continue

        results.append(
            {
                "missing_route_id": base_route_id,
                "missing_route_direction_id": base_dir,
                "reference_route_id": other_route_id,
                "reference_route_direction_id": other_dir,
                "segment_start_stop_key": start_key,
                "segment_start_stop_name": stop_names.get(start_key, ""),
                "segment_end_stop_key": end_key,
                "segment_end_stop_name": stop_names.get(end_key, ""),
                "candidate_missing_stop_keys": ";".join(stops_only_on_other),
                "candidate_missing_stop_names": ";".join(
                    stop_names.get(s, "") for s in stops_only_on_other
                ),
            }
        )

    return results


# =============================================================================
# Direction alignment, aggregation, and intra-route analysis
# =============================================================================


def sequences_are_reversed(base_seq: Sequence[str], other_seq: Sequence[str]) -> bool:
    """Return True if other_seq runs in the opposite direction to base_seq.

    Aligns other_seq with base_seq as given and reversed, using
    find_aligned_common_stops so every visit to a repeated stop counts, and
    compares how many shared stops each order keeps in sequence. A loop that
    returns to its first stop (A-B-C-A) therefore still runs the same way as
    a route serving A-B-X-C. Returns False when fewer than 2 shared stops
    exist.

    Args:
        base_seq: Ordered stop keys for the base route.
        other_seq: Ordered stop keys for the other route.

    Returns:
        True if more shared stops align with other_seq reversed than as given.
    """
    forward = len(find_aligned_common_stops(base_seq, other_seq))
    backward = len(find_aligned_common_stops(base_seq, list(reversed(other_seq))))
    return backward > forward


def aggregate_candidates(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate segment-level flags into a per-stop suspicion score.

    Each row in the output describes a single (missing_route_id,
    missing_route_direction_id, stop_key) triple and reports how many
    distinct reference routes also serve that stop.  A stop corroborated
    by many reference routes is more suspicious than one flagged by a single
    reference.

    Args:
        df: Segment-level mismatch DataFrame produced by run_segment_comparison.

    Returns:
        Aggregated DataFrame sorted by n_reference_routes descending, or an
        empty DataFrame with the aggregate columns if input is empty.
    """
    if df.empty:
        return pd.DataFrame(columns=AGGREGATE_COLUMNS)
    exploded = df.assign(stop_key=df["candidate_missing_stop_keys"].str.split(";")).explode(
        "stop_key"
    )
    exploded = exploded[exploded["stop_key"].astype(bool)]
    agg = (
        exploded.groupby(
            ["missing_route_id", "missing_route_direction_id", "stop_key"],
            as_index=False,
        )
        .agg(
            n_reference_routes=("reference_route_id", "nunique"),
            reference_route_ids=(
                "reference_route_id",
                lambda s: ";".join(sorted(set(s))),
            ),
            example_segments=("segment_start_stop_key", "count"),
        )
        .sort_values("n_reference_routes", ascending=False)
    )
    return agg


def skipped_positions(sub: Sequence[str], full: Sequence[str]) -> Optional[List[int]]:
    """Return the positions in full that sub skips, if sub is a subsequence.

    Each item of sub is matched to its earliest available occurrence in full,
    so a skipped repeat visit is found by position: A-B-X-C skips position 3
    (the second B) of A-B-X-B-C, although both sequences contain B.

    Args:
        sub: Candidate subsequence.
        full: Sequence that may contain sub's items in the same order.

    Returns:
        Indices of full that no item of sub matched, in order, or None if sub
        cannot be obtained from full by deleting items only.
    """
    matched: Set[int] = set()
    pos = 0
    for item in sub:
        try:
            pos = full.index(item, pos)
        except ValueError:
            return None
        matched.add(pos)
        pos += 1
    return [i for i in range(len(full)) if i not in matched]


def is_ordered_subsequence(sub: Sequence[str], full: Sequence[str]) -> bool:
    """Return True if sub can be obtained from full by deleting items only.

    Args:
        sub: Candidate subsequence.
        full: Sequence that may contain sub's items in the same order.

    Returns:
        True if every item of sub appears in full, in order.
    """
    return skipped_positions(sub, full) is not None


def find_intra_route_skipped_stops(
    trips_df: pd.DataFrame,
    stop_times_df: pd.DataFrame,
    stop_key_lookup: Mapping[str, str],
) -> pd.DataFrame:
    """Detect trips that skip stops their siblings on the same route serve.

    For each (route_id, direction_id) the modal stop sequence (most common
    ordered tuple of stop keys) is treated as canonical.  Any trip whose
    sequence is an ordered subsequence of the canonical sequence (it omits
    stops but adds or reorders none) — and whose first and last stops match
    the canonical first and last — is flagged for the stop visits it omits,
    listed in travel order. A skipped second visit to a stop the trip also
    serves earlier (e.g., on a loop) counts as an omission.
    Genuine short-turn or branched patterns are excluded by the first/last
    stop guard, and variants that add or reorder stops (e.g., a deviation)
    by the subsequence test.

    Args:
        trips_df: DataFrame from trips.txt (must include route_id, direction_id,
            trip_id).
        stop_times_df: DataFrame from stop_times.txt (must include trip_id,
            stop_id, stop_sequence).
        stop_key_lookup: Mapping from stop_id to logical stop key.

    Returns:
        DataFrame with columns: route_id, direction_id, trip_id,
        n_canonical_trips, missing_stop_keys.
    """
    merged = stop_times_df.merge(
        trips_df[["trip_id", "route_id", "direction_id"]], on="trip_id"
    ).sort_values(["trip_id", "stop_sequence"])
    merged["stop_key"] = merged["stop_id"].map(stop_key_lookup)
    merged = merged.dropna(subset=["stop_key"])

    trip_seqs = merged.groupby(["route_id", "direction_id", "trip_id"])["stop_key"].apply(
        lambda s: tuple(s)
    )

    rows: List[Dict[str, object]] = []
    for group_key, group in trip_seqs.groupby(level=[0, 1]):
        # Grouping on two index levels yields a 2-tuple key; pandas-stubs types it
        # as the scalar union, which does not unpack.
        rid, did = cast("Tuple[object, object]", group_key)
        seqs = group.tolist()
        counter: Counter = Counter(seqs)
        canonical, n_canonical = counter.most_common(1)[0]
        for trip_id, seq in zip(group.index.get_level_values("trip_id"), seqs):
            if seq == canonical:
                continue
            if not seq or seq[0] != canonical[0] or seq[-1] != canonical[-1]:
                continue  # genuine short-turn or branch
            skipped = skipped_positions(seq, canonical)
            if skipped is None:
                continue  # adds or reorders stops: a different pattern, not an omission
            if skipped:
                rows.append(
                    {
                        "route_id": rid,
                        "direction_id": did,
                        "trip_id": trip_id,
                        "n_canonical_trips": n_canonical,
                        "missing_stop_keys": ";".join(canonical[i] for i in skipped),
                    }
                )
    return pd.DataFrame(rows, columns=INTRA_ROUTE_COLUMNS)


# =============================================================================
# Plotting helpers
# =============================================================================


def _find_segment_indices(
    seq: Sequence[str],
    start_key: str,
    end_key: str,
) -> Tuple[int, int]:
    """Find index span [i0, i1] for a segment between two shared stops.

    Uses the first occurrence of start_key, and the first occurrence of end_key
    after that.

    Args:
        seq: Ordered stop key sequence.
        start_key: Start stop key.
        end_key: End stop key.

    Returns:
        Tuple of (start_index, end_index).

    Raises:
        KeyError: If start or end stop are not found in the expected order.
    """
    try:
        i0 = seq.index(start_key)
    except ValueError as exc:
        msg = f"Start stop key {start_key} not in sequence."
        raise KeyError(msg) from exc

    try:
        i1 = seq.index(end_key, i0 + 1)
    except ValueError as exc:
        msg = f"End stop key {end_key} not found in sequence after start ({start_key})."
        raise KeyError(msg) from exc

    return i0, i1


def _parse_semicolon_list(value: str) -> List[str]:
    """Parse a semicolon-separated string into a list of non-empty tokens.

    Args:
        value: Semicolon-separated string.

    Returns:
        List of non-empty tokens. Empty/None input yields an empty list.
    """
    if not isinstance(value, str) or not value:
        return []
    return [token for token in value.split(";") if token]


def _sanitize_token(name: str) -> str:
    """Reduce a route/direction/stop label to a filesystem-safe token."""
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name).strip()).strip("_")
    return token or "unnamed"


def plot_mismatch_segment(
    row: pd.Series,
    route_sequences: Mapping[RouteKey, Sequence[str]],
    route_shapes_geo: Mapping[RouteKey, LineString],
    stops_gdf_geo: gpd.GeoDataFrame,
    stop_names: Mapping[str, str],
    plot_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Create a PNG plot for one mismatched segment.

    Args:
        row: Row from the mismatch DataFrame.
        route_sequences: Mapping from (route_id, direction_id) to stop sequences.
        route_shapes_geo: Mapping from (route_id, direction_id) to LineString
            geometries in GTFS_CRS for plotting.
        stops_gdf_geo: Stops GeoDataFrame (GTFS_CRS), indexed by logical stop key.
        stop_names: Mapping from logical stop key to stop_name.
        plot_dir: Folder for the PNG (created if needed); defaults to PLOT_DIR.

    Returns:
        Path to the saved PNG file, or None if plotting was not possible.
    """
    base_route_id = str(row["missing_route_id"])
    base_dir = str(row["missing_route_direction_id"])
    other_route_id = str(row["reference_route_id"])
    other_dir = str(row["reference_route_direction_id"])
    start_key = str(row["segment_start_stop_key"])
    end_key = str(row["segment_end_stop_key"])

    base_key: RouteKey = (base_route_id, base_dir)
    other_key: RouteKey = (other_route_id, other_dir)

    base_seq = route_sequences.get(base_key)
    other_seq = route_sequences.get(other_key)
    base_geom = route_shapes_geo.get(base_key)
    other_geom = route_shapes_geo.get(other_key)

    if base_seq is None or other_seq is None:
        logging.info("Skipping plot: missing sequences for %s or %s.", base_key, other_key)
        return None
    if base_geom is None or other_geom is None:
        logging.info("Skipping plot: missing shapes for %s or %s.", base_key, other_key)
        return None

    # run_segment_comparison() compares against a reversed reference when it
    # runs the corridor the opposite way; use the same order here.
    if sequences_are_reversed(base_seq, other_seq):
        other_seq = list(reversed(other_seq))

    try:
        i0, i1 = _find_segment_indices(base_seq, start_key, end_key)
        j0, j1 = _find_segment_indices(other_seq, start_key, end_key)
    except KeyError as exc:
        logging.info("Skipping plot for %s vs %s: %s", base_key, other_key, exc)
        return None

    base_segment_keys = base_seq[i0 : i1 + 1]
    other_segment_keys = other_seq[j0 : j1 + 1]

    candidate_missing = set(_parse_semicolon_list(row.get("candidate_missing_stop_keys", "")))

    base_interior = set(base_segment_keys[1:-1])
    other_interior = set(other_segment_keys[1:-1])

    shared_interior = base_interior.intersection(other_interior) - candidate_missing

    fig, ax = plt.subplots(figsize=(6, 6))

    # Plot route shapes (under stops).
    x_b, y_b = base_geom.xy
    x_o, y_o = other_geom.xy
    ax.plot(
        x_b,
        y_b,
        label=f"{base_route_id} dir {base_dir}",
        linewidth=2,
        zorder=LINE_ZORDER,
    )
    ax.plot(
        x_o,
        y_o,
        label=f"{other_route_id} dir {other_dir}",
        linestyle="--",
        linewidth=2,
        zorder=LINE_ZORDER,
    )

    def _scatter_keys(
        keys: Iterable[str],
        marker: str,
        size: float,
        label: str,
    ) -> None:
        xs: List[float] = []
        ys: List[float] = []
        for key in keys:
            if key not in stops_gdf_geo.index:
                continue
            pt = cast("Point", stops_gdf_geo.loc[key, "geometry"])
            xs.append(pt.x)
            ys.append(pt.y)
        if xs:
            ax.scatter(
                xs,
                ys,
                marker=marker,
                s=size,
                label=label,
                zorder=STOP_ZORDER,
            )

    # Start/end stops.
    _scatter_keys([start_key, end_key], marker="o", size=40, label="segment boundary")

    # Shared interior stops.
    _scatter_keys(shared_interior, marker=".", size=25, label="shared interior")

    # Candidate missing stops (on reference route, absent from missing route).
    _scatter_keys(candidate_missing, marker="v", size=45, label="candidate missing stops")

    # Annotate candidate missing stops.
    for key in sorted(candidate_missing):
        if key not in stops_gdf_geo.index:
            continue
        pt = cast("Point", stops_gdf_geo.loc[key, "geometry"])
        label = stop_names.get(key, key)
        ax.annotate(
            label,
            (pt.x, pt.y),
            textcoords="offset points",
            xytext=(2, 2),
            fontsize=7,
            zorder=TEXT_ZORDER,
        )

    title = (
        f"{base_route_id} dir {base_dir} vs {other_route_id} dir {other_dir}\n"
        f"{start_key} ({stop_names.get(start_key, '')}) -> "
        f"{end_key} ({stop_names.get(end_key, '')})"
    )
    ax.set_title(title)
    ax.legend(loc="best", fontsize=8)
    ax.set_aspect("equal", adjustable="datalim")
    ax.grid(True, linewidth=0.3, zorder=GRID_ZORDER)

    safe_base = f"{_sanitize_token(base_route_id)}_{_sanitize_token(base_dir)}"
    safe_other = f"{_sanitize_token(other_route_id)}_{_sanitize_token(other_dir)}"
    safe_start = _sanitize_token(start_key)
    safe_end = _sanitize_token(end_key)
    filename = f"seg_{safe_base}_vs_{safe_other}_{safe_start}_{safe_end}.png"
    out_dir = PLOT_DIR if plot_dir is None else plot_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename

    fig.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)

    logging.info("Saved plot: %s", out_path)
    return out_path


def plot_route_pair_overview(
    base_key: RouteKey,
    other_key: RouteKey,
    ctx: GTFSContext,
    buffer_m: float,
    plot_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Plot an overview of a route pair and an additional side-by-side view.

    The combined overview plot shows:
      - Base and comparison route shapes with buffers.
      - Shared stops between the two sequences.
      - Stops only on the base or only on the other sequence, each split into:
          * "corridor" (within buffer of both shapes)
          * "off-corridor" (outside buffer of at least one shape).

    The side-by-side plot shows:
      - Left: base route + its relevant stops.
      - Right: other route + its relevant stops.

    Args:
        base_key: (route_id, direction_id) for the base route.
        other_key: (route_id, direction_id) for the comparison route.
        ctx: GTFSContext with sequences, shapes, and stops.
        buffer_m: Buffer distance in meters for each route shape; also used as
            the distance threshold for classifying corridor vs off-corridor
            non-shared stops.
        plot_dir: Folder for the PNGs (created if needed); defaults to PLOT_DIR.

    Returns:
        Path to the saved combined PNG file, or None if plotting was not
        possible. The side-by-side PNG is also written but its path is not
        returned.
    """
    base_seq = ctx.route_sequences.get(base_key)
    other_seq = ctx.route_sequences.get(other_key)
    if base_seq is None or other_seq is None:
        return None

    base_geom_geo = ctx.route_shapes_geo.get(base_key)
    other_geom_geo = ctx.route_shapes_geo.get(other_key)
    base_geom_proj = ctx.route_shapes_proj.get(base_key)
    other_geom_proj = ctx.route_shapes_proj.get(other_key)

    if base_geom_geo is None or other_geom_geo is None:
        return None
    if base_geom_proj is None or other_geom_proj is None:
        return None

    base_route_id, base_dir = base_key
    other_route_id, other_dir = other_key

    shared = set(base_seq).intersection(other_seq)
    base_only = set(base_seq) - shared
    other_only = set(other_seq) - shared

    # buffer_m in PROJECTED_CRS units (e.g., US survey feet).
    buffer_dist = buffer_m / crs_metres_per_unit(PROJECTED_CRS)

    # --------------------------------------------------------------------- #
    # Helpers shared by both plots
    # --------------------------------------------------------------------- #
    def _plot_route_with_buffer(
        ax: Axes,
        geom_geo: LineString,
        geom_proj: LineString,
        label: str,
        linestyle: str,
    ) -> None:
        """Plot a route LineString and its buffer on the given axis."""
        if buffer_dist > 0.0:
            buf_proj = geom_proj.buffer(buffer_dist)
            buf_geo = gpd.GeoSeries([buf_proj], crs=PROJECTED_CRS).to_crs(GTFS_CRS).iloc[0]
            if buf_geo.geom_type == "Polygon":
                x_buf, y_buf = buf_geo.exterior.xy
                ax.fill(
                    x_buf,
                    y_buf,
                    alpha=0.15,
                    zorder=BUFFER_ZORDER,
                )
            elif buf_geo.geom_type == "MultiPolygon":
                for poly in buf_geo.geoms:
                    x_buf, y_buf = poly.exterior.xy
                    ax.fill(
                        x_buf,
                        y_buf,
                        alpha=0.15,
                        zorder=BUFFER_ZORDER,
                    )

        x, y = geom_geo.xy
        ax.plot(
            x,
            y,
            label=label,
            linestyle=linestyle,
            linewidth=2,
            zorder=LINE_ZORDER,
        )

    def _scatter_keys(
        ax: Axes,
        keys: Iterable[str],
        marker: str,
        size: float,
        label: str,
    ) -> None:
        """Scatter a set of stops (using geographic CRS for plotting)."""
        xs: List[float] = []
        ys: List[float] = []
        for key in keys:
            if key not in ctx.stops_gdf_geo.index:
                continue
            pt = cast("Point", ctx.stops_gdf_geo.loc[key, "geometry"])
            xs.append(pt.x)
            ys.append(pt.y)
        if xs:
            ax.scatter(
                xs,
                ys,
                marker=marker,
                s=size,
                label=label,
                zorder=STOP_ZORDER,
            )

    def _split_near_far(
        keys: Iterable[str],
        max_dist: float,
    ) -> Tuple[Set[str], Set[str]]:
        """Split stops by distance (CRS units) to BOTH projected shapes."""
        near: Set[str] = set()
        far: Set[str] = set()

        for key in keys:
            if key not in ctx.stops_gdf_proj.index:
                continue
            pt_proj = cast("Point", ctx.stops_gdf_proj.loc[key, "geometry"])
            d_base = pt_proj.distance(base_geom_proj)
            d_other = pt_proj.distance(other_geom_proj)

            if d_base <= max_dist and d_other <= max_dist:
                near.add(key)
            else:
                far.add(key)

        return near, far

    base_only_near, base_only_far = _split_near_far(base_only, buffer_dist)
    other_only_near, other_only_far = _split_near_far(other_only, buffer_dist)

    # --------------------------------------------------------------------- #
    # 1) Combined overview plot
    # --------------------------------------------------------------------- #
    fig, ax = plt.subplots(figsize=(6, 6))

    _plot_route_with_buffer(
        ax=ax,
        geom_geo=base_geom_geo,
        geom_proj=base_geom_proj,
        label=f"{base_route_id} dir {base_dir}",
        linestyle="-",
    )
    _plot_route_with_buffer(
        ax=ax,
        geom_geo=other_geom_geo,
        geom_proj=other_geom_proj,
        label=f"{other_route_id} dir {other_dir}",
        linestyle="--",
    )

    _scatter_keys(ax, shared, marker=".", size=20, label="shared stops")

    _scatter_keys(
        ax,
        base_only_near,
        marker="^",
        size=55,
        label="only on base (corridor)",
    )
    _scatter_keys(
        ax,
        other_only_near,
        marker="v",
        size=55,
        label="only on other (corridor)",
    )

    _scatter_keys(
        ax,
        base_only_far,
        marker="^",
        size=30,
        label="only on base (off-corridor)",
    )
    _scatter_keys(
        ax,
        other_only_far,
        marker="v",
        size=30,
        label="only on other (off-corridor)",
    )

    title = f"Overview: {base_route_id} dir {base_dir} vs {other_route_id} dir {other_dir}"
    ax.set_title(title)
    ax.set_aspect("equal", adjustable="datalim")
    ax.grid(True, linewidth=0.3, zorder=GRID_ZORDER)
    ax.legend(loc="best", fontsize=8)

    safe_base = f"{_sanitize_token(base_route_id)}_{_sanitize_token(base_dir)}"
    safe_other = f"{_sanitize_token(other_route_id)}_{_sanitize_token(other_dir)}"
    filename_combined = f"overview_{safe_base}_vs_{safe_other}.png"

    out_dir = PLOT_DIR if plot_dir is None else plot_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path_combined = out_dir / filename_combined
    fig.savefig(out_path_combined, dpi=150, bbox_inches="tight")
    plt.close(fig)

    logging.info("Saved overview plot: %s", out_path_combined)

    # --------------------------------------------------------------------- #
    # 2) Side-by-side plot
    # --------------------------------------------------------------------- #
    fig2, (ax_left, ax_right) = plt.subplots(
        nrows=1,
        ncols=2,
        figsize=(10, 5),
    )

    # Compute common bounds so both panels use the same extent.
    all_x: List[float] = []
    all_y: List[float] = []
    for geom in (base_geom_geo, other_geom_geo):
        x_vals, y_vals = geom.xy
        all_x.extend(x_vals)
        all_y.extend(y_vals)
    if all_x and all_y:
        x_min, x_max = min(all_x), max(all_x)
        y_min, y_max = min(all_y), max(all_y)
        for ax_sub in (ax_left, ax_right):
            ax_sub.set_xlim(x_min, x_max)
            ax_sub.set_ylim(y_min, y_max)

    # Left panel: base route.
    _plot_route_with_buffer(
        ax=ax_left,
        geom_geo=base_geom_geo,
        geom_proj=base_geom_proj,
        label=f"{base_route_id} dir {base_dir}",
        linestyle="-",
    )
    _scatter_keys(ax_left, shared, marker=".", size=20, label="shared stops")
    _scatter_keys(
        ax_left,
        base_only_near,
        marker="^",
        size=55,
        label="only on base (corridor)",
    )
    _scatter_keys(
        ax_left,
        base_only_far,
        marker="^",
        size=30,
        label="only on base (off-corridor)",
    )
    ax_left.set_title(f"{base_route_id} dir {base_dir}")
    ax_left.set_aspect("equal", adjustable="datalim")
    ax_left.grid(True, linewidth=0.3, zorder=GRID_ZORDER)
    ax_left.legend(loc="best", fontsize=7)

    # Right panel: other route.
    _plot_route_with_buffer(
        ax=ax_right,
        geom_geo=other_geom_geo,
        geom_proj=other_geom_proj,
        label=f"{other_route_id} dir {other_dir}",
        linestyle="-",
    )
    _scatter_keys(ax_right, shared, marker=".", size=20, label="shared stops")
    _scatter_keys(
        ax_right,
        other_only_near,
        marker="v",
        size=55,
        label="only on other (corridor)",
    )
    _scatter_keys(
        ax_right,
        other_only_far,
        marker="v",
        size=30,
        label="only on other (off-corridor)",
    )
    ax_right.set_title(f"{other_route_id} dir {other_dir}")
    ax_right.set_aspect("equal", adjustable="datalim")
    ax_right.grid(True, linewidth=0.3, zorder=GRID_ZORDER)
    ax_right.legend(loc="best", fontsize=7)

    fig2.suptitle(
        f"Side-by-side: {base_route_id} dir {base_dir} vs {other_route_id} dir {other_dir}"
    )

    filename_side = f"overview_{safe_base}_vs_{safe_other}_side_by_side.png"
    out_path_side = out_dir / filename_side
    fig2.savefig(out_path_side, dpi=150, bbox_inches="tight")
    plt.close(fig2)

    logging.info("Saved side-by-side overview plot: %s", out_path_side)

    return out_path_combined


# =============================================================================
# Orchestration
# =============================================================================


def warn_about_routes_without_shapes(
    route_keys: Sequence[RouteKey],
    route_shapes_proj: Mapping[RouteKey, LineString],
) -> List[RouteKey]:
    """Log which geometry-based checks cannot run for routes without a shape.

    A route has no usable shape when the feed has no shapes.txt, its
    representative trip has no shape_id, or that shape_id is not in
    shapes.txt.

    Args:
        route_keys: Route/direction keys taking part in the analysis.
        route_shapes_proj: Mapping from route key to projected shape.

    Returns:
        The keys in route_keys that have no shape, in their original order.
    """
    missing = [key for key in route_keys if key not in route_shapes_proj]
    if missing:
        logging.warning(
            "%d of %d route/direction(s) have no usable shape (e.g., %s). For these, "
            "the geometry-based checks did not run: (1) the test of whether a stop "
            "another route serves lies on their path, so %s and %s report no skipped "
            "stops on them; (2) the corridor (Hausdorff) check when they are the "
            "reference route; (3) comparisons with routes they meet only at terminals "
            "while SKIP_TERMINAL_ONLY_PAIRS is True; (4) their plots. The within-route "
            "check (%s) does not use shapes and is unaffected.",
            len(missing),
            len(route_keys),
            ", ".join(f"{route_id} dir {direction_id}" for route_id, direction_id in missing[:5]),
            OUTPUT_FILENAME,
            AGGREGATE_FILENAME,
            INTRA_ROUTE_FILENAME,
        )
    return missing


def prepare_gtfs_context() -> GTFSContext:
    """Load GTFS and build all derived structures needed for QA and plotting.

    Returns:
        GTFSContext containing DataFrames, GeoDataFrames, sequences, shapes,
        and route key sets.

    Raises:
        FileNotFoundError: If a required GTFS file is missing.
        ValueError: If a GTFS file cannot be parsed, or PROJECTED_CRS is not
            a projected CRS.
    """
    # Fail before loading the feed if distances cannot be measured.
    metres_per_unit = crs_metres_per_unit(PROJECTED_CRS)

    logging.info("Loading GTFS tables from: %s", GTFS_DIR)
    tables = load_gtfs_tables(GTFS_DIR)

    stops_df = tables["stops"]
    trips_df = tables["trips"]
    stop_times_df = tables["stop_times"]
    shapes_df = tables["shapes"]
    routes_df = tables["routes"]

    route_id_whitelist = build_route_id_whitelist(
        routes_df=routes_df,
        route_name_whitelist=load_id_set(
            list(ROUTE_NAME_WHITELIST), ROUTE_NAME_WHITELIST_FILE, kind="whitelisted route name"
        ),
        route_name_field=ROUTE_NAME_WHITELIST_FIELD,
        route_id_whitelist=load_id_set(
            list(ROUTE_ID_WHITELIST), ROUTE_ID_WHITELIST_FILE, kind="whitelisted route"
        ),
    )

    logging.info("Building shapes GeoDataFrame...")
    shapes_gdf_geo = build_shapes_gdf(shapes_df, GTFS_CRS)
    shapes_gdf_proj = shapes_gdf_geo.to_crs(PROJECTED_CRS)

    logging.info(
        "Choosing representative trip_ids per (route, direction) based on "
        "trips with the most stops..."
    )
    rep_trip_ids = choose_representative_trip_ids_max_stops(
        trips_df=trips_df,
        stop_times_df=stop_times_df,
    )

    logging.info("Selecting the representative trips' shapes...")
    reps = select_representative_shapes(trips_df, rep_trip_ids)

    logging.info("Building stop key and name lookups...")
    stop_key_lookup = build_stop_key_lookup(stops_df, STOP_KEY_FIELD)
    stop_names = build_stop_names_lookup(stops_df, STOP_KEY_FIELD)

    logging.info("Building route sequences from representative trips...")
    route_sequences = build_route_sequences(
        stop_times_df=stop_times_df,
        stop_key_lookup=stop_key_lookup,
        rep_trip_ids=rep_trip_ids,
    )

    if not route_sequences:
        logging.info("No route sequences could be built. Nothing to compare.")
        return GTFSContext(
            stops_df=stops_df,
            trips_df=trips_df,
            stop_times_df=stop_times_df,
            shapes_df=shapes_df,
            routes_df=routes_df,
            stops_gdf_geo=gpd.GeoDataFrame(),
            stops_gdf_proj=gpd.GeoDataFrame(),
            stop_key_lookup=stop_key_lookup,
            stop_names=stop_names,
            route_sequences={},
            route_shapes_geo={},
            route_shapes_proj={},
            route_stop_measures={},
            all_route_keys=[],
            base_route_keys=[],
            route_id_whitelist=route_id_whitelist,
        )

    logging.info("Building route shapes for plotting and distance calculations...")
    route_shapes_geo = build_route_shapes_from_reps(reps, shapes_gdf_geo)
    route_shapes_proj = build_route_shapes_from_reps(reps, shapes_gdf_proj)

    logging.info("Building stops GeoDataFrames...")
    stops_gdf_geo = build_stops_gdf(stops_df, GTFS_CRS, STOP_KEY_FIELD)
    stops_gdf_proj = stops_gdf_geo.to_crs(PROJECTED_CRS)

    logging.info("Locating each route's stop visits along its shape...")
    tolerance = MAX_STOP_TO_SHAPE_M / metres_per_unit
    route_stop_measures = {
        key: locate_stops_along_shape(seq, route_shapes_proj[key], stops_gdf_proj, tolerance)
        for key, seq in route_sequences.items()
        if key in route_shapes_proj
    }

    all_route_keys = list(route_sequences.keys())

    if TARGET_ROUTE_IDS:
        base_keys = [key for key in all_route_keys if key[0] in TARGET_ROUTE_IDS]
    else:
        base_keys = all_route_keys

    base_keys = [key for key in base_keys if key[0] not in route_id_whitelist]

    logging.info(
        "Prepared %d route/direction pairs; %d selected as base.",
        len(all_route_keys),
        len(base_keys),
    )
    warn_about_routes_without_shapes(
        [key for key in all_route_keys if key[0] not in route_id_whitelist], route_shapes_proj
    )

    return GTFSContext(
        stops_df=stops_df,
        trips_df=trips_df,
        stop_times_df=stop_times_df,
        shapes_df=shapes_df,
        routes_df=routes_df,
        stops_gdf_geo=stops_gdf_geo,
        stops_gdf_proj=stops_gdf_proj,
        stop_key_lookup=stop_key_lookup,
        stop_names=stop_names,
        route_sequences=route_sequences,
        route_shapes_geo=route_shapes_geo,
        route_shapes_proj=route_shapes_proj,
        route_stop_measures=route_stop_measures,
        all_route_keys=all_route_keys,
        base_route_keys=base_keys,
        route_id_whitelist=route_id_whitelist,
    )


def route_pairs_to_compare(
    base_route_keys: Sequence[RouteKey],
    all_route_keys: Sequence[RouteKey],
    route_id_whitelist: Set[str],
) -> List[Tuple[RouteKey, RouteKey]]:
    """List the ordered (base, other) route pairs to compare.

    compare_segments_for_route_pair reports only stops missing from its base
    route, so every pair that includes a base route is listed in both orders:
    once for stops the base route skips, and once for stops the other route
    skips. Pairs with a whitelisted route are left out.

    Args:
        base_route_keys: Route/direction keys selected for analysis.
        all_route_keys: Every route/direction key with a stop sequence.
        route_id_whitelist: route_ids to leave out entirely.

    Returns:
        Ordered (base_key, other_key) pairs, each listed once.
    """
    pairs: Dict[Tuple[RouteKey, RouteKey], None] = {}
    for base_key in base_route_keys:
        if base_key[0] in route_id_whitelist:
            continue
        for other_key in all_route_keys:
            if other_key == base_key or other_key[0] in route_id_whitelist:
                continue
            pairs[(base_key, other_key)] = None
            pairs[(other_key, base_key)] = None
    return list(pairs)


def run_segment_comparison(ctx: GTFSContext) -> pd.DataFrame:
    """Run segment-level stop comparison between routes.

    Each pair of route/directions that includes a base route is compared in
    both orders (see route_pairs_to_compare), identifying segments bounded by
    pairs of shared stops where the interior subsequences differ.

    Geometry is used at the *segment* level via a Hausdorff distance gate
    (configured by MAX_SHAPE_HAUSDORFF_M). For each candidate segment
    between two shared stops, the corresponding shape substrings are
    compared; segments whose substrings are too far apart are treated as
    different corridors and skipped.

    Pairs that share only terminal stops are skipped when either route lacks
    a shape (SKIP_TERMINAL_ONLY_PAIRS), and references that serve the shared
    stops in the opposite order are skipped unless COMPARE_REVERSED_REFERENCES
    is True.

    Args:
        ctx: Prepared GTFSContext.

    Returns:
        DataFrame of segment-level mismatches between routes.
    """
    if not ctx.route_sequences:
        return pd.DataFrame(columns=SEGMENT_COLUMNS)

    pairs = route_pairs_to_compare(ctx.base_route_keys, ctx.all_route_keys, ctx.route_id_whitelist)
    logging.info(
        "Comparing %d ordered route/direction pairs that involve %d base "
        "route/direction(s) out of %d total.",
        len(pairs),
        len(ctx.base_route_keys),
        len(ctx.all_route_keys),
    )

    results: List[Dict[str, object]] = []
    n_reversed_skipped = 0

    for base_key, other_key in pairs:
        base_seq = ctx.route_sequences.get(base_key)
        other_seq = ctx.route_sequences.get(other_key)
        if base_seq is None or other_seq is None:
            continue

        # A pair that shares only terminal stops is compared only when both
        # shapes exist, so the segment geometry can confirm a shared path.
        if (
            SKIP_TERMINAL_ONLY_PAIRS
            and shares_only_terminal_stops(base_seq, other_seq)
            and (base_key not in ctx.route_shapes_proj or other_key not in ctx.route_shapes_proj)
        ):
            continue

        # A reference that runs the corridor in the opposite order can serve
        # opposite-curb stops; compare it only if configured, with its
        # sequence (and shape) reversed so aligned shared-stop pairs are found.
        if sequences_are_reversed(base_seq, other_seq):
            if not COMPARE_REVERSED_REFERENCES:
                n_reversed_skipped += 1
                continue
            effective_other_seq: Sequence[str] = list(reversed(other_seq))
            raw_other_shape = ctx.route_shapes_proj.get(other_key)
            effective_shapes_proj: Mapping[RouteKey, LineString | None] = {
                **ctx.route_shapes_proj,
                other_key: (
                    LineString(list(raw_other_shape.coords)[::-1])
                    if raw_other_shape is not None
                    else raw_other_shape
                ),
            }
            effective_sequences: Mapping[RouteKey, Sequence[str]] = {
                **ctx.route_sequences,
                other_key: effective_other_seq,
            }
            # Visits keep their place on the shape: counted from the far end.
            effective_measures: Mapping[RouteKey, Sequence[Optional[float]]] = (
                ctx.route_stop_measures
            )
            raw_other_measures = ctx.route_stop_measures.get(other_key)
            if raw_other_shape is not None and raw_other_measures is not None:
                other_length = raw_other_shape.length
                effective_measures = {
                    **ctx.route_stop_measures,
                    other_key: [
                        None if m is None else other_length - m
                        for m in reversed(raw_other_measures)
                    ],
                }
        else:
            effective_sequences = ctx.route_sequences
            effective_shapes_proj = ctx.route_shapes_proj
            effective_measures = ctx.route_stop_measures

        segment_results = compare_segments_for_route_pair(
            base_key=base_key,
            other_key=other_key,
            sequences=effective_sequences,
            stop_names=ctx.stop_names,
            shapes_proj=effective_shapes_proj,
            stops_gdf_proj=ctx.stops_gdf_proj,
            max_shape_hausdorff_m=MAX_SHAPE_HAUSDORFF_M,
            max_stop_to_shape_m=MAX_STOP_TO_SHAPE_M,
            segment_measure_padding_m=SEGMENT_MEASURE_PADDING_M,
            stop_measures=effective_measures,
        )

        if segment_results:
            results.extend(segment_results)

    if n_reversed_skipped:
        logging.info(
            "Skipped %d ordered pair(s) whose reference serves the shared stops in the "
            "opposite order (COMPARE_REVERSED_REFERENCES = False).",
            n_reversed_skipped,
        )

    if not results:
        logging.info("No segment-level stop mismatches were identified.")
        return pd.DataFrame(columns=SEGMENT_COLUMNS)

    df = pd.DataFrame(results)
    df = df.sort_values(
        [
            "missing_route_id",
            "missing_route_direction_id",
            "reference_route_id",
            "reference_route_direction_id",
            "segment_start_stop_key",
            "segment_end_stop_key",
        ]
    ).reset_index(drop=True)

    logging.info("Identified %d mismatched segments for review.", len(df))
    return df


def new_plot_run_dir(plot_dir: Path) -> Path:
    """Return an unused folder path under plot_dir for this run's plots.

    The folder is named after the run's start time (with a numeric suffix if
    that name is taken) and is created when the first plot is saved, so plots
    from an earlier run never sit beside the current run's CSVs.

    Args:
        plot_dir: Parent folder for every run's plots (PLOT_DIR).

    Returns:
        Path of a folder that does not exist yet.
    """
    stem = f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    candidate = plot_dir / stem
    suffix = 2
    while candidate.exists():
        candidate = plot_dir / f"{stem}_{suffix}"
        suffix += 1
    return candidate


def run_plotting(ctx: GTFSContext, mismatches_df: pd.DataFrame) -> None:
    """Generate PNG plots for mismatched segments or overview plots if none.

    Plots go to a new run folder under PLOT_DIR (see new_plot_run_dir).

    If mismatches_df is non-empty, one plot is generated per segment showing:
      - Base and other shapes.
      - Segment boundary stops.
      - Shared interior stops.
      - Unique stops on base and other within that segment.

    If mismatches_df is empty, overview plots are generated only for route pairs that:
      - Share at least one logical stop, and
      - Do not overlap solely at terminal stops in both sequences.
    """
    run_plot_dir = new_plot_run_dir(PLOT_DIR)

    # Case 1: we have real segment mismatches -> plot them.
    if not mismatches_df.empty:
        logging.info("Generating plots in: %s", run_plot_dir)
        for _, row in mismatches_df.iterrows():
            plot_mismatch_segment(
                row=row,
                route_sequences=ctx.route_sequences,
                route_shapes_geo=ctx.route_shapes_geo,
                stops_gdf_geo=ctx.stops_gdf_geo,
                stop_names=ctx.stop_names,
                plot_dir=run_plot_dir,
            )
        return

    # Case 2: no mismatches -> optional overview plots, but only where
    # there is a meaningful shared interior stop.
    logging.info(
        "Mismatch DataFrame is empty; generating filtered overview plots only "
        "for route pairs that share interior stops."
    )

    for base_key in ctx.base_route_keys:
        base_seq = ctx.route_sequences.get(base_key)
        if base_seq is None:
            continue

        for other_key in ctx.all_route_keys:
            if other_key == base_key:
                continue
            if other_key[0] in ctx.route_id_whitelist:
                continue

            other_seq = ctx.route_sequences.get(other_key)
            if other_seq is None:
                continue

            # Must share at least one logical stop.
            shared = set(base_seq).intersection(other_seq)
            if not shared:
                continue

            # Skip if they only overlap at terminal stops in both sequences.
            if shares_only_terminal_stops(base_seq, other_seq):
                continue

            # At this point, the pair shares at least one non-terminal stop:
            # generate an overview plot.
            plot_route_pair_overview(
                base_key=base_key,
                other_key=other_key,
                ctx=ctx,
                buffer_m=ROUTE_OVERVIEW_BUFFER_M,
                plot_dir=run_plot_dir,
            )


def main() -> int:
    """Entry point for running the segment stop comparison QA check.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if GTFS_DIR == Path("/path/to/gtfs_directory"):
        logging.warning(
            "GTFS_DIR is still set to a placeholder value. "
            "Please update it in the CONFIGURATION section before running."
        )
        return 2
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    try:
        ctx = prepare_gtfs_context()
    except (FileNotFoundError, ValueError) as exc:
        logging.error("Error during GTFS preparation: %s", exc)
        return 1

    # With no route sequences there is nothing to compare, but the steps below
    # still write header-only CSVs, replacing any from an earlier run.
    try:
        mismatches_df = run_segment_comparison(ctx)
    except (FileNotFoundError, ValueError) as exc:
        logging.error("Error during segment comparison: %s", exc)
        return 1

    # Always write the segment-level CSV, even if it's empty.
    output_path = OUTPUT_DIR / OUTPUT_FILENAME
    mismatches_df.to_csv(output_path, index=False)
    logging.info("Results exported to: %s", output_path)

    # Fix 4: aggregate per-stop suspicion scores and write to a second CSV.
    aggregate_df = aggregate_candidates(mismatches_df)
    agg_path = OUTPUT_DIR / AGGREGATE_FILENAME
    aggregate_df.to_csv(agg_path, index=False)
    logging.info("Stop suspicion scores exported to: %s", agg_path)

    # Fix 5: intra-route trip-level skipped-stop check, written to a third CSV.
    # Limited to the base routes, so TARGET_ROUTE_IDS and the route whitelist
    # apply here exactly as they do to the segment comparison.
    base_route_ids = {route_id for route_id, _ in ctx.base_route_keys}
    intra_route_df = find_intra_route_skipped_stops(
        trips_df=ctx.trips_df[ctx.trips_df["route_id"].isin(base_route_ids)],
        stop_times_df=ctx.stop_times_df,
        stop_key_lookup=ctx.stop_key_lookup,
    )
    intra_path = OUTPUT_DIR / INTRA_ROUTE_FILENAME
    intra_route_df.to_csv(intra_path, index=False)
    logging.info("Intra-route skipped stops exported to: %s", intra_path)

    # Always run plotting; it already knows how to handle the empty case.
    run_plotting(ctx, mismatches_df)
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
