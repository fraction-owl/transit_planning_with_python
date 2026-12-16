"""Roll school counts and total enrollment up to GTFS routes for modeling joins.

This is an intermediate ("prep") script in the same spirit as
``points_of_interest_coverage_gpd.py`` and the route-level output of
``gtfs_service_demographics_gpd.py``: it turns a point layer of schools into a
single, route-keyed feature table that the modeling pipeline
(``scripts/modeling/prep_features_public.py`` → ``monthly_ridership_model.py``) can join onto the
ridership anchor by ``route_id``.

It buffers each route's stops (a simple fixed-radius catchment is intentional
for now) and, for every route, counts the schools whose point falls inside the
catchment and sums their enrollment. The result is one row per route_id with
``schools_served`` and ``enrollment_served`` — the exact columns the orchestrator
registry already describes for ``school_coverage_by_route.csv``.

Inputs
------
- A GTFS feed folder or .zip containing routes.txt, trips.txt, stop_times.txt, stops.txt
  (and shapes.txt only when ``--shape-buffer`` is used).
- One or more school *point* layers carrying an enrollment column. These are the
  enrollment-joined points written by
  ``national_data_tools/schools_prep_join_gpd.py``
  (``va_md_dc_<type>_schools_enrollment.gpkg``); pass a single file or a folder
  to combine public + private + postsec into one rollup.

Outputs
-------
- ``school_coverage_by_route.csv`` — columns ``route_id``, ``route_short_name``
  (when available), ``schools_served``, ``enrollment_served`` (grand total), and
  the grade-band breakout ``enrollment_1_8_served``, ``enrollment_9_12_served``,
  ``enrollment_postsec_served``.

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass the matching CLI flags,
e.g. ``--gtfs-path``, ``--schools-path``, ``--output-dir``) and run from a shell
or a Jupyter notebook.

Assumptions
-----------
- The projected CRS uses meters or feet; the buffer distance is given in feet and
  converted to meters when the CRS is metric.
- Schools with no matched enrollment (NaN) still count toward ``schools_served``
  but contribute 0 to ``enrollment_served``.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import re
import sys
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, List, Mapping, Optional, Sequence

import geopandas as gpd
import pandas as pd
from pyproj import CRS
from pyproj.exceptions import CRSError
from shapely.geometry import LineString
from shapely.ops import unary_union

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Top-level directories
GTFS_PATH = Path(r"data/gtfs")  # GTFS feed folder or .zip
# A school file may also be a .zip holding the shapefile.
SCHOOLS_PATH = Path(r"data/schools")  # school point file, or a folder of them
OUTPUT_DIR = Path(r"output")  # where the rollup CSV is written

# When SCHOOLS_PATH is a folder, every file matching these glob patterns is loaded
# and combined (so public + private + postsec roll up together). The patterns are
# matched recursively. Ignored when SCHOOLS_PATH points straight at a file.
SCHOOLS_GLOBS: tuple[str, ...] = (
    "*schools_enrollment*.gpkg",
    "*schools_enrollment*.shp",
    "*schools_enrollment*.geojson",
)

# Column on the school layer holding total enrollment. This is the name
# schools_prep_join_gpd.py writes for every source (CCD / ELSI / IPEDS).
ENROLLMENT_COLUMN = "enroll_total"

# Enrollment is also broken into grade bands, summed from the per-source ``g_*``
# columns schools_prep_join_gpd.py emits, so the rollup ships separate
# grades-1-8, grades-9-12, and postsecondary totals alongside the grand total:
#   - ELSI (public/private): g_grades_1_8 -> 1-8, g_grades_9_12 -> 9-12
#   - CCD (public): g_grade_1..g_grade_8 -> 1-8, g_grade_9..g_grade_12 -> 9-12
#   - IPEDS (postsec, detected via g_undergrad/g_graduate): enroll_total -> postsec
# Pre-K / kindergarten / ungraded counts stay in the grand total but fall in no
# band. These canonical band names are intentionally not configurable.
ENROLL_TOTAL_COL = "enroll_total"
ENROLL_1_8_COL = "enroll_1_8"
ENROLL_9_12_COL = "enroll_9_12"
ENROLL_POSTSEC_COL = "enroll_postsec"

# Optional filter: only analyze these route_id values.
# Leave empty (`[]`) to process every route in routes.txt
ROUTE_FILTER: list[str] = []

# Analysis options
USE_SHAPE_BUFFER = False  # False → buffer stops (simple catchment); True → route geometry
BUFFER_DIST_FT = 1320.0  # ¼ mile in feet

# Output filename — matches the orchestrator registry's school_coverage_by_route.csv.
OUTPUT_CSV_NAME = "school_coverage_by_route.csv"

# Projected CRS used for buffering and the spatial join.
# EPSG:3857 (Web Mercator) works globally; its latitude-dependent scale
# distortion is corrected automatically when buffering (see
# _web_mercator_ground_scale). Swap for a local CRS (e.g. "EPSG:2248" for
# the DC area in feet) when higher spatial accuracy is needed.
PROJECTED_CRS = "EPSG:3857"

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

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


def _load_gtfs_tables(gtfs_dir: Path, *, need_shapes: bool) -> Mapping[str, pd.DataFrame]:
    """Load the GTFS text files needed to build route catchments.

    Args:
        gtfs_dir: GTFS feed folder, or a ``.zip`` of the feed.
        need_shapes: When True, shapes.txt is also required (shape-buffer mode).

    Returns:
        Mapping keyed by table name (without .txt) to DataFrame.

    Raises:
        FileNotFoundError: If a required file is missing.
    """
    names = ["routes", "trips", "stop_times", "stops"]
    if need_shapes:
        names.append("shapes")

    tables: dict[str, pd.DataFrame] = {}
    for name in names:
        with open_gtfs_file(gtfs_dir, f"{name}.txt") as handle:
            tables[name] = pd.read_csv(handle, dtype={"route_id": str})
        logging.debug("Loaded %s (%d rows)", name, len(tables[name]))
    return tables


def _prepare_route_buffers(
    tables: Mapping[str, pd.DataFrame],
    use_shape_buffer: bool,
    buffer_dist_ft: float,
    route_filter: list[str] | None = None,
    projected_crs: str = "EPSG:3857",
) -> gpd.GeoDataFrame:
    """Return a GeoDataFrame with one buffered catchment geometry per route_id.

    Depending on *use_shape_buffer*, the buffer is built around the union of
    (a) the route's shape(s) or (b) all of its stops. The buffer distance is
    given in feet and converted to meters when *projected_crs* is metric.

    Args:
        tables: GTFS tables from :func:`_load_gtfs_tables`.
        use_shape_buffer: Buffer route geometry when True, else buffer stops.
        buffer_dist_ft: Catchment radius in feet.
        route_filter: Optional list of route_id values to keep (empty = all).
        projected_crs: Projected CRS used for buffering.

    Raises:
        ValueError: If shape-buffer mode is requested but trips.txt lacks a
            ``shape_id`` column or shapes.txt is malformed.
    """
    # shape_id is optional in GTFS and only needed to buffer route geometry,
    # so stop-buffer mode must not require the column.
    trip_cols = ["route_id", "trip_id"]
    if use_shape_buffer:
        if "shape_id" not in tables["trips"].columns:
            raise ValueError("trips.txt missing shape_id column (required for shape-buffer mode)")
        trip_cols.append("shape_id")
    trips = tables["trips"][trip_cols].copy()
    trips["route_id"] = trips["route_id"].astype(str)

    # Stops GeoDataFrame (always built; the default catchment buffers stops).
    stops = tables["stops"][["stop_id", "stop_lat", "stop_lon"]].copy()
    stops = gpd.GeoDataFrame(
        stops,
        geometry=gpd.points_from_xy(stops.stop_lon, stops.stop_lat),
        crs="EPSG:4326",
    ).to_crs(projected_crs)

    shapes_gdf: gpd.GeoDataFrame | None = None
    route_shapes: pd.Series | None = None
    if use_shape_buffer:
        shapes_df = tables["shapes"]
        if {"shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"}.difference(
            shapes_df.columns
        ):
            raise ValueError("shapes.txt missing required columns")
        shapes_df = shapes_df.sort_values(["shape_id", "shape_pt_sequence"])
        lines = (
            shapes_df.groupby("shape_id")
            .apply(
                lambda grp: LineString(grp[["shape_pt_lon", "shape_pt_lat"]].to_numpy(dtype=float))
            )
            .to_frame(name="geometry")
        )
        shapes_gdf = gpd.GeoDataFrame(lines, geometry="geometry", crs="EPSG:4326").to_crs(
            projected_crs
        )
        route_shapes = (
            trips.drop_duplicates(subset=["route_id", "shape_id"])
            .groupby("route_id")["shape_id"]
            .apply(list)
        )

    # ¼ mile etc. is configured in feet; reproject-aware conversion to meters.
    buff_dist = buffer_dist_ft
    if _crs_is_metric(stops.crs):
        buff_dist = buffer_dist_ft * 0.3048
    buff_dist *= _web_mercator_ground_scale(stops.crs, tables["stops"]["stop_lat"])

    route_ids = route_shapes.index if route_shapes is not None else trips["route_id"].unique()

    buffers: List[dict[str, object]] = []
    for route_id in route_ids:
        route_id = str(route_id)
        if route_filter and route_id not in route_filter:
            continue

        if use_shape_buffer and shapes_gdf is not None and route_shapes is not None:
            shp_ids = [s for s in route_shapes.loc[route_id] if s in shapes_gdf.index]
            geoms = shapes_gdf.loc[shp_ids, "geometry"]
        else:
            trip_stops = (
                tables["stop_times"]
                .merge(trips[trips.route_id == route_id][["trip_id"]], on="trip_id", how="inner")[
                    "stop_id"
                ]
                .unique()
            )
            geoms = stops[stops.stop_id.isin(trip_stops)].geometry

        if geoms.empty:
            logging.warning("No geometry for route %s – skipped", route_id)
            continue

        buf = unary_union(list(geoms)).buffer(buff_dist)
        buffers.append({"route_id": route_id, "geometry": buf})

    return gpd.GeoDataFrame(buffers, geometry="geometry", crs=projected_crs)


def _crs_is_metric(crs: CRS | None) -> bool:
    """Return True when *crs* measures distance in meters (best-effort)."""
    if crs is None:
        return True  # default GTFS reprojection target (3857) is metric
    try:
        unit = crs.axis_info[0].unit_name.lower()
    except (AttributeError, IndexError):
        return True  # default GTFS reprojection target (3857) is metric
    return "metre" in unit or "meter" in unit


def _web_mercator_ground_scale(crs: object, latitudes: pd.Series) -> float:
    """Return the Web Mercator map-per-ground distance factor, or 1.0 elsewhere.

    Web Mercator (EPSG:3857) inflates distances by roughly ``1/cos(latitude)``:
    at 39°N a true quarter mile spans ~1.29x as many map "meters", so a buffer
    drawn in raw map units under-covers the ground by the same factor. Buffer
    distances are multiplied by this factor so they span a true ground distance
    at the analysis area's mean latitude. Any other CRS returns 1.0 (projected
    local CRSs are treated as true-scale).

    Args:
        crs: The projected CRS in use (anything pyproj can parse).
        latitudes: WGS 84 latitudes of the analysis features; their mean sets
            the correction.

    Returns:
        The multiplier to apply to a ground distance before buffering.
    """
    try:
        epsg = CRS.from_user_input(crs).to_epsg()
    except CRSError:
        return 1.0
    if epsg != 3857:
        return 1.0
    lat = pd.to_numeric(latitudes, errors="coerce").dropna()
    if lat.empty:
        return 1.0
    mean_lat = float(lat.mean())
    if not -89.0 < mean_lat < 89.0:
        return 1.0
    scale = 1.0 / math.cos(math.radians(mean_lat))
    logging.info(
        "Web Mercator inflates distances by %.4f at latitude %.3f; scaling the "
        "buffer to preserve ground distance.",
        scale,
        mean_lat,
    )
    return scale


def _band_of_grade_column(column: str) -> str | None:
    """Map a ``schools_prep_join_gpd.py`` grade column to a band, or None.

    Handles both the ELSI banded form (``g_grades_1_8`` / ``g_grades_9_12``) and
    the CCD per-grade form (``g_grade_1`` … ``g_grade_12``). Pre-K, kindergarten,
    and ungraded columns return None (they belong to no requested band).

    Returns:
        ``"1_8"``, ``"9_12"``, or ``None``.
    """
    name = column.lower()
    if "grades_1_8" in name:
        return "1_8"
    if "grades_9_12" in name:
        return "9_12"
    match = re.fullmatch(r"g_grade_(\d+)", name)
    if match:
        grade = int(match.group(1))
        if 1 <= grade <= 8:
            return "1_8"
        if 9 <= grade <= 12:
            return "9_12"
    return None


def _normalize_enrollment(gdf: gpd.GeoDataFrame, enrollment_column: str) -> gpd.GeoDataFrame:
    """Add the four canonical enrollment columns to one school layer.

    Computes ``enroll_total`` plus the grade-band breakout (``enroll_1_8``,
    ``enroll_9_12``, ``enroll_postsec``) from whatever ``g_*`` columns the layer
    carries. Postsecondary layers are detected by their ``g_undergrad`` /
    ``g_graduate`` columns and routed wholesale into ``enroll_postsec``; every
    other layer is treated as K-12 and binned by grade. NaN counts contribute 0.

    Args:
        gdf: One school layer as read from disk.
        enrollment_column: Column holding total enrollment on this layer.

    Returns:
        The layer with the four canonical numeric columns added.
    """
    out = gdf.copy()
    if enrollment_column in out.columns:
        total = pd.to_numeric(out[enrollment_column], errors="coerce")
    else:
        total = pd.Series(0.0, index=out.index)

    cols_lower = {c.lower() for c in out.columns}
    is_postsec = "g_undergrad" in cols_lower or "g_graduate" in cols_lower

    band_1_8 = pd.Series(0.0, index=out.index)
    band_9_12 = pd.Series(0.0, index=out.index)
    band_postsec = pd.Series(0.0, index=out.index)

    if is_postsec:
        band_postsec = total.fillna(0.0)
    else:
        for col in out.columns:
            band = _band_of_grade_column(str(col))
            if band is None:
                continue
            values = pd.to_numeric(out[col], errors="coerce").fillna(0.0)
            if band == "1_8":
                band_1_8 = band_1_8 + values
            else:
                band_9_12 = band_9_12 + values

    out[ENROLL_TOTAL_COL] = total
    out[ENROLL_1_8_COL] = band_1_8
    out[ENROLL_9_12_COL] = band_9_12
    out[ENROLL_POSTSEC_COL] = band_postsec
    return out


# Canonical enrollment columns carried through the join, in output order.
_BAND_COLUMNS: tuple[str, ...] = (
    ENROLL_TOTAL_COL,
    ENROLL_1_8_COL,
    ENROLL_9_12_COL,
    ENROLL_POSTSEC_COL,
)

# Maps each canonical enrollment column to its route-level output column name.
_OUTPUT_ENROLLMENT_COLUMNS: dict[str, str] = {
    ENROLL_TOTAL_COL: "enrollment_served",
    ENROLL_1_8_COL: "enrollment_1_8_served",
    ENROLL_9_12_COL: "enrollment_9_12_served",
    ENROLL_POSTSEC_COL: "enrollment_postsec_served",
}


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


def load_schools_layer(
    schools_path: Path,
    schools_globs: Sequence[str] = SCHOOLS_GLOBS,
    enrollment_column: str = ENROLLMENT_COLUMN,
    projected_crs: str = "EPSG:3857",
) -> gpd.GeoDataFrame:
    """Load school point layer(s), normalize enrollment, combine, and reproject.

    Accepts either a single vector file or a folder. For a folder, every file
    matching *schools_globs* (recursively) is read and concatenated, so the
    public / private / postsec outputs of ``schools_prep_join_gpd.py`` roll up
    together. Each layer is normalized to the four canonical enrollment columns
    (total + grades-1-8 / grades-9-12 / postsecondary bands) so layers with
    different source schemas stack cleanly.

    Args:
        schools_path: A school vector file, or a folder containing such files.
        schools_globs: Glob patterns used when *schools_path* is a folder.
        enrollment_column: Column holding total enrollment on each layer.
        projected_crs: CRS to reproject the combined layer into.

    Returns:
        Point GeoDataFrame in *projected_crs* with the four canonical enrollment
        columns.

    Raises:
        FileNotFoundError: If no school layer is found.
    """
    if schools_path.is_dir():
        paths = sorted({p for pattern in schools_globs for p in schools_path.rglob(pattern)})
        if not paths:
            raise FileNotFoundError(
                f"No school layers matching {list(schools_globs)} under {schools_path}"
            )
    elif schools_path.exists():
        paths = [schools_path]
    else:
        raise FileNotFoundError(schools_path)

    frames: list[gpd.GeoDataFrame] = []
    for path in paths:
        gdf = (
            load_shapefile(str(path)) if str(path).lower().endswith(".zip") else gpd.read_file(path)
        )
        if enrollment_column not in gdf.columns:
            logging.warning(
                "Enrollment column %r missing in %s; counts only.",
                enrollment_column,
                path.name,
            )
        gdf = _normalize_enrollment(gdf, enrollment_column)
        if gdf.crs is None:
            gdf = gdf.set_crs(epsg=4326)
        frames.append(gdf[[*_BAND_COLUMNS, "geometry"]].to_crs(projected_crs))
        logging.info("Loaded %d schools from %s", len(gdf), path.name)

    combined = gpd.GeoDataFrame(
        pd.concat(frames, ignore_index=True), geometry="geometry", crs=projected_crs
    )
    logging.info("Combined %d school points from %d layer(s)", len(combined), len(paths))
    return combined


def summarize_schools_by_route(
    route_buffers: gpd.GeoDataFrame,
    schools_gdf: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """Count schools and sum enrollment (overall + by band) per route catchment.

    Args:
        route_buffers: One buffered catchment per route_id (from
            :func:`_prepare_route_buffers`).
        schools_gdf: School points carrying the canonical enrollment columns
            (from :func:`load_schools_layer`), in the same CRS as *route_buffers*.

    Returns:
        DataFrame with one row per route_id and columns ``schools_served``,
        ``enrollment_served``, ``enrollment_1_8_served``,
        ``enrollment_9_12_served``, and ``enrollment_postsec_served``. Routes
        with no schools nearby report zeros.
    """
    routes = route_buffers[["route_id"]].drop_duplicates().reset_index(drop=True)
    count_cols = list(_OUTPUT_ENROLLMENT_COLUMNS.values())

    if not schools_gdf.empty:
        joined = gpd.sjoin(
            schools_gdf,
            route_buffers[["route_id", "geometry"]],
            predicate="intersects",
            how="inner",
        )
        agg = {"schools_served": (ENROLL_TOTAL_COL, "size")}
        agg.update(
            {out_col: (band_col, "sum") for band_col, out_col in _OUTPUT_ENROLLMENT_COLUMNS.items()}
        )
        grouped = joined.groupby("route_id").agg(**agg)
        summary = routes.merge(grouped, on="route_id", how="left")
    else:
        summary = routes.assign(schools_served=0, **{c: 0.0 for c in count_cols})

    summary["schools_served"] = summary["schools_served"].fillna(0).astype(int)
    for out_col in count_cols:
        summary[out_col] = summary[out_col].fillna(0).round(0).astype(int)
    return summary


def _attach_route_short_name(summary: pd.DataFrame, routes_df: pd.DataFrame) -> pd.DataFrame:
    """Add a readable ``route_short_name`` column when routes.txt carries one."""
    if "route_short_name" not in routes_df.columns:
        return summary
    lookup = routes_df.assign(route_id=routes_df["route_id"].astype(str))[
        ["route_id", "route_short_name"]
    ].drop_duplicates(subset="route_id")
    merged = summary.merge(lookup, on="route_id", how="left")
    cols = [
        "route_id",
        "route_short_name",
        "schools_served",
        *_OUTPUT_ENROLLMENT_COLUMNS.values(),
    ]
    return merged[cols]


# =============================================================================
# MAIN
# =============================================================================


def run(
    gtfs_dir: str | Path | None = None,
    schools_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    use_shape_buffer: bool | None = None,
    buffer_dist_ft: float | None = None,
    route_filter: Sequence[str] | None = None,
    projected_crs: str | None = None,
    enrollment_column: str | None = None,
    output_csv_name: str | None = None,
) -> pd.DataFrame:
    """Build the route-level school coverage rollup and write it to CSV.

    Unset args fall back to the CONFIGURATION block, so ``m.GTFS_PATH = ...;
    m.run()`` works after a plain import.

    Returns:
        The summary DataFrame that was written to disk.
    """
    gtfs_dir = Path(GTFS_PATH if gtfs_dir is None else gtfs_dir)
    schools_path = Path(SCHOOLS_PATH if schools_path is None else schools_path)
    output_dir = Path(OUTPUT_DIR if output_dir is None else output_dir)
    use_shape_buffer = USE_SHAPE_BUFFER if use_shape_buffer is None else use_shape_buffer
    buffer_dist_ft = BUFFER_DIST_FT if buffer_dist_ft is None else buffer_dist_ft
    route_filter = list(ROUTE_FILTER if route_filter is None else route_filter)
    projected_crs = PROJECTED_CRS if projected_crs is None else projected_crs
    enrollment_column = ENROLLMENT_COLUMN if enrollment_column is None else enrollment_column
    output_csv_name = OUTPUT_CSV_NAME if output_csv_name is None else output_csv_name

    output_dir.mkdir(parents=True, exist_ok=True)

    logging.info("Loading GTFS from %s", gtfs_dir)
    tables = _load_gtfs_tables(gtfs_dir, need_shapes=use_shape_buffer)

    logging.info("Building route catchments (use_shape_buffer=%s)", use_shape_buffer)
    route_buffers = _prepare_route_buffers(
        tables,
        use_shape_buffer,
        buffer_dist_ft,
        route_filter=route_filter,
        projected_crs=projected_crs,
    )
    if route_buffers.empty:
        logging.error("No route catchments produced – nothing to do")
        return pd.DataFrame(columns=["route_id", "schools_served", "enrollment_served"])

    logging.info("Loading school points from %s", schools_path)
    schools_gdf = load_schools_layer(
        schools_path,
        enrollment_column=enrollment_column,
        projected_crs=projected_crs,
    )

    logging.info("Rolling schools up to %d routes", len(route_buffers))
    summary = summarize_schools_by_route(route_buffers, schools_gdf)
    summary = _attach_route_short_name(summary, tables["routes"])

    out_path = output_dir / output_csv_name
    summary.to_csv(out_path, index=False)
    logging.info(
        "Wrote %s (%d routes, %d schools, %d total enrollment served)",
        out_path,
        len(summary),
        int(summary["schools_served"].sum()),
        int(summary["enrollment_served"].sum()),
    )
    logging.info("Script completed successfully.")
    return summary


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


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments, defaulting to the CONFIGURATION block."""
    parser = argparse.ArgumentParser(
        description=(
            "Roll school counts and total enrollment up to GTFS routes. Defaults "
            "come from the CONFIGURATION block at the top of this file."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--gtfs-path",
        "--gtfs-dir",  # earlier name, still accepted
        dest="gtfs_path",
        type=Path,
        default=GTFS_PATH,
        help="GTFS feed folder or .zip.",
    )
    parser.add_argument(
        "--schools-path",
        type=Path,
        default=SCHOOLS_PATH,
        help="School point file, or a folder of *schools_enrollment* layers to combine.",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=OUTPUT_DIR, help="Where the rollup CSV is written."
    )
    parser.add_argument(
        "--buffer-ft", type=float, default=BUFFER_DIST_FT, help="Catchment radius in feet."
    )
    parser.add_argument(
        "--shape-buffer",
        dest="use_shape_buffer",
        action="store_true",
        default=USE_SHAPE_BUFFER,
        help="Buffer route geometry instead of stops (requires shapes.txt).",
    )
    parser.add_argument(
        "--routes",
        nargs="*",
        default=ROUTE_FILTER,
        metavar="ROUTE_ID",
        help="Only analyze these route_id values (empty = all).",
    )
    parser.add_argument(
        "--enrollment-column",
        default=ENROLLMENT_COLUMN,
        help="Column on the school layer holding total enrollment.",
    )
    parser.add_argument(
        "--projected-crs", default=PROJECTED_CRS, help="Projected CRS for buffering/joins."
    )
    parser.add_argument(
        "--output-name", default=OUTPUT_CSV_NAME, help="Name of the output CSV file."
    )
    parser.add_argument(
        "--log-level",
        default=logging.getLevelName(LOG_LEVEL),
        help="DEBUG / INFO / WARNING / ERROR.",
    )
    return parser.parse_args(notebook_safe_argv(argv))


# Literal placeholder input paths shipped in the CONFIGURATION block, frozen
# here (do not edit) so main() can tell an unedited config from a real one. An
# input equal to its placeholder in BOTH the CONFIG constant and the CLI arg
# was customized nowhere. Comparing args against the live CONFIG constants
# instead would always match whenever a flag is omitted (argparse defaults to
# those constants), wrongly blocking the edit-CONFIG-then-run workflow.
_PLACEHOLDER_GTFS_PATH = Path(r"data/gtfs")
_PLACEHOLDER_SCHOOLS_PATH = Path(r"data/schools")


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point. Defaults fall back to the CONFIGURATION block.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), LOG_LEVEL),
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    unset = [
        (name, flag)
        for name, flag, arg_value, config_value, placeholder in (
            ("GTFS_PATH", "--gtfs-path", args.gtfs_path, GTFS_PATH, _PLACEHOLDER_GTFS_PATH),
            (
                "SCHOOLS_PATH",
                "--schools-path",
                args.schools_path,
                SCHOOLS_PATH,
                _PLACEHOLDER_SCHOOLS_PATH,
            ),
        )
        if Path(arg_value) == placeholder and Path(config_value) == placeholder
    ]
    if unset:
        logging.warning(
            "%s still point(s) at the placeholder path(s) from the CONFIGURATION "
            "block. Update the CONFIGURATION section or pass %s before running.",
            " and ".join(name for name, _ in unset),
            " / ".join(flag for _, flag in unset),
        )
        return 2
    run(
        gtfs_dir=args.gtfs_path,
        schools_path=args.schools_path,
        output_dir=args.output_dir,
        use_shape_buffer=args.use_shape_buffer,
        buffer_dist_ft=args.buffer_ft,
        route_filter=args.routes,
        projected_crs=args.projected_crs,
        enrollment_column=args.enrollment_column,
        output_csv_name=args.output_name,
    )
    return 0


if __name__ == "__main__":
    # Strict parsing; in a notebook, notebook_safe_argv() keeps the kernel's
    # injected argv away from argparse so the CONFIG block stays in charge.
    raise SystemExit(main())
