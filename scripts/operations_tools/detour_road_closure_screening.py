#!/usr/bin/env python3
"""Screen scheduled GTFS service for road-closure / detour exposure.

This script is intended as a planning-screening tool, not an automatic detour
router. It answers four practical questions:

1. Which scheduled route alignments intersect a closure area?
2. Which active trips are likely to traverse that area while the closure is in
   effect?
3. Which scheduled stops are physically close to the closure?
4. Which trip IDs should be *flagged* in later OTP/runtime work as potentially
   detour-exposed?

The script deliberately does NOT interpret a closure-exposed trip as something
that should be removed from OTP. Its OTP output is a flag table only. Whether a
planner excludes, stratifies, or retains those trips is a downstream analysis
choice.

Method summary
--------------
* Read one service day from GTFS, including calendar/calendar_dates.
* Build route-shape LineStrings from shapes.txt.
* Buffer each closure by a configurable number of feet.
* Intersect active GTFS shapes with buffered closure geometry.
* For each crossing, project scheduled stops onto the route shape and estimate
  the scheduled time at the crossing by interpolating between bracketing stops.
* When a trustworthy crossing-time estimate is available, use that estimate to
  decide whether the trip traverses the closure while it is active.
* When passage-time interpolation is unsafe (for example, a looping/retracing
  shape whose stop projections are not monotonic), fall back to the coarser
  test "trip schedule overlaps closure window" and record that fallback.

This hierarchy is intentionally conservative. A route alignment intersecting a
closure is evidence of exposure. It is not proof that a bus was actually
rerouted, delayed, or canceled.

Expected environment
--------------------
Designed for Python 3.9+ with pandas 1.x, geopandas, shapely and pyproj. The
script avoids Python 3.10-only type-hint syntax.

Typical use
-----------
1. Export road closures as a shapefile/GeoPackage/GeoJSON layer.
2. Set GTFS_ZIP, CLOSURES_PATH, SERVICE_DATE and the closure time fields below.
3. Run the script.
4. Review affected_routes.csv / affected_trips.csv and the GeoPackage layers.
5. Optionally feed otp_detour_flags.csv into an OTP workflow as a FLAG, not an
   automatic exclusion list.

Important limitations
---------------------
* GTFS shapes are scheduled alignments. They do not show the actual detour path.
* The crossing-time estimate assumes stop order follows distance along the GTFS
  shape. Complex loops/retracing alignments are detected and downgraded to a
  coarser trip-overlap test.
* Frequency-based GTFS trips (frequencies.txt) are skipped by default because a
  template trip is not one specific scheduled departure. Convert/expand them or
  change the policy before relying on the results.
* A closure polygon/line may be too broad or too narrow. Buffer distance is a
  screening parameter and should be reviewed visually.
* This is not a road-network router and does not identify a legal replacement
  path around a closure.
"""

from __future__ import annotations

import logging
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import geopandas as gpd
import numpy as np
import pandas as pd
from pyproj import CRS
from shapely.geometry import GeometryCollection, LineString, MultiLineString, MultiPoint, Point
from shapely.geometry.base import BaseGeometry

# =============================================================================
# USER CONFIGURATION
# =============================================================================

GTFS_ZIP = Path(r"C:\path\to\gtfs.zip")
CLOSURES_PATH = Path(r"C:\path\to\road_closures.gpkg")
CLOSURES_LAYER: Optional[str] = None
OUTPUT_DIR = Path(r"C:\path\to\detour_screening_output")

# Analyze one GTFS service day per run. Running a discrete service date keeps
# calendar logic and GTFS times >24:00 unambiguous.
SERVICE_DATE = date(2026, 12, 8)

# Optional route filter. Values may match either route_id or route_short_name.
# None = all active routes.
ROUTE_FILTER: Optional[Sequence[str]] = None

# Closure identifiers and times. If the configured fields are absent, the
# global window below is used for every closure feature.
CLOSURE_ID_FIELD: Optional[str] = "closure_id"
CLOSURE_START_FIELD: Optional[str] = "start_time"
CLOSURE_END_FIELD: Optional[str] = "end_time"

# Accept HH:MM, HH:MM:SS, or GTFS-style values above 24:00.
GLOBAL_CLOSURE_START = "00:00:00"
GLOBAL_CLOSURE_END = "24:00:00"

# Buffer the closure before intersecting GTFS route shapes. This is useful when
# the closure layer is a road centerline and GTFS alignment is slightly offset.
CLOSURE_BUFFER_FT = 50.0

# Stops within this distance of the ORIGINAL closure geometry are marked as
# physically near the closure. This can differ from the shape-screening buffer.
STOP_IMPACT_BUFFER_FT = 150.0

# Projected CRS used for spatial work. None = estimate a local UTM CRS from the
# closure layer. Fairfax users may prefer "EPSG:2283" explicitly.
TARGET_CRS: Optional[str] = None

# Passage-time logic. True = use a scheduled crossing-time estimate when the
# stop projections are safe; otherwise fall back to trip/window overlap.
USE_ESTIMATED_PASSAGE_TIME = True

# A small allowance around the closure window prevents second-level boundary
# noise from changing a trip classification.
TIME_WINDOW_TOLERANCE_MIN = 1.0

# Frequency-based GTFS requires expansion before trip-level screening is
# meaningful. Leave True unless the input has already been converted to
# explicit trips.
SKIP_FREQUENCY_TRIPS = True

# Optional stop-ridership input. This is intentionally generic because agency
# exports vary. Example: join STOP_ID to GTFS stop_code and sum BOARD_ALL and
# ALIGHT_ALL for physically closure-near stops.
RIDERSHIP_CSV: Optional[Path] = None
RIDERSHIP_INPUT_STOP_FIELD = "STOP_ID"
RIDERSHIP_GTFS_STOP_FIELD = "stop_code"
RIDERSHIP_VALUE_FIELDS: Sequence[str] = ("BOARD_ALL", "ALIGHT_ALL")

WRITE_GPKG = True
OUTPUT_GPKG_NAME = "detour_screening.gpkg"

LOG_LEVEL = logging.INFO


# =============================================================================
# DATA CLASSES
# =============================================================================


@dataclass(frozen=True)
class ClosureWindow:
    """One closure feature and its service-day time window."""

    closure_id: str
    start_sec: int
    end_sec: int


@dataclass(frozen=True)
class Crossing:
    """One route-shape crossing of one buffered closure."""

    closure_id: str
    shape_id: str
    crossing_index: int
    shape_position: float
    shape_fraction: float
    geometry: BaseGeometry


# =============================================================================
# LOGGING / SMALL HELPERS
# =============================================================================


def configure_logging() -> None:
    """Configure concise console logging."""
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )


def normalize_id(value: object) -> str:
    """Normalize an identifier without coercing numeric-looking IDs to floats."""
    if pd.isna(value):
        return ""
    text = str(value).strip()
    if re.fullmatch(r"-?\d+\.0", text):
        return text[:-2]
    return text


def gtfs_time_to_seconds(value: object) -> Optional[int]:
    """Convert GTFS HH:MM[:SS], including hours >=24, to seconds."""
    if pd.isna(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError("Invalid time value: {!r}".format(value))
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(parts[2]) if len(parts) == 3 else 0
    if hour < 0 or not 0 <= minute <= 59 or not 0 <= second <= 59:
        raise ValueError("Invalid time value: {!r}".format(value))
    return hour * 3600 + minute * 60 + second


def seconds_to_gtfs_time(value: Optional[float]) -> str:
    """Format seconds from service-day midnight as GTFS-style HH:MM:SS."""
    if value is None or pd.isna(value):
        return ""
    total = int(round(float(value)))
    sign = "-" if total < 0 else ""
    total = abs(total)
    hour, remainder = divmod(total, 3600)
    minute, second = divmod(remainder, 60)
    return "{}{:02d}:{:02d}:{:02d}".format(sign, hour, minute, second)


def read_gtfs_table(
    archive: zipfile.ZipFile,
    filename: str,
    required: bool = True,
    **kwargs: object,
) -> pd.DataFrame:
    """Read one GTFS CSV from a ZIP archive."""
    if filename not in archive.namelist():
        if required:
            raise FileNotFoundError("GTFS is missing required {}".format(filename))
        return pd.DataFrame()
    with archive.open(filename) as handle:
        return pd.read_csv(handle, dtype=str, **kwargs)


def feet_to_crs_units(feet: float, crs: object) -> float:
    """Convert feet to the linear units of a projected CRS."""
    parsed = CRS.from_user_input(crs)
    if not parsed.is_projected:
        raise ValueError("Spatial work requires a projected CRS, got {}".format(crs))
    axis = parsed.axis_info[0]
    meters_per_unit = axis.unit_conversion_factor
    if not meters_per_unit or meters_per_unit <= 0:
        raise ValueError("Could not determine linear units for {}".format(crs))
    return feet * 0.3048 / meters_per_unit


def active_service_ids(
    calendar: pd.DataFrame,
    calendar_dates: pd.DataFrame,
    service_date: date,
) -> set:
    """Return GTFS service_ids active on one date."""
    active: set = set()
    date_text = service_date.strftime("%Y%m%d")

    if not calendar.empty:
        weekday = service_date.strftime("%A").lower()
        cal = calendar.copy()
        for column in ("service_id", "start_date", "end_date", weekday):
            if column not in cal.columns:
                raise ValueError("calendar.txt missing {}".format(column))
        mask = (
            (cal["start_date"] <= date_text)
            & (cal["end_date"] >= date_text)
            & (cal[weekday] == "1")
        )
        active.update(cal.loc[mask, "service_id"].map(normalize_id))

    if not calendar_dates.empty:
        required = {"service_id", "date", "exception_type"}
        missing = required - set(calendar_dates.columns)
        if missing:
            raise ValueError("calendar_dates.txt missing {}".format(", ".join(sorted(missing))))
        day = calendar_dates[calendar_dates["date"] == date_text]
        additions = day.loc[day["exception_type"] == "1", "service_id"].map(normalize_id)
        removals = day.loc[day["exception_type"] == "2", "service_id"].map(normalize_id)
        active.update(additions)
        active.difference_update(removals)

    if not active:
        raise ValueError("No active GTFS service found for {}".format(service_date))
    return active


def choose_projected_crs(closures: gpd.GeoDataFrame) -> object:
    """Use configured CRS or estimate a local projected CRS."""
    if TARGET_CRS:
        return TARGET_CRS
    estimated = closures.estimate_utm_crs()
    if estimated is None:
        raise ValueError("Could not estimate a local projected CRS. Set TARGET_CRS explicitly.")
    return estimated


def _parse_closure_time_value(value: object, service_date: date) -> Optional[int]:
    """Parse a closure time or datetime into seconds from service-day midnight."""
    if value is None or pd.isna(value):
        return None

    if isinstance(value, pd.Timestamp):
        stamp = value.to_pydatetime()
    elif isinstance(value, datetime):
        stamp = value
    else:
        text = str(value).strip()
        if not text:
            return None
        # Time-only values retain GTFS hours >24. Datetime-like values are
        # interpreted relative to the configured service date.
        if re.fullmatch(r"\d{1,3}:\d{2}(:\d{2})?", text):
            return gtfs_time_to_seconds(text)
        stamp = pd.to_datetime(text, errors="raise").to_pydatetime()

    day_offset = (stamp.date() - service_date).days
    return day_offset * 86400 + stamp.hour * 3600 + stamp.minute * 60 + stamp.second


def load_closures() -> Tuple[gpd.GeoDataFrame, Dict[str, ClosureWindow], object]:
    """Read, identify, time-window, and project closure geometries."""
    kwargs: Dict[str, object] = {}
    if CLOSURES_LAYER:
        kwargs["layer"] = CLOSURES_LAYER
    closures = gpd.read_file(CLOSURES_PATH, **kwargs)
    if closures.empty:
        raise ValueError("Closure layer contains no features")
    if closures.crs is None:
        raise ValueError("Closure layer must have a defined CRS")
    closures = closures.loc[~closures.geometry.is_empty & closures.geometry.notna()].copy()
    if closures.empty:
        raise ValueError("Closure layer contains no usable geometry")

    if CLOSURE_ID_FIELD and CLOSURE_ID_FIELD in closures.columns:
        closure_ids = closures[CLOSURE_ID_FIELD].map(normalize_id)
    else:
        closure_ids = pd.Series(
            ["closure_{}".format(index + 1) for index in range(len(closures))],
            index=closures.index,
        )
    if closure_ids.duplicated().any() or (closure_ids == "").any():
        raise ValueError("Closure IDs must be nonblank and unique")
    closures["closure_id"] = closure_ids

    windows: Dict[str, ClosureWindow] = {}
    for _, row in closures.iterrows():
        closure_id = row["closure_id"]
        start_raw = (
            row[CLOSURE_START_FIELD]
            if CLOSURE_START_FIELD and CLOSURE_START_FIELD in closures.columns
            else GLOBAL_CLOSURE_START
        )
        end_raw = (
            row[CLOSURE_END_FIELD]
            if CLOSURE_END_FIELD and CLOSURE_END_FIELD in closures.columns
            else GLOBAL_CLOSURE_END
        )
        start_sec = _parse_closure_time_value(start_raw, SERVICE_DATE)
        end_sec = _parse_closure_time_value(end_raw, SERVICE_DATE)
        if start_sec is None:
            start_sec = gtfs_time_to_seconds(GLOBAL_CLOSURE_START)
        if end_sec is None:
            end_sec = gtfs_time_to_seconds(GLOBAL_CLOSURE_END)
        assert start_sec is not None and end_sec is not None
        if end_sec < start_sec:
            end_sec += 86400
        windows[closure_id] = ClosureWindow(closure_id, start_sec, end_sec)

    projected_crs = choose_projected_crs(closures)
    closures = closures.to_crs(projected_crs)
    return closures, windows, projected_crs


# =============================================================================
# GTFS PREPARATION
# =============================================================================


def load_gtfs() -> Dict[str, pd.DataFrame]:
    """Read the GTFS tables required by this workflow."""
    with zipfile.ZipFile(GTFS_ZIP) as archive:
        tables = {
            "routes": read_gtfs_table(archive, "routes.txt"),
            "trips": read_gtfs_table(archive, "trips.txt"),
            "stop_times": read_gtfs_table(archive, "stop_times.txt"),
            "stops": read_gtfs_table(archive, "stops.txt"),
            "shapes": read_gtfs_table(archive, "shapes.txt"),
            "calendar": read_gtfs_table(archive, "calendar.txt", required=False),
            "calendar_dates": read_gtfs_table(archive, "calendar_dates.txt", required=False),
            "frequencies": read_gtfs_table(archive, "frequencies.txt", required=False),
        }

    if tables["calendar"].empty and tables["calendar_dates"].empty:
        raise ValueError("GTFS must contain calendar.txt or calendar_dates.txt")

    for table_name in ("routes", "trips", "stop_times", "stops", "shapes"):
        for column in tables[table_name].columns:
            if column.endswith("_id") or column in ("stop_code",):
                tables[table_name][column] = tables[table_name][column].map(normalize_id)
    return tables


def filter_active_trips(tables: Dict[str, pd.DataFrame]) -> Tuple[pd.DataFrame, List[str]]:
    """Select trips active on SERVICE_DATE and apply optional route filters."""
    services = active_service_ids(tables["calendar"], tables["calendar_dates"], SERVICE_DATE)
    trips = tables["trips"].copy()
    trips = trips[trips["service_id"].isin(services)].copy()

    routes = tables["routes"].copy()
    route_columns = [
        column for column in ("route_id", "route_short_name", "route_long_name") if column in routes
    ]
    trips = trips.merge(routes[route_columns], on="route_id", how="left", validate="many_to_one")

    if ROUTE_FILTER:
        wanted = {normalize_id(value) for value in ROUTE_FILTER}
        mask = trips["route_id"].isin(wanted)
        if "route_short_name" in trips.columns:
            mask |= trips["route_short_name"].map(normalize_id).isin(wanted)
        trips = trips[mask].copy()

    warnings: List[str] = []
    frequencies = tables["frequencies"]
    if not frequencies.empty and "trip_id" in frequencies.columns:
        frequency_trip_ids = set(frequencies["trip_id"].map(normalize_id))
        active_frequency = trips["trip_id"].isin(frequency_trip_ids)
        count = int(active_frequency.sum())
        if count:
            message = "{} active trip template(s) appear in frequencies.txt".format(count)
            if SKIP_FREQUENCY_TRIPS:
                trips = trips[~active_frequency].copy()
                message += "; skipped because trip-level exposure requires expansion"
            else:
                message += "; retained, but results may not represent each departure"
            warnings.append(message)

    if trips.empty:
        raise ValueError("No active trips remain after service-date/route filtering")
    if "shape_id" not in trips.columns or trips["shape_id"].eq("").all():
        raise ValueError("Active GTFS trips must reference shapes.txt for closure screening")
    return trips, warnings


def build_shape_gdf(
    shapes: pd.DataFrame,
    active_shape_ids: Iterable[str],
    projected_crs: object,
) -> gpd.GeoDataFrame:
    """Build projected LineStrings for active GTFS shapes."""
    required = {"shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"}
    missing = required - set(shapes.columns)
    if missing:
        raise ValueError("shapes.txt missing {}".format(", ".join(sorted(missing))))

    selected = shapes[shapes["shape_id"].isin(set(active_shape_ids))].copy()
    selected["shape_pt_sequence_num"] = pd.to_numeric(
        selected["shape_pt_sequence"], errors="coerce"
    )
    selected["lat"] = pd.to_numeric(selected["shape_pt_lat"], errors="coerce")
    selected["lon"] = pd.to_numeric(selected["shape_pt_lon"], errors="coerce")
    selected = selected.dropna(subset=["shape_pt_sequence_num", "lat", "lon"])

    rows: List[Dict[str, object]] = []
    for shape_id, group in selected.groupby("shape_id", sort=False):
        ordered = group.sort_values("shape_pt_sequence_num")
        coords = list(zip(ordered["lon"], ordered["lat"]))
        if len(coords) < 2:
            continue
        line = LineString(coords)
        if line.is_empty or line.length == 0:
            continue
        rows.append({"shape_id": shape_id, "geometry": line})

    if not rows:
        raise ValueError("Could not build any usable GTFS shape LineStrings")
    gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs="EPSG:4326")
    return gdf.to_crs(projected_crs)


def build_stop_gdf(stops: pd.DataFrame, projected_crs: object) -> gpd.GeoDataFrame:
    """Build projected stop points."""
    required = {"stop_id", "stop_lat", "stop_lon"}
    missing = required - set(stops.columns)
    if missing:
        raise ValueError("stops.txt missing {}".format(", ".join(sorted(missing))))
    work = stops.copy()
    work["lat"] = pd.to_numeric(work["stop_lat"], errors="coerce")
    work["lon"] = pd.to_numeric(work["stop_lon"], errors="coerce")
    work = work.dropna(subset=["lat", "lon"]).copy()
    geometry = gpd.points_from_xy(work["lon"], work["lat"])
    gdf = gpd.GeoDataFrame(work, geometry=geometry, crs="EPSG:4326")
    return gdf.to_crs(projected_crs)


def prepare_active_stop_times(
    stop_times: pd.DataFrame,
    active_trips: pd.DataFrame,
) -> pd.DataFrame:
    """Prepare scheduled stop visits for active trips."""
    required = {"trip_id", "stop_id", "stop_sequence"}
    missing = required - set(stop_times.columns)
    if missing:
        raise ValueError("stop_times.txt missing {}".format(", ".join(sorted(missing))))

    work = stop_times[stop_times["trip_id"].isin(set(active_trips["trip_id"]))].copy()
    work["stop_sequence_num"] = pd.to_numeric(work["stop_sequence"], errors="coerce")
    work = work.dropna(subset=["stop_sequence_num"])

    arrival = (
        work["arrival_time"]
        if "arrival_time" in work.columns
        else pd.Series(index=work.index, dtype=object)
    )
    departure = (
        work["departure_time"]
        if "departure_time" in work.columns
        else pd.Series(index=work.index, dtype=object)
    )
    work["arrival_sec"] = arrival.map(gtfs_time_to_seconds)
    work["departure_sec"] = departure.map(gtfs_time_to_seconds)
    work["scheduled_sec"] = work["departure_sec"].combine_first(work["arrival_sec"])
    work = work.dropna(subset=["scheduled_sec"])
    work["scheduled_sec"] = work["scheduled_sec"].astype(float)
    return work


def trip_time_bounds(stop_times: pd.DataFrame) -> pd.DataFrame:
    """Return first/last scheduled seconds for each trip."""
    bounds = stop_times.groupby("trip_id", as_index=False)["scheduled_sec"].agg(
        trip_start_sec="min", trip_end_sec="max"
    )
    return bounds


# =============================================================================
# SPATIAL CROSSINGS AND TIME ESTIMATION
# =============================================================================


def crossing_points(intersection: BaseGeometry) -> List[Point]:
    """Return representative points for each disconnected intersection part."""
    if intersection.is_empty:
        return []
    if isinstance(intersection, Point):
        return [intersection]
    if isinstance(intersection, MultiPoint):
        return list(intersection.geoms)
    if isinstance(intersection, LineString):
        return [intersection.interpolate(0.5, normalized=True)]
    if isinstance(intersection, MultiLineString):
        return [
            part.interpolate(0.5, normalized=True)
            for part in intersection.geoms
            if not part.is_empty
        ]
    if isinstance(intersection, GeometryCollection):
        points: List[Point] = []
        for part in intersection.geoms:
            points.extend(crossing_points(part))
        return points
    # Polygons are unusual for line/area intersection but representative_point
    # remains a safe last-resort location to project back to the route shape.
    return [intersection.representative_point()]


def find_shape_closure_crossings(
    shape_gdf: gpd.GeoDataFrame,
    closures: gpd.GeoDataFrame,
    projected_crs: object,
) -> Tuple[pd.DataFrame, gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Intersect GTFS shapes with buffered closures and enumerate crossings."""
    buffer_units = feet_to_crs_units(CLOSURE_BUFFER_FT, projected_crs)
    closure_buffers = closures[["closure_id", "geometry"]].copy()
    closure_buffers["geometry"] = closure_buffers.geometry.buffer(buffer_units)

    rows: List[Dict[str, object]] = []
    point_rows: List[Dict[str, object]] = []

    for _, closure in closure_buffers.iterrows():
        closure_id = closure["closure_id"]
        candidate_shapes = shape_gdf[shape_gdf.intersects(closure.geometry)]
        for _, shape_row in candidate_shapes.iterrows():
            shape = shape_row.geometry
            intersection = shape.intersection(closure.geometry)
            points = crossing_points(intersection)
            for crossing_index, point in enumerate(points, start=1):
                position = float(shape.project(point))
                fraction = position / float(shape.length) if shape.length else np.nan
                row = {
                    "closure_id": closure_id,
                    "shape_id": shape_row["shape_id"],
                    "crossing_index": crossing_index,
                    "shape_position": position,
                    "shape_fraction": fraction,
                }
                rows.append(row)
                point_rows.append(dict(row, geometry=point))

    crossings = pd.DataFrame(rows)
    crossing_gdf = gpd.GeoDataFrame(point_rows, geometry="geometry", crs=projected_crs)
    return crossings, crossing_gdf, closure_buffers


def build_trip_stop_projection_cache(
    active_trips: pd.DataFrame,
    active_stop_times: pd.DataFrame,
    stop_gdf: gpd.GeoDataFrame,
    shape_gdf: gpd.GeoDataFrame,
) -> Tuple[Dict[str, pd.DataFrame], Dict[str, str]]:
    """Project each trip's scheduled stops onto its GTFS shape.

    Returns:
        (cache, issues): ``cache`` maps trip_id -> stop schedule with
        shape_position; ``issues`` maps trip_id -> reason passage
        interpolation is unsafe.
    """
    shape_lookup = shape_gdf.set_index("shape_id").geometry.to_dict()
    stop_lookup = stop_gdf.set_index("stop_id").geometry.to_dict()
    trip_shapes = active_trips.set_index("trip_id")["shape_id"].to_dict()

    cache: Dict[str, pd.DataFrame] = {}
    issues: Dict[str, str] = {}

    for trip_id, group in active_stop_times.groupby("trip_id", sort=False):
        shape_id = trip_shapes.get(trip_id)
        shape = shape_lookup.get(shape_id)
        if shape is None:
            issues[trip_id] = "missing_shape_geometry"
            continue

        work = group.sort_values("stop_sequence_num").copy()
        positions: List[float] = []
        valid = True
        for stop_id in work["stop_id"]:
            point = stop_lookup.get(stop_id)
            if point is None:
                valid = False
                positions.append(np.nan)
            else:
                positions.append(float(shape.project(point)))
        work["shape_position"] = positions
        if not valid or work["shape_position"].isna().any():
            issues[trip_id] = "missing_stop_geometry"
            continue

        diffs = work["shape_position"].diff().dropna()
        tolerance = max(float(shape.length) * 1e-6, 0.01)
        if (diffs < -tolerance).any():
            issues[trip_id] = "non_monotonic_stop_projection_loop_or_retrace"
            continue

        # Collapse duplicate projected positions, retaining the mean scheduled
        # time at a shared platform/identical projection.
        work = (
            work.groupby("shape_position", as_index=False)
            .agg(
                scheduled_sec=("scheduled_sec", "mean"),
                first_stop_sequence=("stop_sequence_num", "min"),
            )
            .sort_values("shape_position")
        )
        if len(work) < 2:
            issues[trip_id] = "insufficient_projected_stops"
            continue
        cache[trip_id] = work

    return cache, issues


def interpolate_passage_time(
    projected_stops: pd.DataFrame,
    crossing_position: float,
) -> Optional[float]:
    """Interpolate scheduled seconds at one position along a shape."""
    positions = projected_stops["shape_position"].to_numpy(dtype=float)
    times = projected_stops["scheduled_sec"].to_numpy(dtype=float)
    if crossing_position < positions[0] or crossing_position > positions[-1]:
        return None

    right = int(np.searchsorted(positions, crossing_position, side="left"))
    if right < len(positions) and math.isclose(
        positions[right], crossing_position, rel_tol=0.0, abs_tol=1e-9
    ):
        return float(times[right])
    if right == 0 or right >= len(positions):
        return None

    left = right - 1
    distance = positions[right] - positions[left]
    if distance <= 0:
        return None
    ratio = (crossing_position - positions[left]) / distance
    return float(times[left] + ratio * (times[right] - times[left]))


def windows_overlap(
    trip_start: float,
    trip_end: float,
    closure_start: int,
    closure_end: int,
    tolerance_sec: float,
) -> bool:
    """Test whether a trip schedule overlaps a closure window."""
    return trip_end >= closure_start - tolerance_sec and trip_start <= closure_end + tolerance_sec


def passage_in_window(
    passage_sec: float,
    closure_start: int,
    closure_end: int,
    tolerance_sec: float,
) -> bool:
    """Test whether estimated passage occurs during the closure window."""
    return (
        passage_sec >= closure_start - tolerance_sec and passage_sec <= closure_end + tolerance_sec
    )


def screen_trips(
    crossings: pd.DataFrame,
    active_trips: pd.DataFrame,
    bounds: pd.DataFrame,
    windows: Dict[str, ClosureWindow],
    projection_cache: Dict[str, pd.DataFrame],
    projection_issues: Dict[str, str],
) -> pd.DataFrame:
    """Screen active trips against closure crossings and time windows."""
    if crossings.empty:
        return pd.DataFrame()

    trip_columns = [
        column
        for column in (
            "trip_id",
            "route_id",
            "route_short_name",
            "route_long_name",
            "service_id",
            "direction_id",
            "shape_id",
            "trip_headsign",
            "block_id",
        )
        if column in active_trips.columns
    ]
    trip_info = active_trips[trip_columns].merge(
        bounds, on="trip_id", how="left", validate="one_to_one"
    )
    exposure = crossings.merge(trip_info, on="shape_id", how="inner")
    if exposure.empty:
        return exposure

    tolerance_sec = TIME_WINDOW_TOLERANCE_MIN * 60.0
    rows: List[Dict[str, object]] = []

    for _, row in exposure.iterrows():
        closure_id = row["closure_id"]
        window = windows[closure_id]
        trip_id = row["trip_id"]
        trip_start = row.get("trip_start_sec")
        trip_end = row.get("trip_end_sec")

        if pd.isna(trip_start) or pd.isna(trip_end):
            trip_overlap = False
        else:
            trip_overlap = windows_overlap(
                float(trip_start),
                float(trip_end),
                window.start_sec,
                window.end_sec,
                tolerance_sec,
            )

        passage_sec: Optional[float] = None
        method = "trip_schedule_overlap"
        passage_issue = projection_issues.get(trip_id, "")

        if USE_ESTIMATED_PASSAGE_TIME and trip_id in projection_cache:
            passage_sec = interpolate_passage_time(
                projection_cache[trip_id], float(row["shape_position"])
            )
            if passage_sec is not None:
                exposed = passage_in_window(
                    passage_sec,
                    window.start_sec,
                    window.end_sec,
                    tolerance_sec,
                )
                method = "estimated_scheduled_passage"
                passage_issue = ""
            else:
                exposed = trip_overlap
                method = "trip_schedule_overlap_fallback"
                passage_issue = "crossing_not_bracketed_by_scheduled_stops"
        else:
            exposed = trip_overlap
            if USE_ESTIMATED_PASSAGE_TIME:
                method = "trip_schedule_overlap_fallback"

        output = row.to_dict()
        output.update(
            {
                "service_date": SERVICE_DATE.isoformat(),
                "closure_start_sec": window.start_sec,
                "closure_end_sec": window.end_sec,
                "closure_start_time": seconds_to_gtfs_time(window.start_sec),
                "closure_end_time": seconds_to_gtfs_time(window.end_sec),
                "trip_start_time": seconds_to_gtfs_time(trip_start),
                "trip_end_time": seconds_to_gtfs_time(trip_end),
                "estimated_passage_sec": passage_sec,
                "estimated_passage_time": seconds_to_gtfs_time(passage_sec),
                "trip_overlaps_closure_window": bool(trip_overlap),
                "detour_exposed": bool(exposed),
                "exposure_method": method,
                "passage_estimation_issue": passage_issue,
            }
        )
        rows.append(output)

    return pd.DataFrame(rows)


# =============================================================================
# STOP AND RIDERSHIP EXPOSURE
# =============================================================================


def closure_near_stops(
    closures: gpd.GeoDataFrame,
    stop_gdf: gpd.GeoDataFrame,
    projected_crs: object,
) -> gpd.GeoDataFrame:
    """Return stops physically near each closure."""
    impact_units = feet_to_crs_units(STOP_IMPACT_BUFFER_FT, projected_crs)
    rows: List[Dict[str, object]] = []

    for _, closure in closures.iterrows():
        zone = closure.geometry.buffer(impact_units)
        nearby = stop_gdf[stop_gdf.intersects(zone)]
        for _, stop in nearby.iterrows():
            row = stop.drop(labels=["geometry"]).to_dict()
            row["closure_id"] = closure["closure_id"]
            row["distance_to_closure"] = float(stop.geometry.distance(closure.geometry))
            row["geometry"] = stop.geometry
            rows.append(row)

    if not rows:
        return gpd.GeoDataFrame(
            columns=["closure_id", "geometry"], geometry="geometry", crs=projected_crs
        )
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=projected_crs)


def stops_on_affected_trips(
    affected_trips: pd.DataFrame,
    active_stop_times: pd.DataFrame,
    stops: pd.DataFrame,
) -> pd.DataFrame:
    """List scheduled stops served by closure-exposed trips."""
    if affected_trips.empty:
        return pd.DataFrame()
    keys = affected_trips[["closure_id", "trip_id"]].drop_duplicates()
    visits = keys.merge(active_stop_times, on="trip_id", how="left")
    stop_cols = [
        column for column in ("stop_id", "stop_code", "stop_name") if column in stops.columns
    ]
    visits = visits.merge(
        stops[stop_cols].drop_duplicates("stop_id"),
        on="stop_id",
        how="left",
        validate="many_to_one",
    )
    return visits


def add_ridership_to_near_stops(near_stops: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Optionally join generic stop-level ridership fields."""
    if RIDERSHIP_CSV is None or near_stops.empty:
        return near_stops
    ridership = pd.read_csv(RIDERSHIP_CSV)
    if RIDERSHIP_INPUT_STOP_FIELD not in ridership.columns:
        raise ValueError("Ridership input missing {}".format(RIDERSHIP_INPUT_STOP_FIELD))
    if RIDERSHIP_GTFS_STOP_FIELD not in near_stops.columns:
        raise ValueError(
            "GTFS stops missing configured join field {}".format(RIDERSHIP_GTFS_STOP_FIELD)
        )

    ridership = ridership.copy()
    ridership["_join_stop"] = ridership[RIDERSHIP_INPUT_STOP_FIELD].map(normalize_id)
    for field in RIDERSHIP_VALUE_FIELDS:
        if field not in ridership.columns:
            raise ValueError("Ridership input missing {}".format(field))
        ridership[field] = pd.to_numeric(ridership[field], errors="coerce").fillna(0.0)

    aggregated = ridership.groupby("_join_stop", as_index=False)[list(RIDERSHIP_VALUE_FIELDS)].sum()
    result = near_stops.copy()
    result["_join_stop"] = result[RIDERSHIP_GTFS_STOP_FIELD].map(normalize_id)
    result = result.merge(aggregated, on="_join_stop", how="left")
    result = result.drop(columns=["_join_stop"])
    for field in RIDERSHIP_VALUE_FIELDS:
        result[field] = result[field].fillna(0.0)
    return result


# =============================================================================
# SUMMARIES / OUTPUTS
# =============================================================================


def collapse_trip_exposure(exposure_detail: pd.DataFrame) -> pd.DataFrame:
    """Collapse crossing-level results to one row per closure/trip."""
    if exposure_detail.empty:
        return exposure_detail.copy()
    exposed = exposure_detail[exposure_detail["detour_exposed"]].copy()
    if exposed.empty:
        return exposed

    identity = [
        column
        for column in (
            "closure_id",
            "service_date",
            "trip_id",
            "route_id",
            "route_short_name",
            "route_long_name",
            "direction_id",
            "shape_id",
            "trip_headsign",
            "block_id",
            "trip_start_time",
            "trip_end_time",
            "closure_start_time",
            "closure_end_time",
        )
        if column in exposed.columns
    ]

    def combine_methods(series: pd.Series) -> str:
        return ";".join(sorted(set(series.dropna().astype(str))))

    collapsed = exposed.groupby(identity, dropna=False, as_index=False).agg(
        crossing_count=("crossing_index", "count"),
        estimated_passage_time=("estimated_passage_time", "min"),
        exposure_method=("exposure_method", combine_methods),
        passage_estimation_issue=("passage_estimation_issue", combine_methods),
    )
    collapsed["detour_exposed"] = True
    collapsed["recommended_default_action"] = "FLAG_ONLY"
    return collapsed


def build_route_summary(
    affected_trips: pd.DataFrame,
    active_trips: pd.DataFrame,
    near_stops: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """Summarize closure exposure by route."""
    if affected_trips.empty:
        return pd.DataFrame()

    route_keys = ["route_id"]
    for column in ("route_short_name", "route_long_name"):
        if column in affected_trips.columns:
            route_keys.append(column)

    active_route_counts = (
        active_trips.groupby(route_keys, dropna=False)["trip_id"]
        .nunique()
        .rename("active_trip_count")
        .reset_index()
    )
    affected = (
        affected_trips.groupby(["closure_id"] + route_keys, dropna=False)["trip_id"]
        .nunique()
        .rename("affected_trip_count")
        .reset_index()
    )
    summary = affected.merge(active_route_counts, on=route_keys, how="left")
    summary["affected_trip_pct"] = (
        summary["affected_trip_count"] / summary["active_trip_count"] * 100.0
    )

    if not near_stops.empty:
        # This is physical closure proximity, not route-specific service unless
        # the route-stop relation is separately joined. Keep it closure-level.
        nearby_counts = (
            near_stops.groupby("closure_id")["stop_id"]
            .nunique()
            .rename("closure_near_stop_count")
            .reset_index()
        )
        summary = summary.merge(nearby_counts, on="closure_id", how="left")
    else:
        summary["closure_near_stop_count"] = 0

    for field in RIDERSHIP_VALUE_FIELDS:
        if field in near_stops.columns:
            totals = (
                near_stops.groupby("closure_id")[field]
                .sum()
                .rename("closure_near_{}".format(field.lower()))
                .reset_index()
            )
            summary = summary.merge(totals, on="closure_id", how="left")
    return summary


def build_otp_flags(affected_trips: pd.DataFrame) -> pd.DataFrame:
    """Create a downstream-friendly trip flag table for OTP/runtime analysis."""
    if affected_trips.empty:
        return pd.DataFrame(
            columns=[
                "service_date",
                "trip_id",
                "closure_id",
                "detour_exposed",
                "recommended_default_action",
            ]
        )
    columns = [
        column
        for column in (
            "service_date",
            "trip_id",
            "route_id",
            "route_short_name",
            "direction_id",
            "closure_id",
            "closure_start_time",
            "closure_end_time",
            "estimated_passage_time",
            "exposure_method",
            "passage_estimation_issue",
            "detour_exposed",
            "recommended_default_action",
        )
        if column in affected_trips.columns
    ]
    flags = affected_trips[columns].copy()
    flags["otp_exclusion_recommended"] = False
    flags["note"] = (
        "Potential detour exposure only; retain by default and stratify/exclude "
        "only for a documented analysis purpose."
    )
    return flags


def write_csv(frame: pd.DataFrame, path: Path) -> None:
    """Write a clean CSV without an index."""
    frame.to_csv(path, index=False)
    logging.info("Wrote %s (%s rows)", path.name, len(frame))


def write_geopackage(
    closures: gpd.GeoDataFrame,
    closure_buffers: gpd.GeoDataFrame,
    shape_gdf: gpd.GeoDataFrame,
    crossing_gdf: gpd.GeoDataFrame,
    affected_trips: pd.DataFrame,
    near_stops: gpd.GeoDataFrame,
) -> None:
    """Write reviewable GIS layers to one GeoPackage."""
    if not WRITE_GPKG:
        return
    path = OUTPUT_DIR / OUTPUT_GPKG_NAME
    if path.exists():
        path.unlink()

    closures.to_file(path, layer="closures", driver="GPKG")
    closure_buffers.to_file(path, layer="closure_buffers", driver="GPKG")

    if not crossing_gdf.empty:
        crossing_gdf.to_file(path, layer="shape_crossings", driver="GPKG")

    if not affected_trips.empty:
        affected_pairs = affected_trips[["closure_id", "shape_id"]].drop_duplicates()
        affected_shapes = affected_pairs.merge(shape_gdf, on="shape_id", how="left")
        affected_shapes = gpd.GeoDataFrame(
            affected_shapes,
            geometry="geometry",
            crs=shape_gdf.crs,
        )
        affected_shapes.to_file(path, layer="affected_shapes", driver="GPKG")

    if not near_stops.empty:
        near_stops.to_file(path, layer="closure_near_stops", driver="GPKG")
    logging.info("Wrote %s", path.name)


def build_warning_table(
    general_warnings: Sequence[str],
    projection_issues: Dict[str, str],
    exposure_detail: pd.DataFrame,
    closures: gpd.GeoDataFrame,
    crossings: pd.DataFrame,
) -> pd.DataFrame:
    """Collect conceptual/data-quality warnings into one review table."""
    rows: List[Dict[str, object]] = []
    for message in general_warnings:
        rows.append({"warning_type": "general", "record_id": "", "message": message})

    for trip_id, issue in sorted(projection_issues.items()):
        rows.append(
            {
                "warning_type": "passage_time_fallback",
                "record_id": trip_id,
                "message": issue,
            }
        )

    crossing_closures = set(crossings["closure_id"]) if not crossings.empty else set()
    for closure_id in closures["closure_id"]:
        if closure_id not in crossing_closures:
            rows.append(
                {
                    "warning_type": "closure_no_gtfs_shape_intersection",
                    "record_id": closure_id,
                    "message": "No active GTFS shape intersected the buffered closure.",
                }
            )

    if not exposure_detail.empty:
        fallback_count = int(
            exposure_detail["exposure_method"].astype(str).str.contains("fallback").sum()
        )
        if fallback_count:
            rows.append(
                {
                    "warning_type": "summary",
                    "record_id": "",
                    "message": (
                        "{} crossing-trip records used coarse trip/window overlap "
                        "instead of estimated passage time.".format(fallback_count)
                    ),
                }
            )
    return pd.DataFrame(rows)


# =============================================================================
# MAIN WORKFLOW
# =============================================================================


def validate_config() -> None:
    """Fail early on obvious configuration problems."""
    if not GTFS_ZIP.exists():
        raise FileNotFoundError(GTFS_ZIP)
    if not CLOSURES_PATH.exists():
        raise FileNotFoundError(CLOSURES_PATH)
    if CLOSURE_BUFFER_FT < 0 or STOP_IMPACT_BUFFER_FT < 0:
        raise ValueError("Buffer distances must be nonnegative")
    if TIME_WINDOW_TOLERANCE_MIN < 0:
        raise ValueError("TIME_WINDOW_TOLERANCE_MIN must be nonnegative")
    if RIDERSHIP_CSV is not None and not RIDERSHIP_CSV.exists():
        raise FileNotFoundError(RIDERSHIP_CSV)


def main() -> int:
    """Run the end-to-end detour/road-closure screening workflow.

    Returns:
        Process exit code: 0 on success, 2 if GTFS_ZIP, CLOSURES_PATH or
        OUTPUT_DIR is still a placeholder path.
    """
    configure_logging()
    placeholders = [
        name
        for name, path in (
            ("GTFS_ZIP", GTFS_ZIP),
            ("CLOSURES_PATH", CLOSURES_PATH),
            ("OUTPUT_DIR", OUTPUT_DIR),
        )
        if str(path).replace("\\", "/").lower().startswith(("path/to/", "c:/path/to/"))
    ]
    if placeholders:
        logging.warning(
            "%s still set to placeholder values. Update the USER CONFIGURATION "
            "section before running.",
            ", ".join(placeholders),
        )
        return 2
    validate_config()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    logging.info("Service date: %s", SERVICE_DATE)
    closures, windows, projected_crs = load_closures()
    logging.info("Loaded %s closure feature(s)", len(closures))
    logging.info("Spatial CRS: %s", projected_crs)

    tables = load_gtfs()
    active_trips, general_warnings = filter_active_trips(tables)
    logging.info("Active explicit trips: %s", len(active_trips))

    active_stop_times = prepare_active_stop_times(tables["stop_times"], active_trips)
    bounds = trip_time_bounds(active_stop_times)
    active_trips = active_trips.merge(
        bounds[["trip_id"]], on="trip_id", how="inner", validate="one_to_one"
    )
    active_stop_times = active_stop_times[
        active_stop_times["trip_id"].isin(set(active_trips["trip_id"]))
    ].copy()

    shape_gdf = build_shape_gdf(
        tables["shapes"], active_trips["shape_id"].dropna().unique(), projected_crs
    )
    stop_gdf = build_stop_gdf(tables["stops"], projected_crs)

    crossings, crossing_gdf, closure_buffers = find_shape_closure_crossings(
        shape_gdf, closures, projected_crs
    )
    logging.info("Shape/closure crossings: %s", len(crossings))

    projection_cache, projection_issues = build_trip_stop_projection_cache(
        active_trips,
        active_stop_times,
        stop_gdf,
        shape_gdf,
    )

    exposure_detail = screen_trips(
        crossings,
        active_trips,
        bounds,
        windows,
        projection_cache,
        projection_issues,
    )
    affected_trips = collapse_trip_exposure(exposure_detail)
    logging.info("Affected trip/closure pairs: %s", len(affected_trips))

    near_stops = closure_near_stops(closures, stop_gdf, projected_crs)
    near_stops = add_ridership_to_near_stops(near_stops)
    trip_stops = stops_on_affected_trips(
        affected_trips,
        active_stop_times,
        tables["stops"],
    )

    route_summary = build_route_summary(affected_trips, active_trips, near_stops)
    otp_flags = build_otp_flags(affected_trips)
    warnings = build_warning_table(
        general_warnings,
        projection_issues,
        exposure_detail,
        closures,
        crossings,
    )

    write_csv(exposure_detail, OUTPUT_DIR / "closure_crossing_trip_detail.csv")
    write_csv(affected_trips, OUTPUT_DIR / "affected_trips.csv")
    write_csv(route_summary, OUTPUT_DIR / "affected_routes.csv")
    write_csv(trip_stops, OUTPUT_DIR / "stops_on_affected_trips.csv")
    write_csv(otp_flags, OUTPUT_DIR / "otp_detour_flags.csv")
    write_csv(warnings, OUTPUT_DIR / "screening_warnings.csv")

    if not near_stops.empty:
        near_csv = pd.DataFrame(near_stops.drop(columns="geometry"))
    else:
        near_csv = pd.DataFrame(near_stops)
    write_csv(near_csv, OUTPUT_DIR / "closure_near_stops.csv")

    write_geopackage(
        closures,
        closure_buffers,
        shape_gdf,
        crossing_gdf,
        affected_trips,
        near_stops,
    )

    logging.info("Done. Outputs: %s", OUTPUT_DIR)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
