"""Analyze transit service coverage of strategic sites using GTFS and GIS data.

This script evaluates how well individual transit routes serve strategically important
locations—such as public housing developments, high schools, hospitals, parks, metro/rail
stations, and other community facilities—based on spatial proximity.

Intended Use
------------
This tool is designed to support transit planning by quantifying access to key destinations.
Results can inform decisions about route coverage, service prioritization, and equity evaluation.

Outputs
-------
- ``<route_id>_feature_summary.csv`` — one CSV per route counting the features of each
  layer that fall inside the route's buffer, with the matched feature names.
- ``all_routes_feature_summary.csv`` — combined matrix of feature counts per layer for
  every analyzed route.
- ``<route_id>_buffer_plot.png`` — optional per-route map of the buffer and features
  (only when ``MAKE_PLOTS`` is True or ``--plots`` is passed).

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass the matching CLI flags,
e.g. ``--gtfs-path``, ``--shp-input-dir``, ``--output-dir``) and run from a shell
or a Jupyter notebook.

Assumptions
-----------
- GTFS and GIS layers are projected in a CRS using feet or meters.
- Buffer distance is assumed to be in feet (auto-converted to meters if needed).
- Each shapefile includes a column with a readable feature name (e.g., school name).
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Hashable, Iterable, List, Mapping, Optional, Sequence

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

# Top‑level directories
GTFS_PATH = Path(r"data/gtfs")  # GTFS feed folder or .zip
SHP_INPUT_DIR = Path(r"data/shapefiles")  # folder with .shp layers to test
OUTPUT_DIR = Path(r"output")  # where CSVs and PNGs are written

# List of `(filename, id_column)` describing each layer to test. Filenames are
# matched (case-insensitively) anywhere under SHP_INPUT_DIR, as a loose ``.shp``
# on disk OR as a ``.shp`` packaged inside a ``.zip`` (see ``_load_layers``).
# These defaults line up with the mock layers emitted by
# ``dev_tools/generate_mock_points_of_interest.py``: id columns reuse the source
# data's own field names where one exists (DESCRIPTIO / SCHOOL_NAM / NAME) and
# fall back to NAME for layers without an established schema.
# Private_Shuttle_Stops.shp can be produced from an agency's shuttle-operator
# registry CSV by ``private_shuttle_coverage_by_route_gpd.py`` (same folder),
# which emits a matching Private_Shuttle_Stops.zip — drop it anywhere under
# SHP_INPUT_DIR and this script picks it up.
LAYER_SPECS: list[tuple[str, str]] = [
    ("Hospitals.shp", "DESCRIPTIO"),
    ("Urgent_Care_Facilities.shp", "DESCRIPTIO"),
    ("School_Facilities.shp", "SCHOOL_NAM"),
    ("Colleges_and_Universities.shp", "NAME"),
    ("Libraries.shp", "DESCRIPTIO"),
    ("Metrorail_Stations.shp", "NAME"),
    ("Commuter_Rail_Stations.shp", "NAME"),
    ("Park_and_Rides.shp", "NAME"),
    ("Bus_Stations.shp", "NAME"),
    ("Private_Shuttle_Stops.shp", "NAME"),
]

# Optional filter: only analyze these route_id values.
# Leave empty (`[]`) to process every route in routes.txt
ROUTE_FILTER: list[str] = []

# Analysis options
# Stop buffers (False) are the default: they measure access at actual boarding
# points and are both faster and more accurate than full-shape buffers for
# express/limited routes, which otherwise claim a corridor along miles with no
# stops. Set True (or pass --buffer-shape) to buffer the whole route shape.
USE_SHAPE_BUFFER = False
BUFFER_DIST_FT = 1320.0  # ¼ mile in feet
# Simplify each route's geometry (Douglas-Peucker, in PROJECTED_CRS units:
# meters for the default EPSG:3857, feet for a feet CRS) before buffering.
# Buffering full-resolution shapes (GTFS shapes can carry thousands of
# vertices per route) is the slowest step here; a tolerance this small is
# negligible against a 402 m (1/4 mile) buffer but cuts buffer time many-fold.
# Set to 0.0 to disable simplification.
SIMPLIFY_TOLERANCE_M = 10.0
# Per-route map PNGs are OFF by default: rendering one matplotlib figure per
# route is slow and stalls headless/orchestrator runs (the script appeared to
# "get stuck"). Flip MAKE_PLOTS to True (or pass --plots) for the maps; the CSV
# summaries are always written either way.
MAKE_PLOTS = False  # True -> also write a per-route buffer PNG
PLOT_FIG_DPI = 250  # resolution for PNG exports (only used when MAKE_PLOTS)

# Projected CRS used for buffering and spatial joins.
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
    """Load GTFS text files into pandas DataFrames.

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

    # Read ids as text: inferred dtypes turn "01" into 1, and can type the same
    # id column as int in one file but str in another (one alphanumeric
    # stop_id is enough), so joins and ROUTE_FILTER silently match nothing.
    id_dtypes: dict[Hashable, str] = {
        col: "str"
        for col in ("route_id", "trip_id", "stop_id", "shape_id", "service_id", "parent_station")
    }

    tables = {}
    for fn in names:
        with open_gtfs_file(gtfs_dir, f"{fn}.txt") as handle:
            tables[fn] = pd.read_csv(handle, dtype=id_dtypes)
        logging.debug("Loaded %s (%d rows)", fn, len(tables[fn]))
    return tables


def _build_shape_geoms(shapes_df: pd.DataFrame, projected_crs: str) -> gpd.GeoDataFrame:
    """Build one projected LineString per shape_id, indexed by shape_id.

    Shapes with fewer than 2 points cannot form a line and are skipped with a
    warning rather than aborting the run. This per-shape, Python-level build over
    every row of shapes.txt is the slowest preparation step on a large feed, so
    it logs the row/shape counts before and the geometry count after.
    """
    logging.info(
        "Building shape geometries from %d shape point(s) across %d shape_id(s)...",
        len(shapes_df),
        shapes_df["shape_id"].nunique(),
    )
    shapes_df = shapes_df.sort_values(["shape_id", "shape_pt_sequence"])

    geom_by_shape: dict[object, LineString] = {}
    skipped_degenerate = 0
    for shape_id, grp in shapes_df.groupby("shape_id", sort=False):
        coords = grp[["shape_pt_lon", "shape_pt_lat"]].to_numpy(dtype=float)
        if len(coords) < 2:
            skipped_degenerate += 1
            continue
        geom_by_shape[shape_id] = LineString(coords)

    if skipped_degenerate:
        logging.warning(
            "Skipped %d shape_id(s) with fewer than 2 points (cannot form a line).",
            skipped_degenerate,
        )

    shapes_gdf = gpd.GeoDataFrame(
        {"geometry": list(geom_by_shape.values())},
        index=pd.Index(list(geom_by_shape.keys()), name="shape_id"),
        geometry="geometry",
        crs="EPSG:4326",
    )
    logging.info("Built %d shape geometries; reprojecting to %s...", len(shapes_gdf), projected_crs)
    return shapes_gdf.to_crs(projected_crs)


def _build_stop_geoms(stops_df: pd.DataFrame, projected_crs: str) -> gpd.GeoDataFrame:
    """Build one projected Point per stop_id, indexed by stop_id."""
    stops = stops_df[["stop_id", "stop_lat", "stop_lon"]]
    stops_gdf = gpd.GeoDataFrame(
        geometry=gpd.points_from_xy(stops["stop_lon"], stops["stop_lat"]),
        index=pd.Index(stops["stop_id"].to_numpy(), name="stop_id"),
        crs="EPSG:4326",
    ).to_crs(projected_crs)
    logging.info("Built %d stop geometries in %s.", len(stops_gdf), projected_crs)
    return stops_gdf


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


def _prepare_route_buffers(
    tables: Mapping[str, pd.DataFrame],
    use_shape_buffer: bool,
    buffer_dist_ft: float,
    route_filter: list[str] | None = None,
    projected_crs: str = "EPSG:3857",
    simplify_tolerance_m: float = SIMPLIFY_TOLERANCE_M,
) -> gpd.GeoDataFrame:
    """Return a GeoDataFrame with one buffered geometry per route_id.

    Depending on *use_shape_buffer*, the buffer is built around the union of
    (a) the route's shape(s) or (b) all its stops.

    The returned GDF is in *projected_crs*. If that CRS uses meters, the
    function converts *buffer_dist_ft* accordingly; a feet CRS uses it as-is.

    Args:
        tables: GTFS tables keyed by name (needs ``shapes``, ``trips``,
            ``stops``, and ``stop_times`` for stop-buffer mode).
        use_shape_buffer: Buffer the route's shape geometry when True, else the
            union of its stops.
        buffer_dist_ft: Buffer distance in feet (converted to meters when
            *projected_crs* is metric).
        route_filter: Only build buffers for these route_ids; empty/None means all.
        projected_crs: CRS used for buffering and the returned geometries.
        simplify_tolerance_m: Douglas-Peucker tolerance (in the projected CRS's
            units, meters for the default EPSG:3857) applied to each route's
            geometry before buffering. Buffering full-resolution shapes is the
            slowest step; simplifying first cuts that cost many-fold with no
            meaningful effect on a ¼-mile buffer. Pass 0.0 to disable.

    Raises:
        ValueError: If shape-buffer mode is requested but trips.txt lacks a
            ``shape_id`` column or shapes.txt is missing one of its required
            columns.
    """
    # The buffer is drawn in projected_crs units: meters, or feet for a
    # state-plane feet CRS such as EPSG:2248.
    metric = _crs_is_metric(CRS.from_user_input(projected_crs))
    buff_dist = buffer_dist_ft * 0.3048 if metric else buffer_dist_ft
    buff_dist *= _web_mercator_ground_scale(projected_crs, tables["stops"]["stop_lat"])
    unit = "m" if metric else "ft"

    # Resolve, once, the source geometries each route's buffer is built from and
    # a route_id -> [geometry ids] map; the loop is then pure lookups. Stop mode
    # in particular joins stop_times to trips a single time instead of
    # re-scanning the (often huge) stop_times table once per route. shape_id is
    # optional in GTFS and only needed to buffer route geometry, so stop-buffer
    # mode must not require the column (nor shapes.txt).
    if use_shape_buffer:
        shapes_df = tables["shapes"]
        if {"shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"}.difference(
            shapes_df.columns
        ):
            raise ValueError("shapes.txt missing required columns")
        if "shape_id" not in tables["trips"].columns:
            raise ValueError("trips.txt missing shape_id column (required for shape-buffer mode)")
        trips = tables["trips"][["route_id", "trip_id", "shape_id"]]
        source_gdf = _build_shape_geoms(shapes_df, projected_crs)
        route_to_ids = (
            trips.drop_duplicates(subset=["route_id", "shape_id"])
            .groupby("route_id")["shape_id"]
            .apply(list)
        )
    else:
        trips = tables["trips"][["route_id", "trip_id"]]
        source_gdf = _build_stop_geoms(tables["stops"], projected_crs)
        route_to_ids = (
            tables["stop_times"][["trip_id", "stop_id"]]
            .merge(trips[["trip_id", "route_id"]], on="trip_id", how="inner")
            .drop_duplicates(subset=["route_id", "stop_id"])
            .groupby("route_id")["stop_id"]
            .apply(list)
        )

    wanted = {str(rid).strip() for rid in route_filter or ()}
    selected_routes = [rid for rid in route_to_ids.index if not wanted or str(rid) in wanted]
    unmatched = sorted(wanted - {str(rid) for rid in route_to_ids.index})
    if unmatched:
        logging.warning(
            "ROUTE_FILTER route_id(s) not used by any trip in the feed: %s", ", ".join(unmatched)
        )
    logging.info(
        "Buffering %d route(s) (buffer=%.1f ft -> %.1f %s, simplify=%.1f %s, mode=%s)...",
        len(selected_routes),
        buffer_dist_ft,
        buff_dist,
        unit,
        simplify_tolerance_m,
        unit,
        "shape" if use_shape_buffer else "stops",
    )
    log_every = max(1, len(selected_routes) // 20)  # ~20 progress lines

    buffers: List[dict[str, object]] = []
    for processed, route_id in enumerate(selected_routes, start=1):
        # Keep only ids that actually produced a geometry: a route can reference
        # a shape absent from shapes.txt (or skipped as degenerate) or a stop
        # absent from stops.txt.
        present = source_gdf.index.intersection(route_to_ids.loc[route_id])
        geoms = source_gdf.loc[present, "geometry"]

        if geoms.empty:
            logging.warning("No geometry for route %s - skipped", route_id)
            continue

        geom = unary_union(list(geoms))
        # Thin the vertex count before buffering: full-resolution shapes make
        # buffer() the dominant cost (a no-op for stop points). The tolerance is
        # tiny next to the buffer.
        if simplify_tolerance_m > 0:
            geom = geom.simplify(simplify_tolerance_m)
        buf = geom.buffer(buff_dist)
        buffers.append({"route_id": route_id, "geometry": buf})

        if processed % log_every == 0 or processed == len(selected_routes):
            logging.info("  buffered %d/%d route(s)", processed, len(selected_routes))

    # Name the columns so an empty result (no route matched) still builds.
    buffer_gdf = gpd.GeoDataFrame(
        buffers, columns=["route_id", "geometry"], geometry="geometry", crs=projected_crs
    )
    logging.info("Built %d route buffer(s).", len(buffer_gdf))
    return buffer_gdf


def _find_layer_sources(filename: str, shp_dir: Path) -> list[str]:
    """Return geopandas-readable paths for *filename* found under *shp_dir*.

    The search is recursive and case-insensitive, and it covers a layer shipped
    either as a loose ``.shp`` on disk or as a ``.shp`` packaged inside a ``.zip``
    archive (the form ``generate_mock_points_of_interest.py`` and most government
    open-data portals deliver). Zip members are returned as geopandas
    ``zip://archive.zip!member`` URIs, which the GeoPandas reader opens directly
    via GDAL's virtual filesystem.

    Args:
        filename: The target shapefile name, e.g. ``"Libraries.shp"``.
        shp_dir: Root directory to search.

    Returns:
        A sorted list of geopandas-readable path strings. Loose filesystem paths
        sort ahead of ``zip://`` URIs, so an already-extracted shapefile is
        preferred over a zipped copy when both are present.
    """
    sources: list[str] = []

    # Loose shapefiles on disk.
    for shp_path in shp_dir.rglob("*.shp"):
        if shp_path.name.lower() == filename.lower():
            sources.append(str(shp_path))

    # Shapefiles packaged inside zip archives.
    for zip_path in shp_dir.rglob("*.zip"):
        try:
            with zipfile.ZipFile(zip_path) as zf:
                members = zf.namelist()
        except (OSError, zipfile.BadZipFile):  # pragma: no cover
            logging.warning("Could not open zip archive %s", zip_path)
            continue
        for member in members:
            if member.lower().endswith(".shp") and Path(member).name.lower() == filename.lower():
                sources.append(f"zip://{zip_path}!{member}")

    return sorted(sources)


def _load_layers(
    layer_specs: Iterable[tuple[str, str]],
    shp_dir: Path,
    projected_crs: str = "EPSG:3857",
) -> dict[str, gpd.GeoDataFrame]:
    """Recursively load each designated shapefile (case‑insensitive search).

    The search walks *all* subfolders under *shp_dir* and matches each layer as a
    loose ``.shp`` on disk or as a ``.shp`` inside a ``.zip`` archive (see
    ``_find_layer_sources``). If multiple copies of the same filename are
    discovered, the first in lexicographic order is used and a warning is logged.

    Args:
        layer_specs: Tuples of (filename, id_column).
        shp_dir: Root directory to search.
        projected_crs: CRS string used to reproject each loaded layer.

    Returns:
        Mapping of the *original* filename to its loaded GeoDataFrame.
    """
    layers: dict[str, gpd.GeoDataFrame] = {}

    for filename, id_col in layer_specs:
        sources = _find_layer_sources(filename, shp_dir)

        if not sources:
            logging.warning("Layer %s NOT FOUND anywhere under %s", filename, shp_dir)
            continue
        if len(sources) > 1:
            logging.warning("Multiple copies of %s found; using %s", filename, sources[0])

        source = sources[0]

        try:
            gdf = gpd.read_file(source)
        except Exception as exc:  # pragma: no cover
            logging.warning("Failed to read %s – %s", source, exc)
            continue

        if id_col not in gdf.columns:
            # List the layer's actual attribute columns so the configured
            # id_col can be corrected without opening the shapefile by hand.
            available = [c for c in gdf.columns if c != "geometry"]
            logging.warning(
                "Column '%s' missing in %s – skipped. Available columns: %s",
                id_col,
                source,
                available,
            )
            continue

        layers[filename] = gdf[[id_col, "geometry"]].to_crs(projected_crs)
        logging.info("Loaded %s (%d features)", source, len(gdf))

    return layers


def _count_features(
    route_buffers: gpd.GeoDataFrame,
    layers: Mapping[str, gpd.GeoDataFrame],
    layer_specs: Iterable[tuple[str, str]],
    output_dir: Path,
    plot_fig_dpi: int = 250,
    make_plots: bool = False,
) -> pd.DataFrame:
    """For each route, count intersecting features and write a per-route CSV.

    A per-route map PNG is written too, but only when *make_plots* is True. The
    plot is opt-in because rendering one figure per route is slow enough to
    stall headless/orchestrator runs; the CSV summaries are always written.

    Returns:
        A summary DataFrame indexed by route_id with feature counts.
    """
    # Import pyplot lazily with a non-interactive backend so a headless run that
    # only wants the CSVs never touches a GUI backend (a common hang source).
    plt = None
    if make_plots:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

    summary_records: list[dict[str, object]] = []

    for _, route_row in route_buffers.iterrows():
        route_id = route_row.route_id
        buf_geom = route_row.geometry

        per_route_counts: dict[str, object] = {"route_id": route_id}
        feature_name_lists: dict[str, List[str]] = {}

        for filename, id_col in layer_specs:
            if filename not in layers:
                continue
            layer_gdf = layers[filename]
            hits = layer_gdf[layer_gdf.intersects(buf_geom)]
            per_route_counts[filename] = len(hits)
            feature_name_lists[filename] = hits[id_col].astype(str).tolist()

        # Save per‑route CSV
        csv_rows = [
            {
                "layer": fname,
                "count": per_route_counts.get(fname, 0),
                "names": ", ".join(feature_name_lists.get(fname, [])),
            }
            for fname, _ in layer_specs
            if fname in layers
        ]
        pd.DataFrame(csv_rows).to_csv(output_dir / f"{route_id}_feature_summary.csv", index=False)

        # Plot quick map (opt-in; see make_plots above).
        if make_plots and plt is not None:
            fig, ax = plt.subplots(figsize=(6, 6), dpi=plot_fig_dpi)
            gpd.GeoSeries([buf_geom]).plot(ax=ax, facecolor="none", edgecolor="black")
            for fname in feature_name_lists:
                layers[fname][layers[fname].intersects(buf_geom)].plot(
                    ax=ax, label=fname.split(".")[0]
                )
            ax.set_title(f"Route {route_id} buffer & intersecting features")
            ax.axis("off")
            ax.legend()
            fig_path = output_dir / f"{route_id}_buffer_plot.png"
            fig.savefig(fig_path, bbox_inches="tight")
            plt.close(fig)

        summary_records.append(per_route_counts)
        logging.info("Processed route %s - CSV written%s", route_id, " & PNG" if make_plots else "")

    summary_df = pd.DataFrame(summary_records).set_index("route_id").fillna(0).astype(int)
    return summary_df


# =============================================================================
# MAIN
# =============================================================================


def run(
    gtfs_dir: str | Path | None = None,
    shp_input_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    use_shape_buffer: bool | None = None,
    buffer_dist_ft: float | None = None,
    route_filter: Sequence[str] | None = None,
    projected_crs: str | None = None,
    plot_fig_dpi: int | None = None,
    make_plots: bool | None = None,
    simplify_tolerance_m: float | None = None,
) -> None:
    """Run the GTFS feature-coverage analysis."""
    gtfs_dir = Path(GTFS_PATH if gtfs_dir is None else gtfs_dir)
    shp_input_dir = Path(SHP_INPUT_DIR if shp_input_dir is None else shp_input_dir)
    output_dir = Path(OUTPUT_DIR if output_dir is None else output_dir)
    use_shape_buffer = USE_SHAPE_BUFFER if use_shape_buffer is None else use_shape_buffer
    buffer_dist_ft = BUFFER_DIST_FT if buffer_dist_ft is None else buffer_dist_ft
    route_filter = list(ROUTE_FILTER if route_filter is None else route_filter)
    projected_crs = PROJECTED_CRS if projected_crs is None else projected_crs
    plot_fig_dpi = PLOT_FIG_DPI if plot_fig_dpi is None else plot_fig_dpi
    make_plots = MAKE_PLOTS if make_plots is None else make_plots
    simplify_tolerance_m = (
        SIMPLIFY_TOLERANCE_M if simplify_tolerance_m is None else simplify_tolerance_m
    )

    output_dir.mkdir(parents=True, exist_ok=True)

    logging.info("Loading GTFS from %s", gtfs_dir)
    tables = _load_gtfs_tables(gtfs_dir, need_shapes=use_shape_buffer)

    logging.info("Building route buffers (use_shape_buffer=%s)", use_shape_buffer)
    route_buffers = _prepare_route_buffers(
        tables,
        use_shape_buffer,
        buffer_dist_ft,
        route_filter=route_filter,
        projected_crs=projected_crs,
        simplify_tolerance_m=simplify_tolerance_m,
    )

    if route_buffers.empty:
        logging.error("No buffers produced – nothing to do")
        return

    logging.info("Loading designated shapefiles")
    layers = _load_layers(LAYER_SPECS, shp_input_dir, projected_crs=projected_crs)

    if not layers:
        logging.error("No valid layers loaded – nothing to analyze")
        return

    logging.info("Counting features per route")
    summary_df = _count_features(
        route_buffers,
        layers,
        LAYER_SPECS,
        output_dir,
        plot_fig_dpi=plot_fig_dpi,
        make_plots=make_plots,
    )

    # Save summary CSV
    summary_path = output_dir / "all_routes_feature_summary.csv"
    summary_df.to_csv(summary_path)
    logging.info("Summary written to %s", summary_path)
    logging.info("Done.")
    logging.info("Script completed successfully.")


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
            "Analyze transit route coverage of strategic sites. Defaults come from "
            "the CONFIGURATION block at the top of this file; the LAYER_SPECS list "
            "stays in the config block."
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
        "--shp-input-dir",
        type=Path,
        default=SHP_INPUT_DIR,
        help="Folder with .shp layers to test.",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=OUTPUT_DIR, help="Where CSVs and PNGs are written."
    )
    parser.add_argument(
        "--buffer-ft", type=float, default=BUFFER_DIST_FT, help="Buffer distance in feet."
    )
    buffer_mode = parser.add_mutually_exclusive_group()
    buffer_mode.add_argument(
        "--buffer-stops",
        dest="use_shape_buffer",
        action="store_false",
        help="Buffer each route's stops (access at boarding points).",
    )
    buffer_mode.add_argument(
        "--buffer-shape",
        dest="use_shape_buffer",
        action="store_true",
        help="Buffer the route's full shape geometry (the service corridor).",
    )
    parser.set_defaults(use_shape_buffer=USE_SHAPE_BUFFER)
    parser.add_argument(
        "--routes",
        nargs="*",
        default=ROUTE_FILTER,
        metavar="ROUTE_ID",
        help="Only analyze these route_id values (empty = all).",
    )
    parser.add_argument(
        "--projected-crs", default=PROJECTED_CRS, help="Projected CRS for buffering/joins."
    )
    parser.add_argument("--dpi", type=int, default=PLOT_FIG_DPI, help="Resolution for PNG exports.")
    parser.add_argument(
        "--simplify-m",
        dest="simplify_tolerance_m",
        type=float,
        default=SIMPLIFY_TOLERANCE_M,
        help="Simplify route geometry by this tolerance (projected units) before buffering; "
        "0 disables.",
    )
    parser.add_argument(
        "--plots",
        dest="make_plots",
        action="store_true",
        default=MAKE_PLOTS,
        help="Also render a per-route map PNG (slow).",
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
_PLACEHOLDER_SHP_INPUT_DIR = Path(r"data/shapefiles")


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
                "SHP_INPUT_DIR",
                "--shp-input-dir",
                args.shp_input_dir,
                SHP_INPUT_DIR,
                _PLACEHOLDER_SHP_INPUT_DIR,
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
        shp_input_dir=args.shp_input_dir,
        output_dir=args.output_dir,
        use_shape_buffer=args.use_shape_buffer,
        buffer_dist_ft=args.buffer_ft,
        route_filter=args.routes,
        projected_crs=args.projected_crs,
        plot_fig_dpi=args.dpi,
        make_plots=args.make_plots,
        simplify_tolerance_m=args.simplify_tolerance_m,
    )
    return 0


if __name__ == "__main__":
    # Strict parsing; in a notebook, notebook_safe_argv() keeps the kernel's
    # injected argv away from argparse so the CONFIG block stays in charge.
    raise SystemExit(main())
