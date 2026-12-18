"""Generate a matrix of GTFS transit routes by district coverage.

Buffers GTFS stops, intersects them with district polygons, and determines
which routes serve which districts. Outputs a route-vs-district matrix
to an Excel file.

Inputs:
    - DISTRICTS_SHP: Shapefile of district boundaries.
    - GTFS_PATH: Folder containing GTFS files: routes.txt, stops.txt,
      trips.txt, and stop_times.txt.
    - Configuration constants for buffer size, EPSG, and district ID field.

Outputs:
    - Excel file with a matrix of route_short_name vs. district (y/n).

Typical usage:
    Update the paths in the CONFIGURATION section and run from a shell or a
    Jupyter notebook.
"""

from __future__ import annotations

import logging
import os
import zipfile
from collections.abc import Mapping, Sequence
from typing import Any, Optional

import geopandas as gpd
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Shapefile of Districts (already in or to be projected to EPSG:2248, for example)
# A .zip holding the shapefile also works.
DISTRICTS_SHP = r"Path\To\Your\Districts.shp"

# Path to GTFS folder on G: drive
GTFS_PATH = r"Path\To\Your\GTFS_data"
GTFS_FILES = [
    "routes.txt",
    "stops.txt",
    "trips.txt",
    "stop_times.txt",
]

# Distance in feet (example: 1320 ~ 0.25 miles in a feet-based projection)
BUFFER_DISTANCE = 1320

# Final Excel output
OUTPUT_DIR = r"Path\To\Your\Output_Folder"
OUTPUT_EXCEL_NAME = "Excel_File.xlsx"
OUTPUT_EXCEL = os.path.join(OUTPUT_DIR, OUTPUT_EXCEL_NAME)

# Workspace folder (if you need to write intermediate shapefiles, place them here)
WORKSPACE_FOLDER = r"Path\To\Your\Temp_folder"

# Example CRS for Maryland State Plane, in feet
# EPSG:2248 => NAD83 / Maryland (ftUS)
TARGET_EPSG = 2248  # Adjust if your region uses a different EPSG code

# Specify the district column name in your shapefile
DISTRICT_FIELD = "DISTRICT"

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

# =============================================================================
# FUNCTIONS
# =============================================================================


def create_projected_stops_gdf(
    stops_df: pd.DataFrame,
    epsg_out: int,
) -> gpd.GeoDataFrame:
    """Create a projected GeoDataFrame from GTFS stops.

    Converts a GTFS stops DataFrame with WGS84 coordinates into a projected
    GeoDataFrame using the specified EPSG code.

    Args:
        stops_df (pd.DataFrame): GTFS stops table containing 'stop_lat' and 'stop_lon'.
        epsg_out (int): EPSG code to project the GeoDataFrame to.

    Returns:
        gpd.GeoDataFrame: Projected GeoDataFrame of stops.
    """
    # 1) Convert lat/lon columns to float
    stops_df["stop_lat"] = stops_df["stop_lat"].astype(float)
    stops_df["stop_lon"] = stops_df["stop_lon"].astype(float)

    # 2) Create a GeoDataFrame using WGS84
    wgs84_crs = "EPSG:4326"
    geometry = gpd.points_from_xy(x=stops_df["stop_lon"], y=stops_df["stop_lat"])
    stops_gdf = gpd.GeoDataFrame(stops_df, geometry=geometry, crs=wgs84_crs)

    # 3) Reproject to the target CRS
    stops_projected = stops_gdf.to_crs(epsg=epsg_out)
    return stops_projected


def buffer_stops_gdf(
    stops_gdf: gpd.GeoDataFrame,
    buffer_dist: float,
) -> gpd.GeoDataFrame:
    """Buffer the stop geometries by a given distance.

    Args:
        stops_gdf (gpd.GeoDataFrame): GeoDataFrame of projected stop points.
        buffer_dist (float): Buffer distance in units of the CRS (e.g., feet or meters).

    Returns:
        gpd.GeoDataFrame: GeoDataFrame with buffered geometries.
    """
    # Copy so we don't overwrite the original geometry
    stops_buffered = stops_gdf.copy()
    # .buffer() distance is in the same units as the layer's CRS
    stops_buffered["geometry"] = stops_buffered.geometry.buffer(buffer_dist)
    return stops_buffered


def intersect_districts_gdf(
    stops_buffer_gdf: gpd.GeoDataFrame,
    districts_gdf: gpd.GeoDataFrame,
) -> gpd.GeoDataFrame:
    """Intersect buffered stops with district boundaries.

    Uses a spatial overlay to find intersections between buffered stop areas
    and district polygons.

    Args:
        stops_buffer_gdf (gpd.GeoDataFrame): Buffered stop geometries.
        districts_gdf (gpd.GeoDataFrame): District boundary polygons.

    Returns:
        gpd.GeoDataFrame: Intersected geometries containing attributes from both inputs.
    """
    # Use gpd.overlay with how='intersection'
    intersected = gpd.overlay(stops_buffer_gdf, districts_gdf, how="intersection")
    return intersected


def build_route_district_matrix(
    gtfs_data: dict[str, pd.DataFrame],
    intersect_gdf: gpd.GeoDataFrame,
    district_field: str = "DISTRICT",
) -> pd.DataFrame:
    """Build a route-vs-district matrix based on GTFS stop coverage.

    Computes which GTFS routes serve which districts using stop->trip->route
    relationships and buffered stop intersections with district boundaries.

    Args:
        gtfs_data (dict[str, pd.DataFrame]): Dictionary of GTFS tables.
        intersect_gdf (gpd.GeoDataFrame): GeoDataFrame with stop and district attributes.
        district_field (str): Name of the district identifier column.

    Returns:
        pd.DataFrame: Matrix with 'route_short_name' and one column per district,
            containing 'y' or 'n'.
    """
    routes_df = gtfs_data["routes"]
    trips_df = gtfs_data["trips"]
    stop_times_df = gtfs_data["stop_times"]

    # Build quick lookups
    route_id_to_name = dict(zip(routes_df["route_id"], routes_df["route_short_name"]))
    trip_id_to_route_id = dict(zip(trips_df["trip_id"], trips_df["route_id"]))

    # Build stop_id -> set of route_ids
    stop_id_to_route_ids: dict[str, set[str]] = {}
    for row in stop_times_df.itertuples(index=False):
        trip_id = row.trip_id
        stop_id = row.stop_id
        route_id = trip_id_to_route_id.get(trip_id)
        if route_id:
            stop_id_to_route_ids.setdefault(stop_id, set()).add(route_id)

    # Gather district info for each stop_id from `intersect_gdf`
    # `intersect_gdf` must have columns: "stop_id" (from stops), and the district field
    stop_id_to_districts: dict[str, set[Any]] = {}
    for _, row in intersect_gdf.iterrows():
        stop_id_val = row["stop_id"]
        dist_val = row[district_field]
        stop_id_to_districts.setdefault(stop_id_val, set()).add(dist_val)

    # Build route -> set of districts
    route_to_districts: dict[str, set[Any]] = {}
    for stop_id, route_ids in stop_id_to_route_ids.items():
        if stop_id in stop_id_to_districts:
            these_districts = stop_id_to_districts[stop_id]
            for rt_id in route_ids:
                route_to_districts.setdefault(rt_id, set()).update(these_districts)

    # Build final matrix with route_short_name as rows, each district as a column
    all_route_ids = sorted(
        route_to_districts.keys(),
        key=lambda rid: route_id_to_name.get(rid, "zzz"),
    )
    all_districts = sorted({dist for dset in route_to_districts.values() for dist in dset})

    matrix_data: list[dict[Any, Any]] = []
    for route_id in all_route_ids:
        short_name = route_id_to_name.get(route_id, route_id)
        covered_districts = route_to_districts[route_id]
        row_dict: dict[Any, Any] = {"route_short_name": short_name}
        for dist in all_districts:
            row_dict[dist] = "y" if dist in covered_districts else "n"
        matrix_data.append(row_dict)

    df_out = pd.DataFrame(matrix_data)
    return df_out


def write_dataframe_to_excel(
    df: pd.DataFrame,
    excel_path: str,
    sheet_name: str = "districts_vs_routes",
) -> None:
    """Write a DataFrame to an Excel file.

    Args:
        df (pd.DataFrame): The DataFrame to write.
        excel_path (str): Full path to the output Excel file.
        sheet_name (str, optional): Name of the sheet to write to.
            Defaults to "districts_vs_routes".
    """
    with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=sheet_name, index=False)


# -----------------------------------------------------------------------------
# REUSABLE FUNCTIONS
# -----------------------------------------------------------------------------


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


# =============================================================================
# MAIN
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


def main() -> int:
    """Run the full route-to-district matrix generation workflow.

    Steps:
        1. Configure logging.
        2. Load GTFS data.
        3. Read and reproject district polygons.
        4. Convert GTFS stops to GeoDataFrame and project.
        5. Buffer the stops and intersect with districts.
        6. Build route-vs-district matrix.
        7. Write result to Excel.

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
        GTFS_PATH == r"Path\To\Your\GTFS_data"
        or DISTRICTS_SHP == r"Path\To\Your\Districts.shp"
        or OUTPUT_DIR == r"Path\To\Your\Output_Folder"
    ):
        logging.warning(
            "GTFS_PATH, DISTRICTS_SHP, and/or OUTPUT_DIR are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2

    # ------------------------------------------------------------------ 2 — GTFS
    try:
        gtfs_data = load_gtfs_data(
            GTFS_PATH,
            files=GTFS_FILES,  # ["routes.txt", "stops.txt", "trips.txt", "stop_times.txt"]
            dtype=str,
        )
    except (OSError, ValueError) as exc:
        logging.error("Failed to load GTFS data: %s", exc)
        return 1

    # ------------------------------------------------------------------ 3 — DISTRICTS
    districts_gdf = (
        load_shapefile(str(DISTRICTS_SHP))
        if str(DISTRICTS_SHP).lower().endswith(".zip")
        else gpd.read_file(DISTRICTS_SHP)
    )
    if districts_gdf.crs is None or districts_gdf.crs.to_epsg() != TARGET_EPSG:
        logging.info("Re-projecting districts to EPSG:%s", TARGET_EPSG)
        districts_gdf = districts_gdf.to_crs(epsg=TARGET_EPSG)

    # ------------------------------------------------------------------ 4 — STOPS → GDF
    stops_projected_gdf = create_projected_stops_gdf(
        stops_df=gtfs_data["stops"],
        epsg_out=TARGET_EPSG,
    )

    # ------------------------------------------------------------------ 5 — BUFFER + INTERSECT
    stops_buffer_gdf = buffer_stops_gdf(stops_projected_gdf, BUFFER_DISTANCE)
    intersect_gdf = intersect_districts_gdf(stops_buffer_gdf, districts_gdf)

    # ------------------------------------------------------------------ 6 — MATRIX
    df_matrix = build_route_district_matrix(
        gtfs_data=gtfs_data,
        intersect_gdf=intersect_gdf,
        district_field=DISTRICT_FIELD,
    )

    # ------------------------------------------------------------------ 7 — OUTPUT
    os.makedirs(os.path.dirname(OUTPUT_EXCEL), exist_ok=True)
    write_dataframe_to_excel(df_matrix, OUTPUT_EXCEL)
    logging.info("Done! Excel written to: %s", OUTPUT_EXCEL)
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
