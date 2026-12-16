"""Identify GTFS stops intersecting roadway, driveway, or building footprints (GeoPandas port).

Uses GeoPandas and pandas to identify GTFS stops that directly INTERSECT
(spatially overlap) with roadway, driveway, or building footprint layers.

This script performs a simple overlap check and does not use any buffers
or proximity analysis. Because a point only "overlaps" an area, every enabled
context layer must contain polygon geometries: use road-surface (edge-of-
pavement) polygons for roadways, not centerlines, since a stop point almost
never lies exactly on a centerline. It includes an optional pandas-based deduplication
step (by key fields or XY tolerance) before the spatial analysis.

All configuration is set in the 'Configuration' section below.

Outputs
-------
Each export is toggled in the Configuration section and contains only the
stops flagged for one or more conflicts:

- ``stop_conflicts.csv`` / ``stop_conflicts.xlsx`` (``OUTPUT_BASENAME`` in
  ``OUTPUT_DIR``): flagged stops with conflict attributes.
- ``stops_conflicts`` layer (``OUTPUT_LAYER_NAME``) in ``stop_conflicts.gpkg``
  (``OUTPUT_GPKG``). Only that layer is replaced; other layers in the
  GeoPackage are left untouched.
- ``stop_conflicts.shp``: optional shapefile copy of the flagged stops.

Typical usage
-------------
Update the paths in the Configuration section and run from a shell or a
Jupyter notebook.
"""

from __future__ import annotations

import logging
import math
import os
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Optional, Sequence

import geopandas as gpd
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# --- Output destinations and names ---
OUTPUT_DIR: str = r"projects\my_stop_analysis\output"
OUTPUT_GPKG: str = "./stop_conflicts.gpkg"  # created if missing
OUTPUT_LAYER_NAME: str = "stops_conflicts"
OUTPUT_BASENAME: str = "stop_conflicts"
OVERWRITE_OUTPUT: bool = True  # False: abort if any enabled output already exists

# --- Input: specify exactly ONE of the following for stops ---
STOPS_TXT_PATH: str = r""  # e.g., r"C:\data\gtfs\stops.txt"
GTFS_PATH: str = r"data\gtfs_feed_2025_10_30"  # GTFS feed folder or .zip holding stops.txt

# --- Context layers. Any vector format readable by GeoPandas. Each layer must
# contain POLYGON geometries (road surface, driveway, building footprint);
# line layers such as road centerlines are rejected. A layer whose FLAG_* toggle
# is True must be set and must exist; set the toggle to False to skip a layer.
# Each layer may also be a .zip holding the shapefile.
ROADWAYS_PATH: str = r"data\gis_layers\roads\road_surface_polygons.shp"
DRIVEWAYS_PATH: str = r"data\gis_layers\parcels\driveways.shp"
BUILDINGS_PATH: str = r"data\gis_layers\buildings\building_footprints.shp"

# --- Source CRS for context layers WITHOUT CRS metadata (e.g., a shapefile
# missing its .prj). Ignored when the layer declares its own CRS. Leave empty
# to abort instead of guessing.
ROADWAYS_SOURCE_CRS: str = ""
DRIVEWAYS_SOURCE_CRS: str = ""
BUILDINGS_SOURCE_CRS: str = ""

# --- CRS for analysis (use a local projected CRS, units = meters) ---
ANALYSIS_CRS: str = "EPSG:32618"  # e.g., WGS 84 / UTM zone 18N (m)
WGS84_CRS: str = "EPSG:4326"  # for lon/lat export

# --- Conflict toggles ---
FLAG_ROADWAYS: bool = True
FLAG_DRIVEWAYS: bool = True
FLAG_BUILDINGS: bool = True

# --- Deduping (pandas) ---
DEDUPE_STOPS: bool = True
DEDUPE_KEYS: list[str] = ["stop_id", "stop_code", "stop_name"]  # only existing columns are used
DEDUPE_XY_TOL_M: float = 0.5  # 0 to disable XY tolerance; uses rounded lon/lat grid ~meters

# --- Tabular / vector outputs ---
EXPORT_CSV: bool = True
EXPORT_XLSX: bool = False
EXPORT_GPKG: bool = True
EXPORT_SHP: bool = False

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


def _validate_config() -> None:
    """Validate configuration choices (paths, outputs, exclusivity)."""
    has_stops_txt = bool(STOPS_TXT_PATH.strip())
    has_gtfs_dir = bool(GTFS_PATH.strip())
    if has_stops_txt == has_gtfs_dir:
        raise ValueError("Specify exactly one of STOPS_TXT_PATH or GTFS_PATH.")

    if not any([EXPORT_CSV, EXPORT_XLSX, EXPORT_GPKG, EXPORT_SHP]):
        raise ValueError("Enable at least one export format.")

    for flag_name, enabled, path in (
        ("FLAG_ROADWAYS", FLAG_ROADWAYS, ROADWAYS_PATH),
        ("FLAG_DRIVEWAYS", FLAG_DRIVEWAYS, DRIVEWAYS_PATH),
        ("FLAG_BUILDINGS", FLAG_BUILDINGS, BUILDINGS_PATH),
    ):
        if enabled and not path.strip():
            raise ValueError(
                f"{flag_name} is True but its layer path is empty. "
                f"Set the path or set {flag_name} = False."
            )


def _resolve_stops_path() -> str:
    """Return the stops source: a stops.txt path, or the GTFS feed folder or .zip."""
    if STOPS_TXT_PATH.strip():
        p = Path(STOPS_TXT_PATH)
        if not p.exists():
            raise FileNotFoundError(f"stops.txt not found at: {p}")
        return str(p)
    # Fails now, before any output is written, if the feed has no stops.txt.
    with open_gtfs_file(GTFS_PATH, "stops.txt"):
        pass
    return GTFS_PATH


def _deg_tolerance_for_meters(lat_deg: float, tol_m: float) -> tuple[float, float]:
    """Convert a meter tolerance to approximate degree tolerances at a given latitude.

    Args:
        lat_deg: Latitude in degrees (use dataset mean latitude).
        tol_m: Tolerance in meters.

    Returns:
        (tol_lon_deg, tol_lat_deg)
    """
    if tol_m <= 0:
        return (0.0, 0.0)
    meters_per_deg_lat = 111_132.92
    meters_per_deg_lon = 111_412.84 * math.cos(math.radians(lat_deg))
    tol_lat_deg = tol_m / meters_per_deg_lat
    tol_lon_deg = tol_m / meters_per_deg_lon if meters_per_deg_lon > 0 else tol_m / 111_320.0
    return (tol_lon_deg, tol_lat_deg)


def _read_stops(src_stops: str) -> pd.DataFrame:
    """Read stops.txt as literal strings and return rows with usable coordinates.

    ``keep_default_na=False`` keeps identifier values such as ``"NA"`` or
    ``"null"`` as literal strings instead of converting them to missing
    values. Blank or non-numeric coordinates are then handled explicitly:
    those rows are dropped with a warning (GTFS permits blank coordinates
    for some location types).

    Args:
        src_stops: Path to GTFS stops.txt, or to a GTFS feed folder or
            ``.zip`` that holds it.

    Returns:
        Stops DataFrame with numeric stop_lat / stop_lon columns.
    """
    if os.path.isdir(src_stops) or src_stops.lower().endswith(".zip"):
        with open_gtfs_file(src_stops, "stops.txt") as handle:
            df = pd.read_csv(handle, dtype=str, keep_default_na=False)
    else:
        df = pd.read_csv(src_stops, dtype=str, keep_default_na=False)

    if "stop_lat" not in df.columns or "stop_lon" not in df.columns:
        raise ValueError("stops.txt must include 'stop_lat' and 'stop_lon' columns.")
    df["stop_lat"] = pd.to_numeric(df["stop_lat"].str.strip(), errors="coerce")
    df["stop_lon"] = pd.to_numeric(df["stop_lon"].str.strip(), errors="coerce")
    missing = df["stop_lat"].isna() | df["stop_lon"].isna()
    if missing.any():
        logging.warning(
            "Dropping %d stop(s) with blank or non-numeric coordinates.", int(missing.sum())
        )
    return df.loc[~missing].copy()


def _pandas_dedupe_stops(src_stops: str, keys: Sequence[str], xy_tol_m: float) -> pd.DataFrame:
    """Read stops.txt with pandas and return a deduplicated DataFrame.

    Args:
        src_stops: Path to GTFS stops.txt, or to a GTFS feed folder or
            ``.zip`` that holds it.
        keys: Candidate keys to dedupe by (only existing are used).
        xy_tol_m: Optional XY tolerance in meters; 0 to disable.

    Returns:
        Deduplicated stops DataFrame with numeric stop_lat / stop_lon columns.
    """
    df = _read_stops(src_stops)

    existing_keys: list[str] = [k for k in keys if k in df.columns]

    if xy_tol_m > 0:
        mean_lat = float(df["stop_lat"].mean())
        tol_lon_deg, tol_lat_deg = _deg_tolerance_for_meters(mean_lat, xy_tol_m)

        if tol_lon_deg > 0:
            df["_lon_q"] = (df["stop_lon"] / tol_lon_deg).round().astype("Int64")
        else:
            df["_lon_q"] = (df["stop_lon"]).round(7)
        if tol_lat_deg > 0:
            df["_lat_q"] = (df["stop_lat"] / tol_lat_deg).round().astype("Int64")
        else:
            df["_lat_q"] = (df["stop_lat"]).round(7)

        subset: list[str] = existing_keys + ["_lon_q", "_lat_q"]
    else:
        subset = existing_keys if existing_keys else ["stop_lon", "stop_lat"]

    df = df.drop_duplicates(subset=subset, keep="first").copy()
    df = df.drop(columns=[c for c in ("_lon_q", "_lat_q") if c in df.columns])
    return df


def _stops_to_gdf(stops_df: pd.DataFrame, analysis_crs: str) -> gpd.GeoDataFrame:
    """Build a GeoDataFrame from stops with stop_lon / stop_lat and project it."""
    gdf = gpd.GeoDataFrame(
        stops_df,
        geometry=gpd.points_from_xy(stops_df["stop_lon"], stops_df["stop_lat"]),
        crs=WGS84_CRS,
    )
    return gdf.to_crs(analysis_crs)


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


def _load_context(path: str, analysis_crs: str, source_crs: str = "") -> Optional[gpd.GeoDataFrame]:
    """Load a polygon context layer, projected to the analysis CRS.

    Args:
        path: Path to the layer. An empty path returns ``None``.
        analysis_crs: CRS to project the layer to.
        source_crs: CRS to assign if the layer has no CRS metadata. Ignored
            when the layer declares its own CRS.

    Returns:
        The projected layer, or ``None`` if ``path`` is empty.

    Raises:
        FileNotFoundError: ``path`` is set but does not exist.
        ValueError: The layer has no CRS metadata and ``source_crs`` is
            empty, or the layer contains non-polygon geometries.
    """
    if not path or not path.strip():
        return None
    if not Path(path).exists():
        raise FileNotFoundError(f"Context layer not found: {path}")
    gdf = load_shapefile(str(path)) if str(path).lower().endswith(".zip") else gpd.read_file(path)
    if gdf.crs is None:
        if not source_crs.strip():
            raise ValueError(
                f"Context layer has no CRS metadata: {path}. Set its *_SOURCE_CRS "
                "value in the CONFIGURATION section to the layer's actual CRS."
            )
        logging.info("Context layer has no CRS metadata; using %s: %s", source_crs, path)
        gdf = gdf.set_crs(source_crs)
    if gdf.crs != analysis_crs:
        gdf = gdf.to_crs(analysis_crs)

    geom_types = set(gdf.geometry.dropna().geom_type.unique())
    non_polygon = geom_types - {"Polygon", "MultiPolygon"}
    if non_polygon:
        raise ValueError(
            f"Context layer must contain only polygons, found {sorted(non_polygon)}: {path}. "
            "A stop point rarely lies exactly on a line; use road-surface polygons "
            "rather than centerlines."
        )
    if gdf.empty:
        logging.warning("Context layer has no features: %s", path)
    return gdf


def _flag_intersections(
    stops_gdf: gpd.GeoDataFrame,
    context_gdf: Optional[gpd.GeoDataFrame],
    flag_field: str,
) -> gpd.GeoDataFrame:
    """Set ``flag_field`` = 1 for stops that INTERSECT any feature in ``context_gdf``."""
    stops_gdf[flag_field] = 0
    if context_gdf is None or context_gdf.empty:
        return stops_gdf

    joined = gpd.sjoin(
        stops_gdf[[stops_gdf.geometry.name]],
        context_gdf[[context_gdf.geometry.name]],
        how="inner",
        predicate="intersects",
    )
    hit_idx = joined.index.unique()
    stops_gdf.loc[hit_idx, flag_field] = 1
    return stops_gdf


def _add_conflict_summary(stops_gdf: gpd.GeoDataFrame, flags: Sequence[str]) -> gpd.GeoDataFrame:
    """Add ``conflict_types`` (comma-joined) and ``has_conflict`` columns."""
    flag_df = stops_gdf[list(flags)].fillna(0).astype(int)
    stops_gdf["conflict_types"] = flag_df.apply(
        lambda row: ",".join(name for name, v in row.items() if v == 1),
        axis=1,
    )
    stops_gdf["has_conflict"] = (flag_df.sum(axis=1) > 0).astype(int)
    return stops_gdf


def _add_lon_lat(stops_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Add WGS84 lon/lat columns for CSV convenience."""
    wgs = stops_gdf.geometry.to_crs(WGS84_CRS)
    stops_gdf["lon"] = wgs.x.to_numpy()
    stops_gdf["lat"] = wgs.y.to_numpy()
    return stops_gdf


def _export_conflicts(
    conflicts_gdf: gpd.GeoDataFrame,
    csv_path: Optional[str],
    xlsx_path: Optional[str],
    shp_path: Optional[str],
    gpkg_path: Optional[str],
    layer_name: Optional[str],
    overwrite: bool,
) -> None:
    """Export conflicts to requested formats."""
    geom_col = conflicts_gdf.geometry.name
    attr_df = pd.DataFrame(conflicts_gdf.drop(columns=[geom_col]))

    shp_exts = (".shp", ".shx", ".dbf", ".prj", ".cpg")
    if not overwrite:
        # Check every target before writing anything, so a refusal never
        # leaves a partial set of outputs behind.
        existing: list[str] = []
        if gpkg_path and layer_name and Path(gpkg_path).exists():
            if layer_name in set(gpd.list_layers(gpkg_path)["name"]):
                existing.append(f"{gpkg_path} (layer '{layer_name}')")
        if shp_path:
            existing += [
                str(Path(shp_path).with_suffix(ext))
                for ext in shp_exts
                if Path(shp_path).with_suffix(ext).exists()
            ]
        existing += [p for p in (csv_path, xlsx_path) if p and Path(p).exists()]
        if existing:
            raise FileExistsError(
                "OVERWRITE_OUTPUT is False and these outputs already exist: " + ", ".join(existing)
            )

    if gpkg_path and layer_name:
        gpkg_p = Path(gpkg_path)
        gpkg_p.parent.mkdir(parents=True, exist_ok=True)
        # Writing a named layer replaces only that layer; other layers in an
        # existing GeoPackage are preserved.
        conflicts_gdf.to_file(gpkg_p, layer=layer_name, driver="GPKG")

    if shp_path:
        shp_p = Path(shp_path)
        shp_p.parent.mkdir(parents=True, exist_ok=True)
        for ext in shp_exts:
            sib = shp_p.with_suffix(ext)
            if sib.exists():
                sib.unlink()
        conflicts_gdf.to_file(shp_p, driver="ESRI Shapefile")

    if csv_path:
        Path(csv_path).parent.mkdir(parents=True, exist_ok=True)
        attr_df.to_csv(csv_path, index=False)

    if xlsx_path:
        Path(xlsx_path).parent.mkdir(parents=True, exist_ok=True)
        attr_df.to_excel(xlsx_path, index=False)


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Run minimal stop conflict checker (overlap-only; pandas dedupe retained).

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if (
        OUTPUT_DIR == r"projects\my_stop_analysis\output"
        or GTFS_PATH == r"data\gtfs_feed_2025_10_30"
    ):
        logging.warning(
            "OUTPUT_DIR and/or GTFS_PATH are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2
    _validate_config()

    src_stops = _resolve_stops_path()
    out_dir = Path(OUTPUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)

    if DEDUPE_STOPS:
        stops_df = _pandas_dedupe_stops(
            src_stops=src_stops, keys=DEDUPE_KEYS, xy_tol_m=DEDUPE_XY_TOL_M
        )
    else:
        stops_df = _read_stops(src_stops)

    stops_gdf = _stops_to_gdf(stops_df, ANALYSIS_CRS)

    # Only enabled layers are loaded; _validate_config() guarantees each has a path.
    road_gdf = drv_gdf = bld_gdf = None
    if FLAG_ROADWAYS:
        road_gdf = _load_context(ROADWAYS_PATH, ANALYSIS_CRS, ROADWAYS_SOURCE_CRS)
    if FLAG_DRIVEWAYS:
        drv_gdf = _load_context(DRIVEWAYS_PATH, ANALYSIS_CRS, DRIVEWAYS_SOURCE_CRS)
    if FLAG_BUILDINGS:
        bld_gdf = _load_context(BUILDINGS_PATH, ANALYSIS_CRS, BUILDINGS_SOURCE_CRS)

    work_gdf = stops_gdf.copy()

    work_gdf = _flag_intersections(work_gdf, road_gdf, "in_roadway")
    work_gdf = _flag_intersections(work_gdf, drv_gdf, "in_driveway")
    work_gdf = _flag_intersections(work_gdf, bld_gdf, "in_building")

    flags: list[str] = ["in_roadway", "in_driveway", "in_building"]
    work_gdf = _add_conflict_summary(work_gdf, flags)
    work_gdf = _add_lon_lat(work_gdf)

    conflicts_gdf = work_gdf[work_gdf["has_conflict"] == 1].copy()

    shp_path = str(out_dir / f"{OUTPUT_BASENAME}.shp") if EXPORT_SHP else None
    csv_path = str(out_dir / f"{OUTPUT_BASENAME}.csv") if EXPORT_CSV else None
    xlsx_path = str(out_dir / f"{OUTPUT_BASENAME}.xlsx") if EXPORT_XLSX else None
    gpkg_path = OUTPUT_GPKG if EXPORT_GPKG else None
    layer_name = OUTPUT_LAYER_NAME if EXPORT_GPKG else None

    _export_conflicts(
        conflicts_gdf=conflicts_gdf,
        csv_path=csv_path,
        xlsx_path=xlsx_path,
        shp_path=shp_path,
        gpkg_path=gpkg_path,
        layer_name=layer_name,
        overwrite=OVERWRITE_OUTPUT,
    )

    total = len(work_gdf)
    n_conf = len(conflicts_gdf)
    pct = (n_conf / total * 100.0) if total else 0.0
    logging.info("Stops checked (post-pandas-dedupe): %d", total)
    logging.info("Stops with conflicts: %d (%.1f%%)", n_conf, pct)
    logging.info(
        "Vector export: %s %s",
        os.path.abspath(gpkg_path) if gpkg_path else "(GPKG disabled)",
        "and " + shp_path if shp_path else "",
    )
    logging.info(
        "Tabular export: %s %s",
        csv_path if csv_path else "(CSV disabled)",
        "and " + xlsx_path if xlsx_path else "",
    )
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
