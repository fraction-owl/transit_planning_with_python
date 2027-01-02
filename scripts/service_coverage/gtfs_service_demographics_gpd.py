"""Perform spatial analysis on GTFS transit data and demographic shapefiles.

Generates a transit *service area* and estimates the population, household, and
employment characteristics that fall within it. The script offers two independent choices:

* **Analysis mode** — how results are grouped: ``"network"`` (one combined surface),
  ``"route"`` (one surface per route), or ``"stop"`` (one surface per stop).
* **Service-area method** — how each catchment polygon is built:
    - ``"stop_buffer"``: a fixed-radius buffer around each transit stop, with an
      optional wider drive-access buffer for express origin (park-and-ride) stops.
    - ``"route_buffer"``: a fixed-radius buffer around the GTFS ``shapes.txt`` lines.
    - ``"isochrone"``: a walkshed around each stop: the pedestrian-network segments
      reachable within the walk-time budget, buffered by ``ISOCHRONE_EDGE_BUFFER_FT``.

In ``"route"`` mode each route is labeled by ``service_type`` (``"express"``/``"local"``)
and ``express_direction`` (``"unidirectional"``/``"bidirectional"``/``""``). Under the
``"stop_buffer"`` method, express routes get *access-mode accounting*: population is
drive-scaled at the park-and-ride origin stops and walk-scaled elsewhere, while
employment is always walk-scaled. Unidirectional (commuter) routes also drop origin
employment and destination population, each of which can be zeroed independently; see
the express settings in the CONFIGURATION block.

Trips are limited to the service day(s) in ``SERVICE_IDS_TO_INCLUDE`` (GTFS
``service_id``; default ``"4"``). Each run logs ``calendar.txt`` in full, warns while the
default is unchanged, and stops with exit code 2 if a listed service_id has no trips.

Stops, route shapes, and demographics are all built in one projected CRS
(``CRS_EPSG_CODE``, default NAD83 / Maryland in US survey feet) of any linear unit;
distances and acreage are converted with the CRS's own unit. A CRS that is not projected
is rejected, and one that distorts distances by more than 2% at the feed's location
(e.g. World Mercator away from the equator) triggers a warning.

Original areas (``area_ac_og``) are measured once from the full projected polygons; any
the input carries are replaced. The run stops (exit code 1), rather than report a silent
zero or an inflated total, on a bad count, original area, or covered fraction, or on
invalid or coverage-losing buffers. A catchment with no demographic polygons is reported.

Inputs:
    - GTFS folder containing: trips.txt, stop_times.txt, routes.txt,
      stops.txt, calendar.txt (and shapes.txt for the ``route_buffer`` method).
    - Demographic shapefile with fields to estimate.
    - A pedestrian centerline shapefile (only for the ``isochrone`` method).
    - Configurable filter lists, buffer, and isochrone settings in the script.

Outputs:
    - Shapefiles (.shp) and Excel summaries (.xlsx) for each analysis unit.
      In stop mode, use ``--stop-output csv`` for one totals CSV instead, then
      ``--stop-output resume-csv`` with the same inputs and settings after interruption.
    - Optional matplotlib plots for visual inspection.
    - Optional ``express_origin_candidates.csv`` advisory when express routes are
      set: stops ranked by nearby jobs, flagging the job-poor ones as likely
      express origins for review (it never changes any buffer).
    - A ``_runlog.txt`` sidecar with the verbatim CONFIGURATION block,
      the resolved settings (including the fields allocated
      or unavailable), and SHA-256 fingerprints of the inputs.

Typical usage:
    Set paths in CONFIGURATION or pass matching CLI flags. Use one output folder per run.
"""

import argparse
import csv
import hashlib
import heapq
import json
import logging
import os
import re
import sys
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any, BinaryIO, Final, List, NamedTuple, Optional, Tuple

import geopandas as gpd
import matplotlib.pyplot as plt
import networkx as nx
import numpy as np
import pandas as pd
import shapely
from pyproj import CRS, Proj
from shapely import STRtree
from shapely.geometry import LineString, Point
from shapely.ops import substring, unary_union

# Path to this script's own source. Undefined in a Jupyter kernel (no __file__),
# so fall back to None; the run log handles a missing source gracefully.
try:
    SELF_PATH: Optional[Path] = Path(__file__).resolve()
except NameError:
    SELF_PATH = None

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Select analysis mode: "network", "route", or "stop"
ANALYSIS_MODE = "network"  # Options: "network", "route", "stop"

# Stop mode only. "individual" keeps the usual GIS, Excel and plot outputs.
# "csv" starts fresh, recording each stop in a .progress file. "resume-csv"
# verifies that file and rebuilds the CSV, skipping completed calculations.
# Use one writer per output folder. Keep the .progress file for a restart.
STOP_OUTPUT = "individual"
STOP_CSV_FILENAME = "stop_demographics.csv"  # A .csv basename inside OUTPUT_DIRECTORY

# Select how the service-area polygon is built around the transit it serves:
#   "stop_buffer"  → fixed-radius buffer around each stop (uses BUFFER_DISTANCE,
#                    plus the wider express-origin buffer for the stops listed
#                    in the express-origin settings below).
#   "route_buffer" → fixed-radius buffer around the route-line geometry from
#                    shapes.txt (uses BUFFER_DISTANCE). Falls back to
#                    "stop_buffer" when route geometry is unavailable.
#   "isochrone"    → walk-time isochrone around each stop: the pedestrian-network
#                    segments reachable in the time budget, buffered (uses the
#                    ISOCHRONE_* settings below).
SERVICE_AREA_METHOD = "stop_buffer"  # Options: "stop_buffer", "route_buffer", "isochrone"

# Paths
GTFS_PATH = r"Path\To\GTFS_data_folder"  # GTFS feed folder or .zip
# A .zip holding the shapefile also works.
DEMOGRAPHICS_SHP_PATH = r"Path\To\census_blocks.shp"
OUTPUT_DIRECTORY = r"Path\To\Output"

# Pedestrian centerline (sidewalk/road) shapefile — only used when
# SERVICE_AREA_METHOD == "isochrone". Lines should be routable (split at
# intersections) for best results.
# A .zip holding the shapefile also works.
PEDESTRIAN_NETWORK_PATH = r"Path\To\centerlines.shp"

# Service day(s) to analyze, by GTFS service_id. The default "4" is the typical weekday
# service_id in the source agency's GTFS; other feeds use other ids. Each run logs
# calendar.txt so you can check or pick, warns while this is still the default, and
# stops (exit code 2) if a listed service_id has no trips. For Saturday or Sunday,
# rerun with that day's service_id(s) and another OUTPUT_DIRECTORY (output file names
# are fixed). Set [] to use every trip (all days combined).
SERVICE_IDS_TO_INCLUDE: Final[list[str]] = ["4"]

# Route filters:
# 1) ROUTES_TO_INCLUDE: If non-empty, only these routes are considered.
# 2) ROUTES_TO_EXCLUDE: If non-empty, these routes are removed.
# If both are empty, all routes in routes.txt are used.
ROUTES_TO_INCLUDE: list[str] = []  # empty = all routes; set e.g. ["101", "202"] for a subset
ROUTES_TO_EXCLUDE: list[str] = []  # e.g. [] for no exclude filter

# Express routes:
# Express/commuter routes whose service areas are unreliable under the standard
# walk-buffer methods (a long highway corridor served by only a few stops). In
# "route" mode each output row gets a ``service_type`` column of "express" or
# "local" (so the downstream model can fit them separately) plus an
# ``express_direction`` column of "unidirectional", "bidirectional", or "".
#
# Express routes split into two service patterns. Each is matched against GTFS
# ``route_id`` and is the union of an inline list and an optional text file (one
# route_id per line, "#" starts a comment; set the file to None for inline only):
#
#   * UNIDIRECTIONAL (commuter) express — a directional home->work flow (AM
#     inbound, PM outbound). Its ridership market is population at the origin
#     (residential / park-and-ride end) plus employment at the destination
#     (job / CBD end), so in "route" mode with the "stop_buffer" method these get
#     *directional accounting*: population is summed from the origin catchment and
#     employment from the destination catchment, and the two cross-terms can be
#     zeroed (see the directional-accounting knobs below). Origin stops must be
#     listed in the express-origin settings so the two ends can be told apart;
#     a route with no origin stop falls back to symmetric accounting (warned).
EXPRESS_UNIDIRECTIONAL_ROUTE_IDS: list[str] = []
EXPRESS_UNIDIRECTIONAL_ROUTES_FILE: str | None = None
#
#   * BIDIRECTIONAL express — connects two mixed job/residential centers and
#     carries load both ways, so both ends contribute. It keeps both ends'
#     population and employment (the cross-term knobs are unidirectional-only),
#     but still uses access-mode buffering: population is drive-scaled at the
#     park-and-ride origins (wide buffer) and employment is walk-scaled at every
#     stop. (Counting jobs over a wide drive buffer would imply driving miles
#     from the bus to the desk — riders walk that last leg, so jobs stay walk.)
EXPRESS_BIDIRECTIONAL_ROUTE_IDS: list[str] = []
EXPRESS_BIDIRECTIONAL_ROUTES_FILE: str | None = None
#
# EXPRESS_ROUTE_IDS / EXPRESS_ROUTES_FILE is the original, direction-agnostic
# list. Routes listed here (and not in either list above) are still labeled
# "express" and get the wide origin buffer, but keep symmetric accounting — i.e.
# they behave like bidirectional express. Kept for backward compatibility.
EXPRESS_ROUTE_IDS: list[str] = []
EXPRESS_ROUTES_FILE: str | None = None

# Stop filters:
# 1) STOP_IDS_TO_INCLUDE: If non-empty, only these stops are considered (after route filter).
# 2) STOP_IDS_TO_EXCLUDE: If non-empty, these stops are removed (after route filter).
# If both are empty, all stops belonging to final routes are used.
STOP_IDS_TO_INCLUDE: list[
    str
] = []  # e.g. [] for no include filter or [1005, 1007] for include filter
STOP_IDS_TO_EXCLUDE: list[
    str
] = []  # e.g. [] for no include filter or [1010, 1011] for exclude filter

# Buffer distances in miles (used by the "stop_buffer" and "route_buffer" methods)
BUFFER_DISTANCE = 0.25  # Standard walk-access buffer (≈ a quarter-mile walkshed)
EXPRESS_ORIGIN_BUFFER_DISTANCE = 2.0  # Drive-access buffer for express origin stops

# Express origin stops:
# stop_ids that are *origin* stops on express/commuter routes — park-and-rides
# and similar boarding points people reach by car, not on foot. For an express
# route they mark the drive-access end: population near them is captured with the
# wide EXPRESS_ORIGIN_BUFFER_DISTANCE drive-shed (instead of the near-empty
# quarter-mile around a highway lot), while every other stop uses the walk
# BUFFER_DISTANCE for population. Employment is always counted on the walk buffer
# (riders walk from the bus to the job), at every stop including the origins.
# Listing a route's origins is also what lets the unidirectional split tell its
# two ends apart. (Applies to the "stop_buffer" method.) The set is the union of
# two sources, matched against GTFS ``stop_id``:
#   1) EXPRESS_ORIGIN_STOP_IDS: stop_id values listed inline.
#   2) EXPRESS_ORIGIN_STOPS_FILE: path to a text file with one stop_id per line
#      ("#" starts a comment). Set to None to use the inline list only.
# Tip: set the express route lists first; those routes' stops are the only
# candidates, and the advisory can suggest which of them are origins.
EXPRESS_ORIGIN_STOP_IDS: list[str] = []
EXPRESS_ORIGIN_STOPS_FILE: str | None = None

# Express origin advisory:
# When EXPRESS_ROUTE_IDS / file is set and the demographics layer carries a jobs
# field, score each express-route stop by the jobs within a walk buffer and flag
# the job-poor ones as *likely* origins (park-and-rides sit far from employment;
# downtown destinations do not). Results are written to
# express_origin_candidates.csv with a warning. Advisory only — it never changes
# any buffer; review the flagged stop_ids and copy the real origins into
# EXPRESS_ORIGIN_STOP_IDS yourself.
EXPRESS_ORIGIN_ADVISORY: bool = True
EXPRESS_ORIGIN_JOBS_FIELD: str = "tot_empl"  # demographics column holding job counts
# A stop is flagged when its nearby jobs fall below this fraction of the
# job-richest stop on the same route (a relative, per-route cutoff).
EXPRESS_ORIGIN_JOBS_SHARE_THRESHOLD: float = 0.2

# Directional accounting (UNIDIRECTIONAL express routes only):
# A commuter express is a one-way flow — riders board near home (the origin /
# park-and-ride end) and alight near work (the destination / CBD end) — so its
# market is population@origin + employment@destination. Those two "keystone"
# terms are always kept. The two *cross-terms* are mostly irrelevant (only the
# rare reverse / night-shift rider uses them) and can be zeroed independently:
#   * EXPRESS_ZERO_ORIGIN_EMPLOYMENT — drop the employment counted in the origin
#     stops' walk buffer (employment is always walk-scaled, never drive-scaled).
#     Park-and-rides sit far from jobs by construction, so this term is usually
#     negligible; leave True.
#   * EXPRESS_ZERO_DESTINATION_POPULATION — drop population counted in the
#     destination (CBD) catchment. Set False where the destination has real
#     housing inside the walk buffer (e.g. mixed-use cores like Tysons or
#     Bethesda) and you want those residents kept; True suits job-only downtowns
#     (e.g. a CBD or office park with little housing within a quarter mile).
# Applies only in "route" mode with the "stop_buffer" method; other methods fall
# back to symmetric accounting with a warning.
EXPRESS_ZERO_ORIGIN_EMPLOYMENT: bool = True
EXPRESS_ZERO_DESTINATION_POPULATION: bool = True

# Which SYNTHETIC_FIELDS (below) are employment (job) counts. Employment is
# walk-scaled at every stop; every other synthetic field is treated as
# residence-based (population / households / residents), drive-scaled at the
# origin stops and walk-scaled elsewhere.
EXPRESS_EMPLOYMENT_FIELDS: list[str] = ["tot_empl", "low_wage", "mid_wage", "high_wage", "unk_wage"]

# Isochrone settings (only used when SERVICE_AREA_METHOD == "isochrone")
ISOCHRONE_WALK_TIME_MIN = 10.0  # Walk-time budget in minutes
WALK_SPEED_MPH = 3.0  # Assumed pedestrian walking speed
# The walkshed is the pedestrian-network segments reachable within the walk-time
# budget, buffered by ISOCHRONE_EDGE_BUFFER_FT feet to take in the land fronting
# them (roughly a lot depth). Larger values widen the walkshed along every street.
ISOCHRONE_EDGE_BUFFER_FT = 150.0
# Farthest (feet) a stop may sit from the pedestrian network. A stop with no
# network segment this close is skipped with a warning rather than snapped across
# a gap; the straight-line walk onto the network is charged against the budget.
ISOCHRONE_MAX_SNAP_FT = 300.0

# Optional FIPS filter (list of codes). Empty list = no filter.
FIPS_FILTER: list[str] = []  # Replace with FIPS code(s) for desired jurisdictions (e.g. "11001")

# Fields in the demographics shapefile to multiply by the area ratio. Each must be an
# additive block-level COUNT (never a percentage). The first group is block-native
# (decennial population/households, LEHD jobs); the second is tract-level estimates that
# uscensus_tiger_join_gpd disaggregates down to blocks (see TRACT_COUNT_DISAGG there), so
# they are area-weightable too. A field absent from the layer is reported once and
# skipped, so this list can stay ambitious even when an input table was not supplied.
SYNTHETIC_FIELDS = [
    "total_pop",
    "total_hh",
    "tot_empl",
    "low_wage",
    "mid_wage",
    "high_wage",
    "unk_wage",  # supplemental job sites patched in by uscensus_tiger_join_gpd
    "low_income",  # households under the low-income bands
    "minority",  # non-white-alone residents
    "lep",  # limited-English-proficiency residents
    "lo_veh_hh",  # households with 0-1 vehicles
    "youth",  # residents age 15-21
    "elderly",  # residents age 65+
    # Commuting (ACS S0801) worker counts, disaggregated to blocks by
    # uscensus_tiger_join_gpd. All additive, so they area-weight cleanly. A catchment
    # transit share is cmt_trnst / cmt_wrkrs; mean travel time is cmt_pmin / cmt_timed
    # (the Census mean excludes people who work from home).
    "cmt_wrkrs",  # workers 16+
    "cmt_trnst",  # commute by public transit
    "cmt_drove",  # drove alone
    "cmt_carpl",  # carpooled
    "cmt_wfh",  # worked from home
    "cmt_pmin",  # commuter-minutes, excluding work-from-home
    "cmt_timed",  # commuters behind cmt_pmin (mean travel time = cmt_pmin / cmt_timed)
]

# EPSG code of the projected CRS used for buffers and areas. Any linear unit works:
# distances are converted with the CRS's own unit. Default: NAD83 / Maryland (ftUS),
# the state plane zone Washington, DC uses. Replace with one for your study area.
CRS_EPSG_CODE = 2248

# GTFS files always required
REQUIRED_GTFS_FILES = [
    "trips.txt",
    "stop_times.txt",
    "routes.txt",
    "stops.txt",
    "calendar.txt",
]

# Additional GTFS file required only for the "route_buffer" service-area method.
# Loaded opportunistically; if absent the method falls back to "stop_buffer".
ROUTE_GEOMETRY_GTFS_FILE = "shapes.txt"

# Conversion factors to metres; each CRS's own unit is then derived from pyproj.
METERS_PER_MILE: Final[float] = 1609.344
METERS_PER_FOOT: Final[float] = 0.3048
SQ_METERS_PER_ACRE: Final[float] = 4046.86

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write aborts the script so the analyst is never
# left with outputs that lack a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# In a Jupyter kernel __file__ is undefined, so the run log cannot read this
# script's own source to capture the config block verbatim. Optionally point
# this at the .py on disk to restore verbatim capture. If left empty, the run
# log falls back to a snapshot of the live config values instead.
SOURCE_FILE_OVERRIDE: str = r""

# Shipped default for SERVICE_IDS_TO_INCLUDE, so an unedited value can be flagged.
_DEFAULT_SERVICE_IDS: Final[list[str]] = ["4"]

# === END CONFIG ===

# =============================================================================
# FUNCTIONS
# =============================================================================

# -----------------------------------------------------------------------------
# CRS CHECKS
# -----------------------------------------------------------------------------

# Largest ground-to-map distance scale error tolerated before warning (0.02 = 2%).
# World Mercator (EPSG:3395) stretches distances by ~28% at 39°N, so a "0.25-mile"
# buffer there spans only ~0.19 miles on the ground.
MAX_CRS_SCALE_ERROR: Final[float] = 0.02


def validate_projected_crs(crs_epsg_code: int) -> CRS:
    """Return the CRS for *crs_epsg_code*, rejecting any that is not projected.

    Buffer radii, the isochrone walk distance, and acreage are converted with the
    CRS's own linear unit (see :func:`crs_metres_per_unit`), so feet and metres both
    work; a geographic CRS (degrees) cannot be used for either.

    Args:
        crs_epsg_code: EPSG code of the analysis CRS.

    Returns:
        The parsed :class:`pyproj.CRS`.

    Raises:
        ValueError: If the CRS is not projected or has no linear axis unit.
    """
    crs = CRS.from_epsg(crs_epsg_code)
    if not crs.is_projected or not crs.axis_info:
        raise ValueError(
            f"CRS_EPSG_CODE EPSG:{crs_epsg_code} ({crs.name}) is not a projected CRS; "
            "buffers and areas need one (e.g. a state plane zone or a UTM zone)."
        )
    logging.info(
        "Analysis CRS: EPSG:%s (%s), linear unit '%s'.",
        crs_epsg_code,
        crs.name,
        crs.axis_info[0].unit_name,
    )
    return crs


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


def crs_units_per_mile(crs: Any) -> float:
    """Return how many linear units of *crs* make one mile."""
    return METERS_PER_MILE / crs_metres_per_unit(crs)


def crs_acres_per_square_unit(crs: Any) -> float:
    """Return the acreage of one square linear unit of *crs*."""
    return crs_metres_per_unit(crs) ** 2 / SQ_METERS_PER_ACRE


def warn_if_distorted_crs(
    crs: CRS, lon: float, lat: float, *, tolerance: float = MAX_CRS_SCALE_ERROR
) -> float:
    """Warn when *crs* noticeably distorts distances at (*lon*, *lat*).

    Args:
        crs: Analysis CRS (projected).
        lon: Longitude (WGS 84) of a representative study-area point.
        lat: Latitude (WGS 84) of the same point.
        tolerance: Largest relative scale error accepted silently.

    Returns:
        The worst relative scale error of *crs* at that point (0.0 = true scale).
    """
    factors = Proj(crs).get_factors(lon, lat)
    worst = max(abs(factors.tissot_semimajor - 1.0), abs(factors.tissot_semiminor - 1.0))
    if worst > tolerance:
        logging.warning(
            "%s distorts distances by up to %.1f%% (areas by %.1f%%) at the study area "
            "(lat %.3f, lon %.3f), so buffer radii and walk distances measured in it are off "
            "by that much on the ground. Set CRS_EPSG_CODE / --crs-epsg to a local projected "
            "CRS (e.g. a state plane zone or a UTM zone).",
            crs.name,
            worst * 100.0,
            abs(factors.areal_scale - 1.0) * 100.0,
            lat,
            lon,
        )
    return worst


# -----------------------------------------------------------------------------
# SERVICE-DAY SELECTION
#
# Copied verbatim from utils/calendar_helpers.py (the canonical versions) so this
# script stays self-contained. Keep the copies in sync when updating either.
# -----------------------------------------------------------------------------


class ServiceSelectionError(ValueError):
    """A requested GTFS service_id is not used by any trip in the feed.

    A configuration problem rather than a crash: callers report it without a
    traceback and exit with code 2.
    """


def log_service_calendar(calendar_df: Optional[pd.DataFrame]) -> None:
    """Log calendar.txt in full, so the user can see which service_id runs on which days.

    calendar.txt is usually a handful of rows; printing it lets the user check or
    pick the service_id(s) to analyze without opening the feed.

    Args:
        calendar_df: Parsed ``calendar.txt``, or ``None`` when the feed has none.
    """
    if calendar_df is None or calendar_df.empty:
        logging.info("calendar.txt is absent or empty; see trips.txt for the feed's service_ids.")
        return
    logging.info(
        "calendar.txt (%d service_id row(s)):\n%s",
        len(calendar_df),
        calendar_df.to_string(index=False),
    )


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


def get_included_stops(
    stops_df: pd.DataFrame,
    stop_ids_to_include: list[str],
    stop_ids_to_exclude: list[str],
) -> pd.DataFrame:
    """Determine which stops to keep by applying inclusion/exclusion lists.

    Args:
        stops_df: DataFrame from stops.txt (or an already merged subset).
        stop_ids_to_include: Stop IDs to include. If non-empty, only these remain.
        stop_ids_to_exclude: Stop IDs to exclude. If non-empty, these are removed.

    Returns:
        DataFrame containing only the final included stops.
    """
    filtered = stops_df.copy()

    filtered["stop_id"] = filtered["stop_id"].astype(str)
    include = [str(s) for s in stop_ids_to_include]
    exclude = [str(s) for s in stop_ids_to_exclude]

    if include:
        filtered = filtered[filtered["stop_id"].isin(include)]

    if exclude:
        filtered = filtered[~filtered["stop_id"].isin(exclude)]

    logging.info(
        "Including %d stops after applying stop include/exclude lists.",
        len(filtered),
    )
    return filtered


def get_included_routes(
    routes_df: pd.DataFrame,
    routes_to_include: list[str],
    routes_to_exclude: list[str],
) -> pd.DataFrame:
    """Filter routes by route_short_name include/exclude lists."""
    filtered = routes_df.copy()

    if "route_short_name" not in filtered.columns:
        raise KeyError("routes_df is missing required column: 'route_short_name'")

    filtered["route_short_name"] = filtered["route_short_name"].astype(str)
    include = [str(r) for r in routes_to_include]
    exclude = [str(r) for r in routes_to_exclude]

    if include:
        filtered = filtered[filtered["route_short_name"].isin(include)]

    if exclude:
        filtered = filtered[~filtered["route_short_name"].isin(exclude)]

    logging.info("Including %d routes after route include/exclude lists.", len(filtered))
    return filtered


def pick_buffer_distance(
    stop_id: str, normal_buffer: float, large_buffer: float, large_buffer_ids: list[str]
) -> float:
    """Determine the buffer distance for a given stop_id.

    :param stop_id: The stop_id to check.
    :param normal_buffer: The standard buffer distance in miles.
    :param large_buffer: The larger buffer distance in miles.
    :param large_buffer_ids: List of stop_ids that require the larger buffer.
    :return: Buffer distance in miles.
    """
    # Convert as needed to match what large_buffer_ids contain
    # for consistent comparison
    str_stop_id = str(stop_id)
    large_buffer_str_ids = [str(s) for s in large_buffer_ids]

    if str_stop_id in large_buffer_str_ids:
        return large_buffer
    else:
        return normal_buffer


# -----------------------------------------------------------------------------
# PEDESTRIAN NETWORK HELPERS
#
# The two functions below are copied verbatim from utils/network_helpers.py so
# this script stays self-contained (see utils/run_log.py for the same
# convention). The canonical versions live in utils/network_helpers.py — keep
# these copies in sync when updating either. Only the walking-network builder
# is reproduced; the isochrone method walks this graph from each stop.
# -----------------------------------------------------------------------------

FT_PER_MILE: float = 5_280.0
SECONDS_PER_HOUR: float = 3_600.0
DEFAULT_WALK_SPEED_MPH: float = 3.0
DEFAULT_WALK_SPEED_FT_PER_S: float = DEFAULT_WALK_SPEED_MPH * FT_PER_MILE / SECONDS_PER_HOUR
DEFAULT_NODE_GRID_FT: float = 5.0

NodeKey = Tuple[float, float]  # quantized (x, y)
EdgeID = int


def quantize_node(x: float, y: float, step: float = DEFAULT_NODE_GRID_FT) -> NodeKey:
    """Snap an ``(x, y)`` coordinate to a square grid of size ``step``.

    Args:
        x: X coordinate in the layer's CRS units.
        y: Y coordinate in the layer's CRS units.
        step: Grid size used to merge near-coincident endpoints into a shared
            node. Expressed in the same linear units as the coordinates.

    Returns:
        The grid-snapped ``(x, y)`` tuple, suitable as a hashable node key.
    """
    return (round(float(x) / step) * step, round(float(y) / step) * step)


def build_pedestrian_time_network(
    centerlines: gpd.GeoDataFrame,
    *,
    walk_speed: float = DEFAULT_WALK_SPEED_FT_PER_S,
    node_grid: float = DEFAULT_NODE_GRID_FT,
) -> tuple[nx.MultiGraph, dict[EdgeID, Tuple[NodeKey, NodeKey]]]:
    """Build a walking travel-time graph from a centerline layer.

    Each input centerline is exploded into simple :class:`LineString` segments,
    and every segment becomes one undirected edge whose endpoints are snapped to
    a grid (see :func:`quantize_node`) so adjacent segments share nodes. Edges
    carry the segment ``geometry``, its ``length`` (CRS units), and ``time_s``,
    the walking time in seconds (``length / walk_speed``).

    Args:
        centerlines: Sidewalk or road centerlines in a projected CRS. The CRS
            must be set; a geographic CRS triggers a warning because lengths
            would be measured in degrees.
        walk_speed: Walking speed in the layer's linear CRS units **per second**
            (defaults to ~3 mph in feet, for a US-foot CRS). Must be positive.
        node_grid: Grid size for merging near-coincident endpoints, in the
            layer's linear CRS units.

    Returns:
        A tuple of:
            * the undirected :class:`networkx.MultiGraph`; each node has ``x``
              and ``y`` attributes, each edge has ``edge_id``, ``geometry``,
              ``length``, and ``time_s``.
            * a mapping of ``edge_id`` to its ``(u_node, v_node)`` endpoint keys,
              for callers that need to relate edges back to graph nodes.

    Raises:
        ValueError: If ``centerlines`` has no CRS or ``walk_speed`` is not
            positive.
    """
    if centerlines.crs is None:
        raise ValueError("centerlines has no CRS; cannot build a metric walking network.")
    if walk_speed <= 0:
        raise ValueError(f"walk_speed must be positive, got {walk_speed}.")
    if centerlines.crs.is_geographic:
        logging.warning(
            "centerlines CRS '%s' is geographic; segment lengths and travel "
            "times will be meaningless. Reproject to a projected CRS first.",
            centerlines.crs,
        )

    segments = centerlines.explode(index_parts=False, ignore_index=True)
    segments = segments[segments.geometry.notna()]
    segments = segments[segments.geom_type == "LineString"]

    graph = nx.MultiGraph()
    edge_endpoints: dict[EdgeID, Tuple[NodeKey, NodeKey]] = {}

    edge_id = 0
    for geom in segments.geometry.to_numpy():
        length = float(geom.length)
        if length == 0.0:
            continue

        x1, y1 = geom.coords[0]
        x2, y2 = geom.coords[-1]
        u = quantize_node(x1, y1, node_grid)
        v = quantize_node(x2, y2, node_grid)
        if u == v:
            continue  # degenerate loop after snapping

        for node, (xx, yy) in ((u, u), (v, v)):
            if node not in graph:
                graph.add_node(node, x=xx, y=yy)

        graph.add_edge(
            u,
            v,
            edge_id=edge_id,
            geometry=geom,
            length=length,
            time_s=length / walk_speed,
        )
        edge_endpoints[edge_id] = (u, v)
        edge_id += 1

    logging.info(
        "Built pedestrian time network: %d nodes, %d edges (walk_speed=%.3f units/s).",
        graph.number_of_nodes(),
        graph.number_of_edges(),
        walk_speed,
    )
    return graph, edge_endpoints


# -----------------------------------------------------------------------------
# VALIDATION: GENERATED GEOMETRY AND AREA-WEIGHTED ALLOCATION
#
# Every count is allocated as count * (clipped area / original area). These checks
# stop a run whose inputs or intermediate geometry would otherwise turn into a
# silent zero or an inflated total. Finding no demographic polygon inside a
# service area is reported, not rejected: a route can lie outside the supplied
# Census geography.
# -----------------------------------------------------------------------------


class AllocationInputError(ValueError):
    """An input to the area-weighted allocation cannot be trusted.

    Raised for a missing, non-finite, or non-positive original area; a demographic
    count that is missing, non-numeric, non-finite, or negative; a covered fraction
    materially outside [0, 1]; or a demographic polygon that cannot carry an area.
    """


class ServiceAreaGeometryError(ValueError):
    """Generated service-area geometry is invalid or lost coverage it should hold."""


#: Column holding each demographic polygon's ORIGINAL (unclipped) area in acres:
#: the denominator of every covered fraction.
ORIGINAL_AREA_FIELD: Final[str] = "area_ac_og"

#: ``attrs`` key marking a layer whose ORIGINAL_AREA_FIELD was measured by
#: :func:`prepare_source_areas`; the value is the WKT of the CRS it was measured in.
#: pandas carries ``attrs`` through clips, filters, and copies, so the verified
#: denominators travel with the rows; reading a layer from a file drops the mark.
_AREA_PREPARED_ATTR: Final[str] = "area_ac_og_prepared_crs"

#: Relative difference within which an input area_ac_og value counts as matching
#: the area measured from its polygon (used only to report replaced values).
_AREA_MATCH_RTOL: Final[float] = 1e-6

#: Farthest a covered fraction may fall outside [0, 1] and still be treated as
#: floating-point noise, and clamped. Overlay noise in GEOS is ~1e-12.
AREA_FRACTION_TOLERANCE: Final[float] = 1e-6

#: Largest share of a buffer's area the dissolved service area may leave uncovered
#: before the dissolve counts as having lost coverage.
COVERAGE_LOSS_TOLERANCE: Final[float] = 1e-6

#: shapely geometry type ids for Polygon and MultiPolygon.
_POLYGON_TYPE_IDS: Final[tuple[int, int]] = (3, 6)


def _row_list(labels: Sequence[Any], limit: int = 5) -> str:
    """Return up to *limit* row labels for an error message, noting how many more."""
    shown = ", ".join(str(label) for label in list(labels)[:limit])
    extra = len(labels) - limit
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def check_polygons(
    geoms: Any,
    *,
    what: str,
    labels: Optional[Sequence[Any]] = None,
    error: type[ValueError] = ServiceAreaGeometryError,
) -> None:
    """Raise *error* unless every geometry is a valid, non-empty (multi)polygon.

    Args:
        geoms: Geometries (a GeoSeries, array, or list).
        what: What the geometries are, for the error message.
        labels: Row labels for the message; defaults to positions.
        error: Exception type to raise.

    Raises:
        ValueError: *error*, naming the rows that are missing or empty, invalid
            (with the first GEOS reason), or not polygonal.
    """
    arr = np.asarray(geoms, dtype=object)
    names = list(range(len(arr))) if labels is None else list(labels)
    empty = shapely.is_missing(arr) | shapely.is_empty(arr)
    invalid = ~empty & ~shapely.is_valid(arr)
    not_polygonal = ~empty & ~np.isin(shapely.get_type_id(arr), _POLYGON_TYPE_IDS)
    problems = []
    for kind, mask in (
        ("missing or empty", empty),
        ("invalid", invalid),
        ("not polygonal", not_polygonal),
    ):
        if mask.any():
            rows = _row_list([names[i] for i in np.flatnonzero(mask)])
            problems.append(f"{int(mask.sum())} {kind} (rows {rows})")
    if problems:
        detail = ""
        if invalid.any():
            detail = f"; first invalidity: {shapely.is_valid_reason(arr[invalid][0])}"
        raise error(f"{what}: {'; '.join(problems)}{detail}.")


def check_buffers_cover_sources(
    buffers: Any,
    sources: Any,
    *,
    what: str,
    labels: Optional[Sequence[Any]] = None,
) -> None:
    """Check each buffer is a valid polygon that contains the feature it was built from.

    Args:
        buffers: Buffer polygons, position-aligned with *sources*.
        sources: The stop points or route lines that were buffered.
        what: What the buffers are, for the error message.
        labels: Row labels (e.g. stop_ids) for the message.

    Raises:
        ServiceAreaGeometryError: A buffer is missing, empty, invalid, not
            polygonal, or does not contain its source feature.
    """
    check_polygons(buffers, what=what, labels=labels)
    names = list(range(len(buffers))) if labels is None else list(labels)
    uncovered = ~shapely.covers(
        np.asarray(buffers, dtype=object), np.asarray(sources, dtype=object)
    )
    if uncovered.any():
        rows = _row_list([names[i] for i in np.flatnonzero(uncovered)])
        raise ServiceAreaGeometryError(
            f"{what}: {int(uncovered.sum())} buffer(s) do not contain the feature they were "
            f"built from (rows {rows})."
        )


def _uncovered_area(parts: np.ndarray, dissolved: Any) -> np.ndarray:
    """Return the area of each of *parts* that lies outside *dissolved*.

    A connected part can lie inside only one piece of the dissolved polygon, so each
    part is differenced against just the pieces it intersects rather than the whole
    service area, which keeps network-wide checks fast.
    """
    pieces = np.asarray(shapely.get_parts(dissolved), dtype=object)
    part_idx, piece_idx = STRtree(pieces).query(parts, predicate="intersects")
    lost = shapely.area(parts).astype(float)  # a part touching no piece is wholly lost
    hits_per_part = np.bincount(part_idx, minlength=len(parts))
    single = hits_per_part[part_idx] == 1
    if single.any():
        lost[part_idx[single]] = shapely.area(
            shapely.difference(parts[part_idx[single]], pieces[piece_idx[single]])
        )
    for i in np.flatnonzero(hits_per_part > 1):
        cover = shapely.union_all(pieces[piece_idx[part_idx == i]])
        lost[i] = shapely.area(shapely.difference(parts[i], cover))
    return lost


def check_dissolve_preserves_coverage(parts: Any, dissolved: Any, *, what: str) -> None:
    """Check the dissolved service area is a valid polygon covering every part.

    Args:
        parts: The polygons that were dissolved (already checked to be valid).
        dissolved: Their dissolved union.
        what: What was dissolved, for the error message.

    Raises:
        ServiceAreaGeometryError: The dissolved geometry is missing, empty,
            invalid, or not polygonal, or leaves more than
            ``COVERAGE_LOSS_TOLERANCE`` of any part's area uncovered.
    """
    check_polygons([dissolved], what=f"{what} (dissolved)")
    arr = np.asarray(parts, dtype=object)
    part_area = shapely.area(arr).astype(float)
    lost = _uncovered_area(arr, dissolved)
    share = np.divide(lost, part_area, out=np.zeros_like(lost), where=part_area > 0)
    bad = share > COVERAGE_LOSS_TOLERANCE
    if bad.any():
        raise ServiceAreaGeometryError(
            f"{what}: dissolving lost coverage: {int(bad.sum())} of {len(arr)} part(s) are not "
            f"fully inside the dissolved service area (largest uncovered share "
            f"{float(share.max()):.4%})."
        )


def prepare_source_areas(demographics_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Return a copy of the *unclipped* demographics layer with authoritative original areas.

    Call once per run, after the layer is projected into the analysis CRS and before
    any clip. Every ``area_ac_og`` is measured from the full source polygon in that
    CRS. A value the input already carries is replaced, never trusted: a layer can
    arrive with stale ones, such as a source that an earlier
    gtfs_service_demographics_arcpy run wrote partial areas into (blank outside that
    run's buffer, and measured in another CRS). The copy is marked so later clips
    keep these denominators instead of re-measuring clipped pieces.

    Args:
        demographics_gdf: Demographic polygons, unclipped, in a projected CRS.

    Returns:
        A copy with ``area_ac_og`` (acres) measured from its own geometry.

    Raises:
        AllocationInputError: The layer has no CRS, or a polygon is missing,
            empty, invalid, not polygonal, or has no area.
    """
    if demographics_gdf.crs is None:
        raise AllocationInputError("Demographics layer has no CRS; cannot measure original areas.")
    check_polygons(
        demographics_gdf.geometry,
        what=(
            "Demographics layer (repair it first, e.g. with shapely.make_valid or ArcGIS "
            "Repair Geometry)"
        ),
        labels=list(demographics_gdf.index),
        error=AllocationInputError,
    )
    prepared = demographics_gdf.copy()
    computed = prepared.geometry.area * crs_acres_per_square_unit(prepared.crs)
    no_area = ~(computed > 0)
    if no_area.any():
        raise AllocationInputError(
            f"Demographics layer: {int(no_area.sum())} polygon(s) have no area "
            f"(rows {_row_list(list(computed.index[no_area]))}); they cannot carry counts."
        )
    if ORIGINAL_AREA_FIELD in prepared.columns:
        existing = pd.to_numeric(prepared[ORIGINAL_AREA_FIELD], errors="coerce").to_numpy(float)
        stale = ~np.isclose(existing, computed.to_numpy(float), rtol=_AREA_MATCH_RTOL, atol=0.0)
        if stale.any():
            logging.warning(
                "The demographics input already carries '%s'; replaced %d of %d value(s) "
                "(%d blank) that did not match the area of their own polygon in the "
                "analysis CRS. Input areas are never trusted: an earlier "
                "gtfs_service_demographics_arcpy run, for one, writes partial areas into "
                "its source layer.",
                ORIGINAL_AREA_FIELD,
                int(stale.sum()),
                len(stale),
                int(np.isnan(existing).sum()),
            )
        else:
            logging.info(
                "The demographics input's '%s' values match their polygons; recomputed anyway.",
                ORIGINAL_AREA_FIELD,
            )
    prepared[ORIGINAL_AREA_FIELD] = computed
    prepared.attrs[_AREA_PREPARED_ATTR] = prepared.crs.to_wkt()
    return prepared


def validated_original_areas(frame: pd.DataFrame, *, what: str) -> pd.Series:
    """Return the original-area denominators, rejecting any that cannot divide.

    Args:
        frame: Rows carrying ``area_ac_og``.
        what: The analysis unit, for the error message.

    Returns:
        ``area_ac_og`` as floats.

    Raises:
        AllocationInputError: The column is absent, or a value is missing,
            non-finite, or not positive.
    """
    if ORIGINAL_AREA_FIELD not in frame.columns:
        raise AllocationInputError(f"{what}: no '{ORIGINAL_AREA_FIELD}' column to divide by.")
    area = pd.to_numeric(frame[ORIGINAL_AREA_FIELD], errors="coerce").astype(float)
    bad = ~np.isfinite(area.to_numpy()) | (area.to_numpy() <= 0)
    if bad.any():
        raise AllocationInputError(
            f"{what}: {int(bad.sum())} row(s) have a missing, non-finite, or non-positive "
            f"original area '{ORIGINAL_AREA_FIELD}' (rows {_row_list(list(area.index[bad]))}); "
            "their covered fractions cannot be computed."
        )
    return area


def _with_original_areas(demographics_gdf: gpd.GeoDataFrame, *, what: str) -> gpd.GeoDataFrame:
    """Return *demographics_gdf* carrying verified original areas.

    A layer marked by :func:`prepare_source_areas`, or clipped or filtered from one,
    keeps its areas: they are full-polygon denominators and must not be re-measured
    from clipped pieces. They are still checked to be usable and to have been
    measured in the layer's current CRS. Any other layer is taken to be the
    unclipped source and prepared here, replacing an ``area_ac_og`` it carries.
    """
    marked_crs = demographics_gdf.attrs.get(_AREA_PREPARED_ATTR)
    if marked_crs is None:
        return prepare_source_areas(demographics_gdf)
    if demographics_gdf.crs is None or CRS.from_wkt(marked_crs) != demographics_gdf.crs:
        raise AllocationInputError(
            f"{what}: original areas were measured in a different CRS from the one the "
            "layer is now in. Project the unclipped layer first, then call "
            "prepare_source_areas."
        )
    validated_original_areas(demographics_gdf, what=what)
    return demographics_gdf


def validated_counts(frame: pd.DataFrame, field: str, *, what: str) -> pd.Series:
    """Return demographic count *field* as floats, rejecting values that are not counts.

    A field missing from the layer altogether is an unavailable dataset and is
    handled by the caller; a field that is present must hold a usable count on
    every row it is allocated from.

    Args:
        frame: Rows to allocate from.
        field: A column of *frame* holding an additive count.
        what: The analysis unit, for the error message.

    Returns:
        The counts as floats.

    Raises:
        AllocationInputError: A value is missing or blank, non-numeric,
            non-finite, or negative.
    """
    raw = frame[field]
    numeric = pd.to_numeric(raw, errors="coerce").astype(float)
    values = numeric.to_numpy()
    missing = raw.isna().to_numpy()
    if raw.dtype == object:
        missing |= raw.astype(str).str.strip().eq("").to_numpy()
    nonnumeric = ~missing & np.isnan(values)
    nonfinite = np.isinf(values)
    negative = np.isfinite(values) & (values < 0)
    problems = []
    for kind, mask in (
        ("missing or blank", missing),
        ("non-numeric", nonnumeric),
        ("non-finite", nonfinite),
        ("negative", negative),
    ):
        if mask.any():
            rows = _row_list(list(numeric.index[mask]))
            problems.append(f"{int(mask.sum())} {kind} (rows {rows})")
    if problems:
        raise AllocationInputError(
            f"{what}: demographic count '{field}' has {'; '.join(problems)}. Fix the input "
            "layer; if this dataset was deliberately not supplied, drop the column (or the "
            "field from SYNTHETIC_FIELDS) so it is reported as unavailable."
        )
    return numeric


def validated_fractions(fractions: pd.Series, *, what: str) -> pd.Series:
    """Return covered fractions clamped to [0, 1], rejecting material deviations.

    Only floating-point noise (within ``AREA_FRACTION_TOLERANCE``) is clamped; a
    larger excursion means the original area does not describe the polygon.

    Args:
        fractions: Covered area / original area, one per row.
        what: The analysis unit, for the error message.

    Returns:
        The fractions, clamped to [0, 1].

    Raises:
        AllocationInputError: A fraction is non-finite or materially outside [0, 1].
    """
    values = fractions.to_numpy(dtype=float)
    bad = (
        ~np.isfinite(values)
        | (values < -AREA_FRACTION_TOLERANCE)
        | (values > 1.0 + AREA_FRACTION_TOLERANCE)
    )
    if bad.any():
        worst = values[bad]
        raise AllocationInputError(
            f"{what}: {int(bad.sum())} covered fraction(s) fall outside [0, 1] "
            f"(range {np.nanmin(worst):.6g} to {np.nanmax(worst):.6g}; rows "
            f"{_row_list(list(fractions.index[bad]))}). The original areas do not describe "
            "these polygons."
        )
    return fractions.astype(float).clip(lower=0.0, upper=1.0)


def available_synthetic_fields(
    demographics_gdf: gpd.GeoDataFrame, synthetic_fields: Sequence[str]
) -> list[str]:
    """Return the *synthetic_fields* the layer carries, reporting the rest as unavailable.

    A field absent from the layer is a dataset that was not supplied (the census
    join adds a column only for the tables it was given). It is left out of every
    output rather than reported as a measured zero.

    Args:
        demographics_gdf: The demographics layer.
        synthetic_fields: Requested count fields.

    Returns:
        The requested fields present on the layer, in request order.

    Raises:
        AllocationInputError: None of the requested fields is present.
    """
    present = [f for f in synthetic_fields if f in demographics_gdf.columns]
    unavailable = [f for f in synthetic_fields if f not in demographics_gdf.columns]
    if not present:
        raise AllocationInputError(
            "The demographics layer has none of the requested count fields "
            f"({', '.join(synthetic_fields)}); nothing can be allocated."
        )
    if unavailable:
        logging.warning(
            "Not in the demographics layer, so unavailable (left out of every output, "
            "not reported as zero): %s",
            ", ".join(unavailable),
        )
    return present


def _report_no_intersection(what: str, *, loud: bool) -> None:
    """Log that no demographic polygon intersects a service area (not an error)."""
    logging.log(
        logging.WARNING if loud else logging.DEBUG,
        "%s: no demographic polygons intersect it, so its totals are zero. This is "
        "expected if it lies outside the supplied Census geography; otherwise check the "
        "buffer distance and that the demographics layer covers the service area.",
        what,
    )


# -----------------------------------------------------------------------------
# SERVICE-AREA GEOMETRY BUILDERS
# -----------------------------------------------------------------------------


def build_route_shapes_gdf(
    shapes_df: Optional[pd.DataFrame],
    trips: pd.DataFrame,
    final_routes_df: pd.DataFrame,
    crs: Any,
) -> gpd.GeoDataFrame:
    """Build dissolved route-line geometry, keyed by ``route_short_name``.

    Reconstructs a :class:`~shapely.geometry.LineString` for each ``shape_id``
    in *shapes_df*, attributes it to a route via *trips*/*final_routes_df*, and
    dissolves to one (multi)line per ``route_short_name`` in the projected CRS.

    Args:
        shapes_df: GTFS ``shapes.txt`` table, or ``None`` if unavailable.
        trips: GTFS ``trips`` table (must include ``route_id`` and ``shape_id``).
        final_routes_df: Already-filtered routes (``route_id``,
            ``route_short_name``).
        crs: Projected CRS to return geometry in (EPSG code or CRS object) —
            the analysis CRS, so route buffers line up with the demographics.

    Returns:
        A GeoDataFrame with columns ``route_short_name`` and ``geometry``.
        Empty (but validly typed) when route geometry cannot be derived.
    """
    empty = gpd.GeoDataFrame(
        {"route_short_name": pd.Series(dtype=str)},
        geometry=gpd.GeoSeries([], crs=crs),
    )

    needed = {"shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"}
    if shapes_df is None or shapes_df.empty:
        logging.warning("No shapes.txt data available; route geometry cannot be built.")
        return empty
    if not needed <= set(shapes_df.columns):
        logging.warning(
            "shapes.txt is missing required columns %s; route geometry unavailable.",
            sorted(needed - set(shapes_df.columns)),
        )
        return empty
    if "shape_id" not in trips.columns:
        logging.warning("trips.txt has no 'shape_id' column; route geometry unavailable.")
        return empty

    # Map each shape_id to a route_short_name through the filtered trips.
    trip_routes = trips.merge(final_routes_df[["route_id", "route_short_name"]], on="route_id")
    shape_to_route = (
        trip_routes.dropna(subset=["shape_id"])
        .drop_duplicates(subset=["shape_id"])[["shape_id", "route_short_name"]]
        .astype({"shape_id": str})
    )
    if shape_to_route.empty:
        logging.warning("No shape_id values map to the selected routes.")
        return empty

    pts = shapes_df.copy()
    pts["shape_id"] = pts["shape_id"].astype(str)
    for col in ("shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"):
        pts[col] = pd.to_numeric(pts[col], errors="coerce")
    pts = pts.dropna(subset=["shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"])
    pts = pts.sort_values(["shape_id", "shape_pt_sequence"])

    lines: list[dict[str, Any]] = []
    for shape_id, group in pts.groupby("shape_id", sort=False):
        if len(group) < 2:
            continue  # need at least two points for a line
        coords = list(zip(group["shape_pt_lon"], group["shape_pt_lat"]))
        lines.append({"shape_id": str(shape_id), "geometry": LineString(coords)})

    if not lines:
        logging.warning("No usable line geometry reconstructed from shapes.txt.")
        return empty

    shapes_gdf = gpd.GeoDataFrame(lines, geometry="geometry", crs="EPSG:4326").to_crs(crs)
    shapes_gdf = shapes_gdf.merge(shape_to_route, on="shape_id", how="inner")
    if shapes_gdf.empty:
        logging.warning("No route shapes remain after joining shapes to routes.")
        return empty

    dissolved = shapes_gdf.dissolve(by="route_short_name").reset_index()
    return dissolved[["route_short_name", "geometry"]]


def _edge_ends(graph: nx.MultiGraph, line: LineString, a: Any, b: Any) -> Tuple[Any, Any]:
    """Return the (node at ``line``'s first vertex, node at its last) for edge a–b.

    Graph edges are undirected, so the stored geometry may run either way between
    its two nodes; the node nearer the first vertex is the start.
    """
    x0, y0 = line.coords[0]
    dist_a = (graph.nodes[a]["x"] - x0) ** 2 + (graph.nodes[a]["y"] - y0) ** 2
    dist_b = (graph.nodes[b]["x"] - x0) ** 2 + (graph.nodes[b]["y"] - y0) ** 2
    return (a, b) if dist_a <= dist_b else (b, a)


def _network_distances(
    graph: nx.MultiGraph, seeds: Mapping[Any, float], budget: float
) -> dict[Any, float]:
    """Shortest walking distance (edge ``length``) to every node within *budget*.

    Dijkstra from several seed nodes at once, each starting at its own distance —
    the walk already spent reaching it from the stop — so the search begins at the
    stop's snap point rather than at a whole node.
    """
    heap = [(d, i, node) for i, (node, d) in enumerate(seeds.items()) if d <= budget]
    heapq.heapify(heap)
    order = len(heap)
    dist: dict[Any, float] = {}
    while heap:
        d, _, node = heapq.heappop(heap)
        if node in dist:
            continue
        dist[node] = d
        for nbr, keyed in graph[node].items():
            if nbr in dist:
                continue
            step = min(float(data["length"]) for data in keyed.values())
            if d + step <= budget:
                order += 1
                heapq.heappush(heap, (d + step, order, nbr))
    return dist


def _reachable_segments(
    graph: nx.MultiGraph, dist: Mapping[Any, float], budget: float
) -> list[Any]:
    """Return the parts of every edge walkable within *budget* from the reached nodes.

    An edge is walked in from each reached end for whatever budget remains there,
    so it contributes in full, as one or two partial pieces, or not at all.
    """
    pieces: list[Any] = []
    seen: set[Any] = set()
    for node in dist:
        for nbr, keyed in graph[node].items():
            for key, data in keyed.items():
                edge_key = data.get("edge_id", (node, nbr, key))
                if edge_key in seen:
                    continue
                seen.add(edge_key)
                line = data["geometry"]
                length = float(data["length"])
                first, last = _edge_ends(graph, line, node, nbr)
                reach_first = budget - dist[first] if first in dist else 0.0
                reach_last = budget - dist[last] if last in dist else 0.0
                if reach_first + reach_last >= length:
                    pieces.append(line)
                    continue
                if reach_first > 0:
                    pieces.append(substring(line, 0.0, reach_first))
                if reach_last > 0:
                    pieces.append(substring(line, length - reach_last, length))
    return pieces


def build_walk_isochrone(
    stop_points_gdf: gpd.GeoDataFrame,
    ped_graph: nx.MultiGraph,
    *,
    walk_time_min: float,
    walk_speed_units_per_s: float,
    edge_buffer_ft: Optional[float] = None,
    max_snap_ft: Optional[float] = None,
) -> Optional[gpd.GeoDataFrame]:
    """Build a network walkshed (walk-time isochrone) around the given stop points.

    The walkshed is made of the pedestrian-network segments reachable within the
    budget, so it cannot cross a barrier or reach a disconnected street:

    1. Each stop snaps to the nearest network segment within *max_snap_ft*;
       stops farther than that from any segment are skipped with a warning. The
       straight-line walk onto the network is charged against the budget.
    2. Dijkstra runs over segment lengths from the snap point, out to the budget
       distance ``walk_time_min * 60 * walk_speed_units_per_s``.
    3. Every segment is kept in full when walkable end to end, or cut to the
       portion walkable from each reached end with the budget left there.
    4. The kept segments (plus each stop's access walk) are buffered by
       *edge_buffer_ft* to take in the land fronting them, and dissolved.

    Args:
        stop_points_gdf: Stop *point* geometry in the projected CRS.
        ped_graph: Walking graph from :func:`build_pedestrian_time_network`
            (edges carry ``geometry`` and ``length``; nodes carry ``x``/``y``).
        walk_time_min: Walk-time budget in minutes.
        walk_speed_units_per_s: Walking speed in projected-CRS units per second.
        edge_buffer_ft: Buffer around reachable segments, in feet. ``None`` uses
            ``ISOCHRONE_EDGE_BUFFER_FT``.
        max_snap_ft: Farthest a stop may sit from the network, in feet. ``None``
            uses ``ISOCHRONE_MAX_SNAP_FT``.

    Returns:
        A single-row GeoDataFrame holding the dissolved walkshed polygon, or
        ``None`` if nothing was reachable.
    """
    units_per_ft = METERS_PER_FOOT / crs_metres_per_unit(stop_points_gdf.crs)
    edge_buffer = units_per_ft * (
        ISOCHRONE_EDGE_BUFFER_FT if edge_buffer_ft is None else edge_buffer_ft
    )
    max_snap_distance = units_per_ft * (
        ISOCHRONE_MAX_SNAP_FT if max_snap_ft is None else max_snap_ft
    )
    if ped_graph.number_of_edges() == 0:
        logging.warning("Pedestrian network is empty; cannot build an isochrone.")
        return None

    budget = walk_time_min * 60.0 * walk_speed_units_per_s
    edges = list(ped_graph.edges(data=True))
    tree = STRtree([data["geometry"] for _, _, data in edges])

    pieces: list[Any] = []
    unsnapped = 0
    for geom in stop_points_gdf.geometry:
        if geom is None or geom.is_empty:
            continue
        hits, gaps = tree.query_nearest(geom, max_distance=max_snap_distance, return_distance=True)
        if len(hits) == 0:
            unsnapped += 1
            continue
        access = float(gaps[0])
        remaining = budget - access
        if remaining <= 0:
            continue
        a, b, data = edges[int(hits[0])]
        line = data["geometry"]
        length = float(data["length"])
        along = line.project(geom)
        if access > 0:
            pieces.append(LineString([geom, line.interpolate(along)]))
        lo, hi = max(0.0, along - remaining), min(length, along + remaining)
        if hi > lo:
            pieces.append(substring(line, lo, hi))
        first, last = _edge_ends(ped_graph, line, a, b)
        dist = _network_distances(
            ped_graph, {first: access + along, last: access + (length - along)}, budget
        )
        pieces.extend(_reachable_segments(ped_graph, dist, budget))

    if unsnapped:
        logging.warning(
            "%d stop(s) are more than %.0f ft from the pedestrian network and were left "
            "out of the isochrone (raise ISOCHRONE_MAX_SNAP_FT if the network is offset "
            "from the stops).",
            unsnapped,
            max_snap_distance / units_per_ft,
        )
    if not pieces:
        logging.warning("No pedestrian-network segments were reachable from the stops.")
        return None

    walkshed = unary_union(pieces).buffer(edge_buffer)
    check_polygons([walkshed], what="Isochrone walkshed")
    uncovered = ~shapely.covers(walkshed, np.asarray(pieces, dtype=object))
    if uncovered.any():
        raise ServiceAreaGeometryError(
            f"Isochrone walkshed: {int(uncovered.sum())} of {len(pieces)} reachable "
            "segment(s) lie outside the buffered walkshed built from them."
        )
    return gpd.GeoDataFrame(geometry=[walkshed], crs=stop_points_gdf.crs)


def build_service_area_polygon(
    stop_points_gdf: gpd.GeoDataFrame,
    *,
    method: str,
    buffer_distance_mi: float,
    large_buffer_distance_mi: float,
    stop_ids_large_buffer: list[str],
    route_shapes_gdf: Optional[gpd.GeoDataFrame] = None,
    ped_graph: Optional[nx.MultiGraph] = None,
    walk_time_min: float = 0.0,
    walk_speed_units_per_s: float = 0.0,
    isochrone_edge_buffer_ft: Optional[float] = None,
    isochrone_max_snap_ft: Optional[float] = None,
    label: str = "Service area",
) -> Optional[gpd.GeoDataFrame]:
    """Build a single dissolved service-area polygon for a set of stops.

    Dispatches on ``method`` to produce the catchment geometry for one analysis
    unit (the whole network, a single route, or a single stop):

    * ``"stop_buffer"``: variable-radius buffer around each stop, dissolved.
    * ``"route_buffer"``: fixed-radius buffer around *route_shapes_gdf*; falls
      back to ``"stop_buffer"`` when no route geometry is supplied.
    * ``"isochrone"``: walk-time walkshed via :func:`build_walk_isochrone`.

    The generated geometry is checked before it is returned: every buffer must be
    a valid polygon containing the stop or route line it was built from, and the
    dissolved polygon must be valid and cover every buffer.

    Args:
        stop_points_gdf: Stop *point* geometry in the projected CRS.
        method: One of ``"stop_buffer"``, ``"route_buffer"``, ``"isochrone"``.
        buffer_distance_mi: Standard buffer radius in miles.
        large_buffer_distance_mi: Larger buffer radius in miles for select stops.
        stop_ids_large_buffer: Stop IDs that should use the larger radius.
        route_shapes_gdf: Route-line geometry for the ``"route_buffer"`` method.
        ped_graph: Pedestrian graph for the ``"isochrone"`` method.
        walk_time_min: Walk-time budget (minutes) for the ``"isochrone"`` method.
        walk_speed_units_per_s: Walking speed (CRS units/s) for the isochrone.
        isochrone_edge_buffer_ft: Buffer around reachable network segments (ft);
            ``None`` uses ``ISOCHRONE_EDGE_BUFFER_FT``.
        isochrone_max_snap_ft: Farthest a stop may sit from the network (ft);
            ``None`` uses ``ISOCHRONE_MAX_SNAP_FT``.
        label: Names the analysis unit in geometry-check errors.

    Returns:
        A single-row GeoDataFrame with the dissolved service area, or ``None``
        if no geometry could be produced.

    Raises:
        ServiceAreaGeometryError: A buffer, the walkshed, or the dissolved
            service area is invalid or lost coverage.
    """
    if method == "isochrone":
        if ped_graph is None:
            logging.warning(
                "Isochrone method selected but no pedestrian network is loaded; "
                "falling back to stop buffers."
            )
        else:
            return build_walk_isochrone(
                stop_points_gdf,
                ped_graph,
                walk_time_min=walk_time_min,
                walk_speed_units_per_s=walk_speed_units_per_s,
                edge_buffer_ft=isochrone_edge_buffer_ft,
                max_snap_ft=isochrone_max_snap_ft,
            )

    if method == "route_buffer":
        if route_shapes_gdf is None or route_shapes_gdf.empty:
            logging.warning(
                "Route-buffer method selected but no route geometry is available; "
                "falling back to stop buffers."
            )
        else:
            buffered = route_shapes_gdf.geometry.buffer(
                buffer_distance_mi * crs_units_per_mile(route_shapes_gdf.crs)
            )
            route_labels = (
                list(route_shapes_gdf["route_short_name"])
                if "route_short_name" in route_shapes_gdf.columns
                else None
            )
            check_buffers_cover_sources(
                buffered,
                route_shapes_gdf.geometry,
                what=f"{label}: route buffers",
                labels=route_labels,
            )
            area = unary_union(list(buffered.values))
            check_dissolve_preserves_coverage(buffered, area, what=f"{label}: route buffers")
            return gpd.GeoDataFrame(geometry=[area], crs=stop_points_gdf.crs)

    # Default / fallback: per-stop buffers, dissolved into one polygon.
    if stop_points_gdf.empty:
        return None
    units_per_mile = crs_units_per_mile(stop_points_gdf.crs)
    buffer_units = stop_points_gdf["stop_id"].map(
        lambda sid: (
            pick_buffer_distance(
                sid,
                normal_buffer=buffer_distance_mi,
                large_buffer=large_buffer_distance_mi,
                large_buffer_ids=stop_ids_large_buffer,
            )
            * units_per_mile
        )
    )
    buffered = stop_points_gdf.geometry.buffer(buffer_units)
    check_buffers_cover_sources(
        buffered,
        stop_points_gdf.geometry,
        what=f"{label}: stop buffers",
        labels=list(stop_points_gdf["stop_id"]),
    )
    area = unary_union(list(buffered.values))
    check_dissolve_preserves_coverage(buffered, area, what=f"{label}: stop buffers")
    return gpd.GeoDataFrame(geometry=[area], crs=stop_points_gdf.crs)


def clip_and_calculate_synthetic_fields(
    demographics_gdf: gpd.GeoDataFrame,
    buffer_gdf: gpd.GeoDataFrame,
    synthetic_fields: list[str],
    *,
    label: Optional[str] = None,
    field_errors: Optional[dict[str, str]] = None,
) -> gpd.GeoDataFrame:
    """Clip *demographics_gdf* with *buffer_gdf* and compute synthetic totals.

    Steps
    -----
    1.  Take verified original areas (acres). A layer from
        :func:`prepare_source_areas`, or clipped from one, keeps its full-polygon
        denominators; any other input is taken to be the unclipped source and its
        areas are measured here (replacing an ``area_ac_og`` it carries).
    2.  Clip polygons to the buffer and check the clipped geometry is valid.
    3.  Compute clipped area and the covered fraction; a fraction materially
        outside [0, 1] stops the run, and only floating-point noise is clamped.
    4.  For each requested field that exists, multiply its validated counts by the
        covered fraction to create ``synthetic_<field>`` columns.
       * A field absent from the layer is unavailable: reported once and skipped,
         never filled with zeros.
       * A present field with a missing, non-numeric, non-finite, or negative
         count on a clipped row stops the run unless field_errors is supplied.

    Args:
        demographics_gdf: Demographic polygons: the prepared source layer (or
            rows clipped from it), or an unclipped layer to prepare here.
        buffer_gdf: Service-area polygon(s) to clip to.
        synthetic_fields: Count fields to allocate.
        label: Names the analysis unit in messages. When given, finding no
            demographic polygon in the service area is logged as a warning (it is
            not an error); when ``None``, at debug level.
        field_errors: Optionally record and omit unusable count fields so a
            comparison can still report the other measures. Geometry and
            area errors always stop the analysis.

    Returns:
        The clipped rows with ``area_ac_og``, ``area_ac_cl``, ``area_perc``, and
        one ``synthetic_<field>`` per present field.

    Raises:
        AllocationInputError: An original area, count, or covered fraction is
            unusable.
        ServiceAreaGeometryError: The clip produced invalid geometry.
    """
    what = label or "Service area"
    source = _with_original_areas(demographics_gdf, what=what)
    acres_per_sq_unit = crs_acres_per_square_unit(source.crs)

    clipped_gdf = gpd.clip(source, buffer_gdf)
    if clipped_gdf.empty:
        _report_no_intersection(what, loud=label is not None)
    invalid = ~clipped_gdf.geometry.is_valid.to_numpy() & ~clipped_gdf.geometry.is_empty.to_numpy()
    if invalid.any():
        raise ServiceAreaGeometryError(
            f"{what}: clipping produced {int(invalid.sum())} invalid demographic polygon(s) "
            f"(rows {_row_list(list(clipped_gdf.index[invalid]))})."
        )

    original = validated_original_areas(clipped_gdf, what=what)
    clipped_gdf["area_ac_cl"] = clipped_gdf.geometry.area * acres_per_sq_unit
    clipped_gdf["area_perc"] = validated_fractions(clipped_gdf["area_ac_cl"] / original, what=what)

    missing = [f for f in synthetic_fields if f not in clipped_gdf.columns]
    if missing:
        logging.warning(
            "Not in the demographics layer, so unavailable (skipped, not counted as zero): %s",
            missing,
        )

    for field in synthetic_fields:
        if field not in clipped_gdf.columns:
            continue
        try:
            counts = validated_counts(clipped_gdf, field, what=what)
        except AllocationInputError as exc:
            if field_errors is None:
                raise
            field_errors[field] = str(exc)
            continue
        clipped_gdf[f"synthetic_{field}"] = clipped_gdf["area_perc"] * counts

    return clipped_gdf


def _present_synthetic_cols(clipped: gpd.GeoDataFrame, synthetic_fields: list[str]) -> list[str]:
    """Return the ``synthetic_<field>`` columns that clipping actually produced.

    ``clip_and_calculate_synthetic_fields`` only emits a ``synthetic_<field>`` column
    for a field present in the demographics layer, so a layer that lacks some
    ``SYNTHETIC_FIELDS`` (e.g. no LEHD jobs table, or tract estimates the census step
    did not produce) simply yields fewer of them. Selecting only the columns that
    materialized keeps a missing field from ``KeyError``-ing the whole analysis.
    """
    return [f"synthetic_{f}" for f in synthetic_fields if f"synthetic_{f}" in clipped.columns]


def export_summary_to_excel(totals_dict: dict, output_path: str) -> None:
    """Write a dictionary of aggregated synthetic fields to a single-row Excel file.

    :param totals_dict: A dictionary of {synthetic_field_name: numeric_total}.
    :param output_path: File path for the .xlsx output.
    """
    # Convert the dictionary to a single-row DataFrame
    summary_data = {k: [v] for k, v in totals_dict.items()}
    summary_df = pd.DataFrame(summary_data)

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    summary_df.to_excel(output_path, index=False)
    logging.info("Exported Excel summary: %s", output_path)


def _analysis_crs(demographics_gdf: gpd.GeoDataFrame) -> Any:
    """Return the CRS every analysis geometry is built in: the demographics layer's.

    ``run()`` projects the demographics into the validated ``crs_epsg_code`` before
    any analysis, so taking stops and route shapes from that one layer keeps every
    geometry in a single coordinate system even when the CRS is overridden via
    ``run(crs_epsg_code=...)`` or ``--crs-epsg``. A layer without a CRS falls back
    to ``CRS_EPSG_CODE``.
    """
    if demographics_gdf.crs is not None:
        return demographics_gdf.crs
    return f"EPSG:{CRS_EPSG_CODE}"


def _selected_stop_rows(
    stop_times: pd.DataFrame,
    trips_merged: pd.DataFrame,
    stops_df: pd.DataFrame,
    include: list[str],
    exclude: list[str],
) -> pd.DataFrame:
    """Keep one row per served stop, in first-visit order, before building any geometry."""
    served = stop_times.loc[stop_times["trip_id"].isin(trips_merged["trip_id"]), ["stop_id"]]
    if served["stop_id"].isna().any():
        raise StopExportError("Missing stop_id in stop_times.txt. Check the selected trips.")
    selected = get_included_stops(served.drop_duplicates(), include, exclude)
    ids = selected["stop_id"]
    missing = set(ids) - set(stops_df["stop_id"])
    duplicates = stops_df.loc[stops_df["stop_id"].duplicated(), "stop_id"]
    repeated = set(ids).intersection(duplicates)
    if missing or repeated:
        raise StopExportError(
            "Each selected stop needs exactly one row in stops.txt. "
            f"Missing: {_row_list(sorted(missing)) or 'none'}. "
            f"Duplicate: {_row_list(sorted(repeated)) or 'none'}."
        )
    not_served = set(include) - set(exclude) - set(ids)
    if not_served:
        logging.warning("Requested stops outside the selected service: %s", sorted(not_served))
    return selected.merge(stops_df, on="stop_id", sort=False)


def _stops_to_points_gdf(
    trips: pd.DataFrame,
    stop_times: pd.DataFrame,
    stops_df: pd.DataFrame,
    final_routes_df: pd.DataFrame,
    stop_ids_to_include: list[str],
    stop_ids_to_exclude: list[str],
    crs: Any = None,
    *,
    one_per_stop: bool = False,
) -> Optional[gpd.GeoDataFrame]:
    """Merge GTFS tables and return filtered stop *points* in the projected CRS.

    Args:
        trips: GTFS ``trips`` table (already calendar-filtered).
        stop_times: GTFS ``stop_times`` table.
        stops_df: GTFS ``stops`` table.
        final_routes_df: Already route-filtered routes (``route_id``,
            ``route_short_name``).
        stop_ids_to_include: Stop IDs to include (empty = no include filter).
        stop_ids_to_exclude: Stop IDs to exclude (empty = no exclude filter).
        crs: Projected CRS to return the points in (EPSG code or CRS object).
            Pass the analysis CRS — the demographics layer's — so stops, buffers,
            and demographics share one coordinate system. ``None`` falls back to
            ``CRS_EPSG_CODE``.
        one_per_stop: In CSV mode, validate the selected IDs and project only one
            point per stop. Route names are omitted because a stop can serve many routes.

    Returns:
        A GeoDataFrame of stop points with ``stop_id`` and, for per-visit results,
        ``route_short_name``, or ``None`` if no stops survive the filters.
    """
    trips_merged = trips.merge(final_routes_df[["route_id", "route_short_name"]], on="route_id")
    if one_per_stop:
        final_stops_df = _selected_stop_rows(
            stop_times, trips_merged, stops_df, stop_ids_to_include, stop_ids_to_exclude
        )
    else:
        merged_data = stop_times.merge(trips_merged, on="trip_id")
        merged_data = merged_data.merge(stops_df, on="stop_id")
        final_stops_df = get_included_stops(merged_data, stop_ids_to_include, stop_ids_to_exclude)
    if final_stops_df.empty:
        return None

    final_stops_df["geometry"] = final_stops_df.apply(
        lambda row: Point(float(row["stop_lon"]), float(row["stop_lat"])),
        axis=1,
    )
    target_crs = f"EPSG:{CRS_EPSG_CODE}" if crs is None else crs
    return gpd.GeoDataFrame(final_stops_df, geometry="geometry", crs="EPSG:4326").to_crs(target_crs)


def flag_express_origin_candidates(stop_jobs: pd.DataFrame, threshold: float) -> pd.DataFrame:
    """Flag job-poor express-route stops as likely origins (pure ranking step).

    On an express route, every stop is essentially either a suburban
    park-and-ride *origin* (few jobs nearby) or an employment-anchor
    *destination* (many jobs nearby), so jobs-near-the-stop separates the two.
    A stop is flagged when its nearby-jobs count falls below ``threshold`` times
    the job-richest stop on the *same* route — a relative, per-route rule that is
    scale-free across big and small job markets. Routes whose stops all show zero
    nearby jobs are inconclusive and flag nothing.

    Args:
        stop_jobs: One row per (route, stop) with at least ``route_short_name``,
            ``stop_id``, and ``nearby_jobs`` columns.
        threshold: Fraction of a route's maximum stop-jobs below which a stop is
            flagged (e.g. ``0.2`` flags stops under 20% of the route's richest).

    Returns:
        A copy of *stop_jobs* with added ``jobs_share`` (the stop's share of its
        route's total nearby jobs) and ``likely_origin`` (bool) columns, sorted
        by route then ascending nearby jobs.
    """
    out = stop_jobs.copy()
    out["nearby_jobs"] = pd.to_numeric(out["nearby_jobs"], errors="coerce").fillna(0.0)

    grouped = out.groupby("route_short_name")["nearby_jobs"]
    route_max = grouped.transform("max")
    route_sum = grouped.transform("sum")

    out["jobs_share"] = (out["nearby_jobs"] / route_sum).where(route_sum > 0, 0.0)
    out["likely_origin"] = (route_max > 0) & (out["nearby_jobs"] < threshold * route_max)

    return out.sort_values(["route_short_name", "nearby_jobs"]).reset_index(drop=True)


def suggest_express_origin_stops(
    trips: pd.DataFrame,
    stop_times: pd.DataFrame,
    routes_df: pd.DataFrame,
    stops_df: pd.DataFrame,
    demographics_gdf: gpd.GeoDataFrame,
    *,
    express_route_ids: set[str],
    buffer_distance_mi: float,
    jobs_field: str,
    threshold: float,
    output_dir: str,
) -> Optional[pd.DataFrame]:
    """Suggest which express-route stops are likely origins, from nearby jobs.

    Advisory only: this never changes any buffer. For every stop on an express
    route (``route_id`` in *express_route_ids*) it counts the jobs within a walk
    buffer, ranks them per route via :func:`flag_express_origin_candidates`, and
    writes ``express_origin_candidates.csv`` plus a warning naming the flagged
    stops — so the flagged ``stop_id`` values can be reviewed and copied into
    ``EXPRESS_ORIGIN_STOP_IDS``.

    No-ops (returning ``None``) when there are no express routes, the demographics
    layer lacks *jobs_field*, or no express stops resolve.

    Args:
        trips: Calendar-filtered GTFS ``trips`` table.
        stop_times: GTFS ``stop_times`` table.
        routes_df: GTFS ``routes`` table (needs ``route_id``/``route_short_name``).
        stops_df: GTFS ``stops`` table.
        demographics_gdf: Projected demographics layer carrying *jobs_field*.
        express_route_ids: ``route_id`` values treated as express.
        buffer_distance_mi: Walk-buffer radius used to count nearby jobs.
        jobs_field: Demographics column holding the job count (e.g. ``tot_empl``).
        threshold: Per-route flag cutoff passed through to the ranking step.
        output_dir: Directory the candidates CSV is written to.

    Returns:
        The ranked candidates DataFrame, or ``None`` when the advisory cannot run.
    """
    if not express_route_ids:
        return None
    if jobs_field not in demographics_gdf.columns:
        logging.info(
            "Express-origin advisory skipped: demographics layer has no jobs field '%s'.",
            jobs_field,
        )
        return None

    express_routes_df = routes_df[routes_df["route_id"].astype(str).isin(express_route_ids)]
    if express_routes_df.empty:
        logging.info("Express-origin advisory: no express route_id matched routes.txt; skipping.")
        return None

    stops_gdf = _stops_to_points_gdf(
        trips, stop_times, stops_df, express_routes_df, [], [], crs=_analysis_crs(demographics_gdf)
    )
    if stops_gdf is None or stops_gdf.empty:
        logging.info("Express-origin advisory: no stops on the express routes; skipping.")
        return None

    # Jobs near a stop depend only on the stop, so compute once per stop_id and
    # attribute back to each (route, stop) pair for per-route normalization.
    keep_cols = ["stop_id", "route_short_name"]
    if "stop_name" in stops_gdf.columns:
        keep_cols.append("stop_name")
    pairs = stops_gdf[keep_cols].drop_duplicates().reset_index(drop=True)

    jobs_col = f"synthetic_{jobs_field}"
    jobs_by_stop: dict[str, float] = {}
    for stop_id, geom in (
        stops_gdf.drop_duplicates(subset="stop_id").set_index("stop_id").geometry.items()
    ):
        key = str(stop_id)
        single = gpd.GeoDataFrame({"stop_id": [key]}, geometry=[geom], crs=stops_gdf.crs)
        area = build_service_area_polygon(
            single,
            method="stop_buffer",
            buffer_distance_mi=buffer_distance_mi,
            large_buffer_distance_mi=buffer_distance_mi,
            stop_ids_large_buffer=[],
            label=f"Express-origin advisory, stop {key}",
        )
        if area is None or area.empty:
            jobs_by_stop[key] = 0.0
            continue
        clipped = clip_and_calculate_synthetic_fields(demographics_gdf, area, [jobs_field])
        jobs_by_stop[key] = float(clipped[jobs_col].sum()) if jobs_col in clipped.columns else 0.0

    pairs["nearby_jobs"] = pairs["stop_id"].astype(str).map(jobs_by_stop).fillna(0.0)
    ranked = flag_express_origin_candidates(pairs, threshold)

    os.makedirs(output_dir, exist_ok=True)
    csv_path = os.path.join(output_dir, "express_origin_candidates.csv")
    ranked.to_csv(csv_path, index=False)

    flagged = ranked[ranked["likely_origin"]]
    if flagged.empty:
        logging.info(
            "Express-origin advisory: no likely origins flagged (wrote %s for review).", csv_path
        )
    else:
        logging.warning(
            "Express-origin advisory: %d stop(s) MAY be express origins (low nearby jobs). "
            "Review %s, then add confirmed stop_ids to EXPRESS_ORIGIN_STOP_IDS. Flagged: %s",
            len(flagged),
            csv_path,
            ", ".join(
                f"{r.stop_id} (route {r.route_short_name})" for r in flagged.itertuples(index=False)
            ),
        )
    return ranked


class NetworkResult(NamedTuple):
    """One dissolved footprint, its allocated blocks and unrounded totals."""

    service_area: gpd.GeoDataFrame
    clipped: gpd.GeoDataFrame
    totals: pd.Series
    field_errors: dict[str, str]


def analyze_network(
    stop_points: gpd.GeoDataFrame,
    demographics_gdf: gpd.GeoDataFrame,
    synthetic_fields: list[str],
    *,
    allow_partial: bool = False,
    **area_options: Any,
) -> Optional[NetworkResult]:
    """Run the network calculation without writing files, rounding or plotting.

    Pass unique served stops and Census polygons in the same projected CRS.
    The area options are those of build_service_area_polygon. With
    allow_partial, invalid count fields are reported separately so the
    caller can compare the remaining measures. A missing footprint returns None.
    """
    if stop_points.crs != demographics_gdf.crs:
        raise ValueError("Stops and demographics must use the same projected CRS.")
    area = build_service_area_polygon(stop_points, label="Network service area", **area_options)
    if area is None or area.empty:
        return None

    errors: dict[str, str] = {}
    clipped = clip_and_calculate_synthetic_fields(
        demographics_gdf,
        area,
        synthetic_fields,
        label="Network service area",
        field_errors=errors if allow_partial else None,
    )
    fields = [f for f in synthetic_fields if f in demographics_gdf and f not in errors]
    totals = clipped[_present_synthetic_cols(clipped, fields)].sum()
    return NetworkResult(area, clipped, totals, errors)


def do_network_analysis(
    trips: pd.DataFrame,
    stop_times: pd.DataFrame,
    routes_df: pd.DataFrame,
    stops_df: pd.DataFrame,
    demographics_gdf: gpd.GeoDataFrame,
    routes_to_include: list[str],
    routes_to_exclude: list[str],
    stop_ids_to_include: list[str],
    stop_ids_to_exclude: list[str],
    buffer_distance_mi: float,
    large_buffer_distance_mi: float,
    stop_ids_large_buffer: list[str],
    output_dir: str,
    synthetic_fields: list[str],
    *,
    service_area_method: str = "stop_buffer",
    shapes_df: Optional[pd.DataFrame] = None,
    ped_graph: Optional[nx.MultiGraph] = None,
    walk_time_min: float = 0.0,
    walk_speed_units_per_s: float = 0.0,
    isochrone_edge_buffer_ft: Optional[float] = None,
    isochrone_max_snap_ft: Optional[float] = None,
    express_route_ids: Optional[set[str]] = None,
) -> None:
    """Run a single network-wide service-area/clip analysis.

    The function filters routes and stops, builds one combined service area
    using the selected ``service_area_method``, clips demographic polygons, and
    exports both geometry and an Excel summary.

    Args:
        trips: DataFrame from *trips.txt*.
        stop_times: DataFrame from *stop_times.txt*.
        routes_df: DataFrame from *routes.txt*.
        stops_df: DataFrame from *stops.txt*.
        demographics_gdf: GeoDataFrame containing demographic data.
        routes_to_include: List of route_short_names to include.
        routes_to_exclude: List of route_short_names to exclude.
        stop_ids_to_include: List of stop_ids to include.
        stop_ids_to_exclude: List of stop_ids to exclude.
        buffer_distance_mi: Standard buffer distance in miles.
        large_buffer_distance_mi: Larger buffer distance in miles for specific stops.
        stop_ids_large_buffer: List of stop_ids that should use the large buffer distance.
        output_dir: Directory to save output files.
        synthetic_fields: List of demographic fields to synthesize.
        service_area_method: ``"stop_buffer"``, ``"route_buffer"``, or
            ``"isochrone"``.
        shapes_df: GTFS ``shapes.txt`` (for the ``route_buffer`` method).
        ped_graph: Pedestrian network (for the ``isochrone`` method).
        walk_time_min: Walk-time budget in minutes (isochrone method).
        walk_speed_units_per_s: Walking speed in CRS units/s (isochrone method).
        isochrone_edge_buffer_ft: Buffer around reachable segments (isochrone method).
        isochrone_max_snap_ft: Farthest stop-to-network snap (isochrone method).
        express_route_ids: Express ``route_id`` values. Accepted for a uniform
            dispatch signature but unused here — the ``service_type`` label is a
            per-route output, emitted only by ``do_route_by_route_analysis``.

    Returns:
        - A single shapefile (all_routes_service_buffer_data.shp)
        - A single Excel summary (all_routes_service_buffer_data.xlsx)
    """
    logging.info("\n=== Network-wide Analysis (%s) ===", service_area_method)

    final_routes_df = get_included_routes(routes_df, routes_to_include, routes_to_exclude)
    if final_routes_df.empty:
        logging.info("No routes remain after route filters. Aborting network analysis.")
        return

    crs = _analysis_crs(demographics_gdf)
    stops_gdf = _stops_to_points_gdf(
        trips,
        stop_times,
        stops_df,
        final_routes_df,
        stop_ids_to_include,
        stop_ids_to_exclude,
        crs=crs,
    )
    if stops_gdf is None:
        logging.info("No stops remain after stop filters. Aborting network analysis.")
        return
    unique_stops_gdf = gpd.GeoDataFrame(stops_gdf.drop_duplicates(subset="stop_id"))

    route_shapes_gdf = build_route_shapes_gdf(shapes_df, trips, final_routes_df, crs)

    result = analyze_network(
        unique_stops_gdf,
        demographics_gdf,
        synthetic_fields,
        method=service_area_method,
        buffer_distance_mi=buffer_distance_mi,
        large_buffer_distance_mi=large_buffer_distance_mi,
        stop_ids_large_buffer=stop_ids_large_buffer,
        route_shapes_gdf=route_shapes_gdf,
        ped_graph=ped_graph,
        walk_time_min=walk_time_min,
        walk_speed_units_per_s=walk_speed_units_per_s,
        isochrone_edge_buffer_ft=isochrone_edge_buffer_ft,
        isochrone_max_snap_ft=isochrone_max_snap_ft,
    )
    if result is None:
        logging.info("Could not build a network service area. Aborting network analysis.")
        return

    service_area_gdf, clipped_result = result.service_area, result.clipped
    totals = result.totals.round(0)

    logging.info("Network-wide totals:")
    for col, value in totals.items():
        display_col = str(col).replace("synthetic_", "").replace("_", " ").title()
        logging.info("  Total Synthetic %s: %d", display_col, int(value))

    os.makedirs(output_dir, exist_ok=True)
    shp_path = os.path.join(output_dir, "all_routes_service_buffer_data.shp")
    clipped_result.to_file(shp_path)
    logging.info("Exported network shapefile: %s", shp_path)

    xlsx_path = os.path.join(output_dir, "all_routes_service_buffer_data.xlsx")
    final_dict = {col: int(val) for col, val in totals.items()}
    export_summary_to_excel(final_dict, xlsx_path)

    fig, ax = plt.subplots(figsize=(10, 10))
    service_area_gdf.plot(ax=ax, alpha=0.5, label="Service Area")
    unique_stops_gdf.plot(ax=ax, color="black", markersize=2, label="Stops")
    plt.title(f"Network Service Area ({service_area_method})")
    plt.legend()
    plt.show()


def express_route_totals(
    route_stops_gdf: gpd.GeoDataFrame,
    demographics_gdf: gpd.GeoDataFrame,
    synthetic_fields: list[str],
    *,
    origin_stop_ids: set[str],
    walk_buffer_mi: float,
    origin_buffer_mi: float,
    employment_fields: Sequence[str],
    zero_origin_employment: bool,
    zero_destination_population: bool,
) -> Tuple[Optional[dict[str, int]], Optional[gpd.GeoDataFrame]]:
    """Access-mode demographic totals for one express route.

    Buffer width follows how each demographic reaches the bus, not a stop's
    label:

    * **Population** is drive-accessed at origin (park-and-ride) stops — those in
      *origin_stop_ids* get the wide ``origin_buffer_mi`` drive-shed — and
      walk-accessed (``walk_buffer_mi``) at every other stop.
    * **Employment** is always walk-accessed: riders walk from the alighting stop
      to the job, so every stop uses ``walk_buffer_mi`` for jobs. A wide buffer
      would imply driving miles from the bus to the desk and overcount jobs.

    The two directional cross-terms are then dropped per the flags:

    * ``zero_destination_population`` — count population only from the origin
      (drive) end, not the non-origin (destination / walk) stops.
    * ``zero_origin_employment`` — count employment only from the non-origin
      (destination / walk) stops, not the origin stops' walk buffer.

    A unidirectional express sets both flags True (population@origin +
    employment@destination); a bidirectional express sets both False (both ends
    contribute population *and* employment, employment still walk-scaled).

    Args:
        route_stops_gdf: This route's stop points (projected CRS), deduped by stop.
        demographics_gdf: Projected demographics layer carrying *synthetic_fields*.
        synthetic_fields: Demographic count fields to total.
        origin_stop_ids: stop_ids treated as drive-access origins (park-and-rides).
        walk_buffer_mi: Walk-access buffer radius in miles.
        origin_buffer_mi: Drive-access buffer radius in miles for origin stops.
        employment_fields: Subset of *synthetic_fields* that are job counts; every
            other field is treated as residence-based (population).
        zero_origin_employment: Drop the origin stops' (walk-buffer) employment.
        zero_destination_population: Drop the non-origin stops' population.

    Returns:
        ``(route_totals, combined_clip)`` where *route_totals* maps each present
        bare field name to its integer total and *combined_clip* is the clipped
        catchment for the per-route shapefile; or ``(None, None)`` when a required
        catchment is empty (e.g. a unidirectional route with no origin stop or no
        non-origin stop), so the caller can fall back to symmetric accounting.
        *combined_clip* covers population area ∪ employment area once per block;
        each ``synthetic_<field>`` on it is weighted by the block's share inside
        that field's own catchment (``aperc_pop`` / ``aperc_emp``), so summing the
        exported layer reproduces *route_totals*.
    """
    sid = route_stops_gdf["stop_id"].astype(str)
    origin_ids = {str(s) for s in origin_stop_ids}
    origin_stops = route_stops_gdf[sid.isin(origin_ids)]
    other_stops = route_stops_gdf[~sid.isin(origin_ids)]
    route_label = (
        f"Route {route_stops_gdf['route_short_name'].iloc[0]}"
        if "route_short_name" in route_stops_gdf.columns and not route_stops_gdf.empty
        else "Express route"
    )

    def _buffer(stops: gpd.GeoDataFrame, radius_mi: float) -> Optional[gpd.GeoDataFrame]:
        if stops.empty:
            return None
        return build_service_area_polygon(
            stops,
            method="stop_buffer",
            buffer_distance_mi=radius_mi,
            large_buffer_distance_mi=radius_mi,
            stop_ids_large_buffer=[],
            label=route_label,
        )

    # Population: drive-shed at the origin stops, walk buffer elsewhere. Dropping
    # destination population leaves only the origin drive-shed; the not-dropped
    # case is dissolved into one polygon so the wide and walk parts do not
    # double-count where they overlap.
    if zero_destination_population:
        population_area = _buffer(origin_stops, origin_buffer_mi)
    else:
        population_area = build_service_area_polygon(
            route_stops_gdf,
            method="stop_buffer",
            buffer_distance_mi=walk_buffer_mi,
            large_buffer_distance_mi=origin_buffer_mi,
            stop_ids_large_buffer=sorted(origin_ids),
            label=route_label,
        )

    # Employment: walk buffer only — the non-origin stops, plus the origin stops'
    # walk buffer unless origin employment is dropped.
    if zero_origin_employment:
        employment_area = _buffer(other_stops, walk_buffer_mi)
    else:
        employment_area = _buffer(route_stops_gdf, walk_buffer_mi)

    if (
        population_area is None
        or population_area.empty
        or employment_area is None
        or employment_area.empty
    ):
        return None, None

    # One dissolved catchment (population area ∪ employment area) for the
    # per-route shapefile, so overlapping blocks are not written twice. Each
    # synthetic field is then re-weighted by the share of its block inside the
    # catchment that field is counted in — the walk (employment) area for job
    # fields, the population area for everything else — so the exported layer and
    # the route totals are the same numbers.
    catchment_parts = list(population_area.geometry) + list(employment_area.geometry)
    combined_geom = unary_union(catchment_parts)
    check_dissolve_preserves_coverage(
        catchment_parts, combined_geom, what=f"{route_label}: population and employment catchments"
    )
    combined_area = gpd.GeoDataFrame(geometry=[combined_geom], crs=population_area.crs)
    combined_clip = clip_and_calculate_synthetic_fields(
        demographics_gdf, combined_area, synthetic_fields, label=route_label
    )
    combined_clip["aperc_pop"] = _catchment_area_share(
        combined_clip, population_area, what=f"{route_label} population catchment"
    )
    combined_clip["aperc_emp"] = _catchment_area_share(
        combined_clip, employment_area, what=f"{route_label} employment catchment"
    )

    # Iterate synthetic_fields to preserve the symmetric path's column order. Only
    # fields that materialized are emitted, matching the symmetric path (a field
    # missing from the layer is omitted, not zeroed).
    employment = set(employment_fields)
    route_totals: dict[str, int] = {}
    for field in synthetic_fields:
        col = f"synthetic_{field}"
        if col not in combined_clip.columns:
            continue
        share = combined_clip["aperc_emp" if field in employment else "aperc_pop"]
        counts = validated_counts(combined_clip, field, what=route_label)
        combined_clip[col] = share * counts
        route_totals[field] = int(round(float(combined_clip[col].sum())))
    return route_totals, combined_clip


def _catchment_area_share(
    clipped: gpd.GeoDataFrame, catchment: gpd.GeoDataFrame, *, what: str = "Catchment"
) -> pd.Series:
    """Share of each clipped block's ORIGINAL area (``area_ac_og``) inside *catchment*.

    *clipped* rows are blocks already cut to a larger area containing *catchment*,
    so intersecting each piece with *catchment* gives the block's full overlap with
    it — the same ``area_perc`` a clip to *catchment* alone would produce. The
    denominator is the area carried through the earlier clip, never the clipped
    piece's own area.

    Raises:
        AllocationInputError: An original area is unusable, or a share is
            materially outside [0, 1].
    """
    geom = unary_union(list(catchment.geometry))
    inside_ac = clipped.geometry.intersection(geom).area * crs_acres_per_square_unit(clipped.crs)
    original = validated_original_areas(clipped, what=what)
    return validated_fractions(inside_ac / original, what=what)


def do_route_by_route_analysis(
    trips: pd.DataFrame,
    stop_times: pd.DataFrame,
    routes_df: pd.DataFrame,
    stops_df: pd.DataFrame,
    demographics_gdf: gpd.GeoDataFrame,
    routes_to_include: list[str],
    routes_to_exclude: list[str],
    stop_ids_to_include: list[str],
    stop_ids_to_exclude: list[str],
    buffer_distance_mi: float,
    large_buffer_distance_mi: float,
    stop_ids_large_buffer: list[str],
    output_dir: str,
    synthetic_fields: list[str],
    *,
    service_area_method: str = "stop_buffer",
    shapes_df: Optional[pd.DataFrame] = None,
    ped_graph: Optional[nx.MultiGraph] = None,
    walk_time_min: float = 0.0,
    walk_speed_units_per_s: float = 0.0,
    isochrone_edge_buffer_ft: Optional[float] = None,
    isochrone_max_snap_ft: Optional[float] = None,
    express_route_ids: Optional[set[str]] = None,
    unidirectional_route_ids: Optional[set[str]] = None,
    employment_fields: Optional[Sequence[str]] = None,
    zero_origin_employment: bool = True,
    zero_destination_population: bool = True,
) -> None:
    """Perform a service-area/clip analysis for each individual route.

    The procedure repeats the selected ``service_area_method`` workflow for
    every ``route_short_name`` in the filtered set, exporting per-route
    shapefiles plus one combined route-level CSV of totals.

    Exports:
      - Per route_short_name R: a shapefile R_service_buffer_data.shp.
      - One combined ``service_demographics_by_route.csv`` keyed on ``route_id``
        (one row per route_id). The route identity lives in a real column here,
        not just the filename, so it can be joined to route-level ridership. A
        ``service_type`` column labels each route ``"express"`` (its route_id is
        in ``express_route_ids``) or ``"local"`` so the two can be analyzed
        separately, and an ``express_direction`` column records
        ``"unidirectional"``, ``"bidirectional"``, or ``""``.

    Express routes (route_id in *express_route_ids*) get access-mode accounting
    via :func:`express_route_totals`: population is drive-scaled at the
    park-and-ride origin stops (wide buffer) and walk-scaled elsewhere, while
    employment is always walk-scaled. Unidirectional routes (in
    *unidirectional_route_ids*) additionally drop the two cross-terms per
    *zero_origin_employment* / *zero_destination_population*; bidirectional routes
    keep both ends. This needs the ``"stop_buffer"`` method (and, for
    unidirectional, at least one origin and one non-origin stop); otherwise the
    route falls back to symmetric accounting (warned). Local routes keep the
    symmetric single-catchment totals.
    """
    logging.info("\n=== Route-by-Route Analysis (%s) ===", service_area_method)

    final_routes_df = get_included_routes(routes_df, routes_to_include, routes_to_exclude)
    if final_routes_df.empty:
        logging.info("No routes remain after route filters. Aborting route-by-route analysis.")
        return

    crs = _analysis_crs(demographics_gdf)
    stops_gdf = _stops_to_points_gdf(
        trips,
        stop_times,
        stops_df,
        final_routes_df,
        stop_ids_to_include,
        stop_ids_to_exclude,
        crs=crs,
    )
    if stops_gdf is None:
        logging.info("No stops remain after stop filters. Aborting route-by-route analysis.")
        return

    # Route-line geometry (used only by the "route_buffer" method).
    route_shapes_gdf = build_route_shapes_gdf(shapes_df, trips, final_routes_df, crs)

    os.makedirs(output_dir, exist_ok=True)

    # Map each route_short_name back to its route_id(s) so the combined summary
    # below is keyed on route_id (what route-level ridership joins on). A short name that
    # maps to several route_ids yields one summary row per route_id.
    short_to_route_ids = (
        final_routes_df.groupby("route_short_name")["route_id"].apply(list).to_dict()
    )
    # Express routes are labeled via a service_type column on each output row (an
    # empty set leaves every route "local"); unidirectional express routes also
    # get directional (origin-pop + destination-jobs) accounting.
    express_set = {str(r) for r in (express_route_ids or set())}
    uni_set = {str(r) for r in (unidirectional_route_ids or set())}
    empl_fields = list(employment_fields) if employment_fields is not None else []
    summary_records: list[dict[str, object]] = []
    express_fallback_warned = False

    for route_name in stops_gdf["route_short_name"].unique():
        logging.info("\nProcessing route: %s", route_name)
        route_stops_gdf = stops_gdf[stops_gdf["route_short_name"] == route_name].drop_duplicates(
            subset="stop_id"
        )
        if route_stops_gdf.empty:
            logging.info("No stops found for route '%s' - skipping.", route_name)
            continue

        route_only_shapes = (
            route_shapes_gdf[route_shapes_gdf["route_short_name"] == route_name]
            if not route_shapes_gdf.empty
            else route_shapes_gdf
        )

        route_id_list = short_to_route_ids.get(route_name, [route_name])
        route_is_express = any(str(rid) in express_set for rid in route_id_list)
        route_is_unidirectional = bool(uni_set) and any(
            str(rid) in uni_set for rid in route_id_list
        )

        # Express routes get access-mode accounting (population drive-scaled at
        # park-and-ride origins, employment always walk-scaled). Unidirectional
        # routes additionally drop the two cross-terms via the zero_* knobs;
        # bidirectional routes keep both ends. Local routes use the symmetric
        # single-catchment totals in the else branch.
        route_totals: Optional[dict[str, int]] = None
        clipped_result: Optional[gpd.GeoDataFrame] = None
        if route_is_express:
            if service_area_method == "stop_buffer":
                # The cross-term knobs are unidirectional-only; bidirectional
                # routes keep both ends' population and employment.
                zero_origin_empl = zero_origin_employment if route_is_unidirectional else False
                zero_dest_pop = zero_destination_population if route_is_unidirectional else False
                route_totals, clipped_result = express_route_totals(
                    route_stops_gdf,
                    demographics_gdf,
                    synthetic_fields,
                    origin_stop_ids=set(stop_ids_large_buffer),
                    walk_buffer_mi=buffer_distance_mi,
                    origin_buffer_mi=large_buffer_distance_mi,
                    employment_fields=empl_fields,
                    zero_origin_employment=zero_origin_empl,
                    zero_destination_population=zero_dest_pop,
                )
                if route_totals is None and route_is_unidirectional:
                    logging.warning(
                        "Route '%s' is flagged unidirectional express but its stops do not "
                        "split into an origin and a destination end (need at least one "
                        "express-origin stop and one other stop on the route); using "
                        "symmetric accounting. List the route's park-and-ride stop_ids in "
                        "the express-origin settings.",
                        route_name,
                    )
            elif not express_fallback_warned:
                logging.warning(
                    "Express access-mode accounting needs the 'stop_buffer' method; "
                    "'%s' is in use, so express routes use symmetric accounting.",
                    service_area_method,
                )
                express_fallback_warned = True

        if route_totals is not None and clipped_result is not None:
            for field, val in route_totals.items():
                display = field.replace("_", " ").title()
                logging.info("  Express %s for route %s: %d", display, route_name, int(val))
        else:
            service_area_gdf = build_service_area_polygon(
                route_stops_gdf,
                method=service_area_method,
                buffer_distance_mi=buffer_distance_mi,
                large_buffer_distance_mi=large_buffer_distance_mi,
                stop_ids_large_buffer=stop_ids_large_buffer,
                route_shapes_gdf=route_only_shapes,
                ped_graph=ped_graph,
                walk_time_min=walk_time_min,
                walk_speed_units_per_s=walk_speed_units_per_s,
                isochrone_edge_buffer_ft=isochrone_edge_buffer_ft,
                isochrone_max_snap_ft=isochrone_max_snap_ft,
                label=f"Route {route_name}",
            )
            if service_area_gdf is None or service_area_gdf.empty:
                logging.info(
                    "Could not build a service area for route '%s' - skipping.", route_name
                )
                continue

            clipped_result = clip_and_calculate_synthetic_fields(
                demographics_gdf, service_area_gdf, synthetic_fields, label=f"Route {route_name}"
            )

            synthetic_cols = _present_synthetic_cols(clipped_result, synthetic_fields)
            totals = clipped_result[synthetic_cols].sum().round(0)
            for col, val in totals.items():
                display_col = str(col).replace("synthetic_", "").replace("_", " ").title()
                logging.info(
                    "  Total Synthetic %s for route %s: %d", display_col, route_name, int(val)
                )
            route_totals = {
                str(col).replace("synthetic_", ""): int(val) for col, val in totals.items()
            }

        shp_path = os.path.join(output_dir, f"{route_name}_service_buffer_data.shp")
        clipped_result.to_file(shp_path)
        logging.info("Exported shapefile for route %s: %s", route_name, shp_path)

        # Accumulate this route's totals into one combined, route_id-keyed table
        # written after the loop. The per-route Excel and blocking plt.show() are
        # intentionally gone: the combined CSV supersedes the former, and the
        # latter stalls headless subprocess runs.
        for route_id in route_id_list:
            rid = str(route_id)
            if rid in uni_set:
                direction = "unidirectional"
            elif rid in express_set:
                direction = "bidirectional"
            else:
                direction = ""
            summary_records.append(
                {
                    "route_id": route_id,
                    "route_short_name": route_name,
                    "service_type": "express" if rid in express_set else "local",
                    "express_direction": direction,
                    **route_totals,
                }
            )

    # Write one combined, route_id-keyed CSV.
    if summary_records:
        summary_df = pd.DataFrame(summary_records)
        csv_path = os.path.join(output_dir, "service_demographics_by_route.csv")
        summary_df.to_csv(csv_path, index=False)
        logging.info(
            "Wrote route-level demographics summary: %s (%d row(s)).", csv_path, len(summary_df)
        )
    else:
        logging.info("No per-route demographics produced; combined CSV not written.")


class StopExportError(ValueError):
    """A stop selection or checkpoint cannot be used for a complete CSV."""


def _lock_stop_progress(path: Path, resume: bool) -> BinaryIO:
    """Hold the journal lock through CSV publication. Process exit releases it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise StopExportError(f"Choose an output folder without a linked journal: {path}.")
    if resume and not path.is_file():
        raise StopExportError(f"Missing {path}. Start with --stop-output csv.")
    # Don't truncate an existing journal until the exclusive lock is ours.
    try:
        progress = path.open("r+b" if path.exists() else "x+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(progress.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(progress, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            progress.close()
            raise
    except OSError as exc:
        raise StopExportError(
            f"Cannot lock {path}. Check for another writer or choose another output folder."
        ) from exc
    return progress


class _StopCSV(NamedTuple):
    """Keep progress independent of both the last complete CSV and the next one."""

    path: Path
    resume: bool
    key: bytes
    progress: BinaryIO

    @property
    def pending(self) -> Path:
        """Return the file to publish after checking inputs and writing the run log."""
        return self.path.with_suffix(".csv.partial")

    @property
    def log(self) -> Path:
        """Return the matching run-log path."""
        return self.path.with_name(f"{self.path.stem}_runlog.txt")

    def publish(self, log_ready: bool) -> None:
        """Keep an older CSV out of view while replacing its sidecar.

        If interrupted, resume-csv rebuilds both files from the journal. The
        previous report is kept in a .previous file until publication succeeds.
        """
        previous = None
        if self.path.exists():
            with NamedTemporaryFile(
                dir=self.path.parent, prefix=f"{self.path.name}.", suffix=".previous", delete=False
            ) as backup:
                previous = Path(backup.name)
            self.path.replace(previous)
        if log_ready:
            self.log.with_suffix(".txt.partial").replace(self.log)
        else:
            self.log.unlink(missing_ok=True)
        self.pending.replace(self.path)
        if previous:
            previous.unlink()


def _saved_stop(
    progress: BinaryIO, key: bytes, stop_id: str, stop_code: str, width: int
) -> list[Any] | None:
    """Read the next committed row. Only a trailing, unterminated write can be retried."""
    offset = progress.tell()
    line = progress.readline()
    if not line:
        return None
    if not line.endswith(b"\n"):
        logging.warning("Discarding an unfinished progress record for stop %s.", stop_id)
        progress.seek(offset)
        progress.truncate()
        return None
    digest, _, payload = line.rstrip(b"\n").partition(b" ")
    if digest != hashlib.sha256(key + payload).hexdigest().encode():
        raise StopExportError(
            f"Corrupt progress record for stop {stop_id}. Start fresh with --stop-output csv."
        )
    row = json.loads(payload)
    if len(row) != width or row[:2] != [stop_id, stop_code]:
        raise StopExportError(
            f"Unexpected stop or columns in progress at {stop_id}. Restart with --stop-output csv."
        )
    return row


_StopResult = tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, dict[str, int]]


def _write_stop_csv(
    export: _StopCSV,
    points: gpd.GeoDataFrame,
    fields: list[str],
    analyze: Callable[[str, gpd.GeoDataFrame], _StopResult | None],
) -> None:
    """Stream one verified row per selected stop, redoing only unfinished work.

    Each progress line records the row and a checksum tied to this run's settings
    and input files. The CSV itself is never trusted as evidence of completion.
    """
    progress = export.progress
    columns = ["stop_id", "stop_code", "status", *(f"synthetic_{field}" for field in fields)]
    outcomes: Counter[str] = Counter()
    started = time.monotonic()
    reused = 0
    if export.resume:
        if progress.readline() != export.key:
            raise StopExportError(
                "Progress does not match the inputs or settings. Use the original inputs "
                "and settings or start fresh with --stop-output csv."
            )
    else:
        progress.truncate(0)
        progress.write(export.key)
        progress.flush()

    with export.pending.open("w", encoding="utf-8", newline="") as pending:
        writer = csv.writer(pending)
        writer.writerow(columns)
        for i, sid in enumerate(points["stop_id"]):
            code = points["stop_code"].iloc[i] if "stop_code" in points else ""
            code = "" if pd.isna(code) else str(code)
            row = _saved_stop(progress, export.key, sid, code, len(columns))
            if row is None:
                result = analyze(sid, points.iloc[[i]])
                if result is None:
                    row = [sid, code, "no_service_area", *([None] * len(fields))]
                else:
                    _, clipped, totals = result
                    status = "no_intersection" if clipped.empty else "ok"
                    row = [sid, code, status, *(totals[name] for name in columns[3:])]
                payload = json.dumps(row).encode()
                digest = hashlib.sha256(export.key + payload).hexdigest().encode()
                progress.write(digest + b" " + payload + b"\n")
                progress.flush()
            else:
                reused += 1
            writer.writerow(row)
            outcomes[str(row[2])] += 1
            if (i + 1) % 100 == 0 or i + 1 == len(points):
                logging.info(
                    "Stops %d/%d in %.1f s (%d reused): %s",
                    i + 1,
                    len(points),
                    time.monotonic() - started,
                    reused,
                    dict(outcomes),
                )
        if progress.read(1):
            raise StopExportError("Extra progress records. Restart with --stop-output csv.")


def do_stop_by_stop_analysis(
    trips: pd.DataFrame,
    stop_times: pd.DataFrame,
    routes_df: pd.DataFrame,
    stops_df: pd.DataFrame,
    demographics_gdf: gpd.GeoDataFrame,
    routes_to_include: list[str],
    routes_to_exclude: list[str],
    stop_ids_to_include: list[str],
    stop_ids_to_exclude: list[str],
    buffer_distance_mi: float,
    large_buffer_distance_mi: float,
    stop_ids_large_buffer: list[str],
    output_dir: str,
    synthetic_fields: list[str],
    *,
    service_area_method: str = "stop_buffer",
    shapes_df: Optional[pd.DataFrame] = None,
    ped_graph: Optional[nx.MultiGraph] = None,
    walk_time_min: float = 0.0,
    walk_speed_units_per_s: float = 0.0,
    isochrone_edge_buffer_ft: Optional[float] = None,
    isochrone_max_snap_ft: Optional[float] = None,
    express_route_ids: Optional[set[str]] = None,
    stop_csv: _StopCSV | None = None,
) -> None:
    """Compute a service area and demographic catchment for each stop.

    Each GTFS stop that survives the route, trip, and stop filters gets its own
    service area built with the selected ``service_area_method``, clipped
    against the demographic layer, and written to individual shapefile/Excel
    pairs. The ``"route_buffer"`` method is not meaningful for a single stop, so
    it is treated as ``"stop_buffer"`` here.

    With stop_csv, write one row per selected stop. A catchment without
    intersecting demographics has zero totals (no_intersection). A stop where
    no catchment could be built has blank totals (no_service_area).

    Otherwise export, for each stop_id S:
      - A shapefile named stop_S_service_buffer_data.shp
      - A summary Excel named stop_S_service_buffer_data.xlsx
    """
    logging.info("\n=== Stop-by-Stop Analysis (%s) ===", service_area_method)

    effective_method = service_area_method
    if effective_method == "route_buffer":
        logging.warning(
            "'route_buffer' is not meaningful per stop; using 'stop_buffer' for "
            "stop-by-stop analysis."
        )
        effective_method = "stop_buffer"

    final_routes_df = get_included_routes(routes_df, routes_to_include, routes_to_exclude)
    if final_routes_df.empty:
        if stop_csv:
            raise StopExportError("No routes remain. Check the route filters before exporting.")
        logging.info("No routes remain after route filters. Aborting stop-by-stop analysis.")
        return

    crs = _analysis_crs(demographics_gdf)
    stops_gdf = _stops_to_points_gdf(
        trips,
        stop_times,
        stops_df,
        final_routes_df,
        stop_ids_to_include,
        stop_ids_to_exclude,
        crs=crs,
        one_per_stop=stop_csv is not None,
    )
    if stops_gdf is None:
        if stop_csv:
            raise StopExportError("No stops remain. Check the service, route and stop filters.")
        logging.info("No stops remain after stop filters. Aborting stop-by-stop analysis.")
        return

    os.makedirs(output_dir, exist_ok=True)

    def analyze(stop_id_str: str, single_stop_gdf: gpd.GeoDataFrame) -> _StopResult | None:
        service_area_gdf = build_service_area_polygon(
            single_stop_gdf,
            method=effective_method,
            buffer_distance_mi=buffer_distance_mi,
            large_buffer_distance_mi=large_buffer_distance_mi,
            stop_ids_large_buffer=stop_ids_large_buffer,
            ped_graph=ped_graph,
            walk_time_min=walk_time_min,
            walk_speed_units_per_s=walk_speed_units_per_s,
            isochrone_edge_buffer_ft=isochrone_edge_buffer_ft,
            isochrone_max_snap_ft=isochrone_max_snap_ft,
            label=f"Stop {stop_id_str}",
        )
        if service_area_gdf is None or service_area_gdf.empty:
            logging.info("Could not build a service area for stop %s - skipping.", stop_id_str)
            return None

        clipped_result = clip_and_calculate_synthetic_fields(
            demographics_gdf, service_area_gdf, synthetic_fields, label=f"Stop {stop_id_str}"
        )
        synthetic_cols = _present_synthetic_cols(clipped_result, synthetic_fields)
        totals = clipped_result[synthetic_cols].sum().round(0)
        return service_area_gdf, clipped_result, {str(k): int(v) for k, v in totals.items()}

    if stop_csv:
        _write_stop_csv(stop_csv, stops_gdf, synthetic_fields, analyze)
        return

    unique_stops = stops_gdf.drop_duplicates(subset="stop_id")
    for i, stop_id_str in enumerate(unique_stops["stop_id"]):
        single_stop_gdf = unique_stops.iloc[[i]]
        result = analyze(stop_id_str, single_stop_gdf)
        if result is None:
            continue
        service_area_gdf, clipped_result, final_dict = result
        logging.info("\nStop %s totals:", stop_id_str)
        for col, val in final_dict.items():
            display_col = str(col).replace("synthetic_", "").replace("_", " ").title()
            logging.info("  Total Synthetic %s: %d", display_col, int(val))

        shp_path = os.path.join(output_dir, f"stop_{stop_id_str}_service_buffer_data.shp")
        clipped_result.to_file(shp_path)
        logging.info("Exported shapefile for stop %s: %s", stop_id_str, shp_path)

        xlsx_path = os.path.join(output_dir, f"stop_{stop_id_str}_service_buffer_data.xlsx")
        export_summary_to_excel(final_dict, xlsx_path)

        fig, ax = plt.subplots(figsize=(8, 8))
        try:
            service_area_gdf.plot(ax=ax, alpha=0.5, label=f"Stop {stop_id_str} Service Area")
            single_stop_gdf.plot(ax=ax, color="black", markersize=8, label="Stop")
            plt.title(f"Stop {stop_id_str} Service Area ({effective_method})")
            plt.legend()
            plt.show()
        finally:
            plt.close(fig)


def apply_fips_filter(
    demog_gdf: gpd.GeoDataFrame,
    fips_filter: list[str],
    fips_col: str = "FIPS",
) -> gpd.GeoDataFrame:
    """Filter *demog_gdf* by county FIPS codes.

    If *fips_col* is absent the function tries to derive it from the first
    column whose name starts with ``GEOID`` (block, tract, etc.), slicing the
    first 5 characters.  If that also fails, the filter is skipped with a
    warning.
    """
    if not fips_filter:
        logging.info("No FIPS filter provided; processing all features.")
        return demog_gdf

    if fips_col not in demog_gdf.columns:
        # attempt automatic derivation
        geo_cols = [c for c in demog_gdf.columns if c.lower().startswith("geoid")]
        if geo_cols:
            src = geo_cols[0]
            demog_gdf[fips_col] = demog_gdf[src].str[:5]
            logging.info("Derived %s from %s (first 5 chars) for FIPS filtering.", fips_col, src)
        else:
            logging.warning(
                "FIPS filter requested (%s) but no '%s' column or GEOID-like "
                "field found.  Skipping the filter.",
                fips_filter,
                fips_col,
            )
            return demog_gdf

    before = len(demog_gdf)
    demog_gdf = demog_gdf[demog_gdf[fips_col].isin(fips_filter)]
    logging.info(
        "Applied FIPS filter %s — %d → %d features.",
        fips_filter,
        before,
        len(demog_gdf),
    )
    return demog_gdf


# -----------------------------------------------------------------------------
# REUSABLE FUNCTIONS
# -----------------------------------------------------------------------------


# Canonical copy from utils/gtfs_helpers.py for reading literal GTFS identifiers.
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


def load_express_route_ids(
    inline_ids: Optional[Sequence[str]] = None,
    txt_path: Optional[str] = None,
) -> set[str]:
    """Resolve the set of express-route ``route_id`` values (see ``load_id_set``).

    Thin wrapper kept for readable call sites and backwards compatibility.
    """
    return load_id_set(inline_ids, txt_path, kind="express route")


# =============================================================================
# RUN LOG
# =============================================================================

RUN_LOG_FILENAME: Final[str] = "gtfs_service_demographics_runlog.txt"


def sha256_of_file(path: str) -> Optional[str]:
    """Return the SHA-256 hex digest of *path*, or None if unreadable."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


# Canonical version lives in utils/run_log.py — keep this copy in sync.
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
    """Build a best-effort config record from live module globals.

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


def _layer_files(label: str, path: str) -> list[tuple[str, str]]:
    """Return the ``(label, path)`` files that fingerprint a vector layer.

    A shapefile is fingerprinted by its .shp (geometry), .dbf (attributes),
    .prj (coordinate system), .shx (index), and .cpg (text encoding); any
    other path, such as a zipped shapefile, by the file itself.
    """
    root, ext = os.path.splitext(path)
    if ext.lower() != ".shp":
        return [(label, path)]
    files = [(f"{label} .shp", path)]
    for sidecar in (".dbf", ".prj", ".shx", ".cpg"):
        for candidate in (root + sidecar, root + sidecar.upper()):
            if os.path.isfile(candidate):
                files.append((f"{label} {sidecar}", candidate))
                break
    return files


def input_fingerprints(
    gtfs_input: str,
    demographics_path: str,
    pedestrian_network_path: Optional[str] = None,
    id_files: Sequence[tuple[str, str | Path | None]] = (),
    *,
    include_shapes: bool = True,
) -> List[str]:
    """Return SHA-256 fingerprint lines for the inputs a run read, for provenance.

    A folder GTFS input fingerprints each GTFS file the analysis reads
    (``shapes.txt`` only when read); a zipped feed fingerprints the archive.
    Layers are fingerprinted as :func:`_layer_files` describes.

    Args:
        gtfs_input: The GTFS feed folder or .zip actually used for this run.
        demographics_path: The demographics layer actually used for this run.
        pedestrian_network_path: The pedestrian network, when the isochrone
            method read one; otherwise None.
        id_files: ``(label, path)`` pairs for the route and stop ID text files;
            pairs whose path is empty or None are skipped.
        include_shapes: Fingerprint optional route geometry for modes that load it.

    Returns:
        Formatted "label: path" / "sha256: digest" line pairs for the run log.
    """
    targets: list[tuple[str, str]] = []
    if os.path.isdir(gtfs_input):
        for name in REQUIRED_GTFS_FILES:
            targets.append((f"GTFS {name}", os.path.join(gtfs_input, name)))
        shapes_path = os.path.join(gtfs_input, ROUTE_GEOMETRY_GTFS_FILE)
        if include_shapes and os.path.isfile(shapes_path):
            targets.append((f"GTFS {ROUTE_GEOMETRY_GTFS_FILE}", shapes_path))
    else:
        targets.append(("GTFS input", gtfs_input))
    targets += _layer_files("Demographics", demographics_path)
    if pedestrian_network_path:
        targets += _layer_files("Pedestrian network", pedestrian_network_path)
    targets += [(label, str(path)) for label, path in id_files if path]

    lines: list[str] = []
    for label, path in targets:
        digest = sha256_of_file(path)
        lines.append(f"{label}: {path}")
        lines.append(f"  sha256: {digest if digest else 'unreadable'}")
    return lines


def format_settings(rows: Sequence[tuple[str, object]]) -> List[str]:
    """Return ``(label, value)`` pairs as aligned ``label: value`` run-log lines."""
    width = max((len(label) for label, _ in rows), default=0) + 2
    return [f"{(label + ':').ljust(width)}{value}" for label, value in rows]


def _id_list(ids: Iterable[object], empty: str) -> str:
    """Return *ids* as sorted, comma-separated text, or *empty* if there are none."""
    items = sorted(str(i) for i in ids)
    return ", ".join(items) if items else empty


def write_run_log(
    output_dir: str | Path,
    effective_settings: Sequence[str],
    fingerprints: Sequence[str],
    *,
    filename: str = RUN_LOG_FILENAME,
) -> bool:
    """Write a run log of the configuration into *output_dir*.

    When the script's source is readable, the config block is captured
    verbatim. Otherwise (e.g. a Jupyter kernel with no __file__) it falls back
    to a live snapshot of the config globals so a run still produces a
    configuration record. The effective-settings section records the values
    actually used, which may come from CLI flags or ``run()`` arguments rather
    than the constants, and the route and stop IDs as resolved from any ID files.

    Args:
        output_dir: Directory the run log is written into (created if needed).
        effective_settings: Pre-formatted lines describing the resolved
            settings for this run.
        fingerprints: Pre-formatted input fingerprint lines (from
            :func:`input_fingerprints`).
        filename: Sidecar name for the requested output.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = Path(output_dir) / filename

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
        "GTFS SERVICE DEMOGRAPHICS RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output folder:    {output_dir}",
        f"Source script:    {source_label}",
        "",
        "-" * 72,
        "EFFECTIVE SETTINGS (constants, CLI flags, or run() arguments, as resolved)",
        "-" * 72,
        *effective_settings,
        "",
        "-" * 72,
        "INPUT FINGERPRINTS",
        "-" * 72,
        *fingerprints,
        "",
        "-" * 72,
        config_heading,
        "-" * 72,
        config_text,
        "=" * 72,
    ]

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if log_path.suffix != ".partial":
            logging.info("Run log saved to '%s'.", log_path)
        return True
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False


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


def run(
    analysis_mode: str | None = None,
    service_area_method: str | None = None,
    gtfs_data_path: str | Path | None = None,
    demographics_shp_path: str | Path | None = None,
    output_directory: str | Path | None = None,
    pedestrian_network_path: str | Path | None = None,
    service_ids_to_include: Sequence[str] | None = None,
    routes_to_include: Sequence[str] | None = None,
    routes_to_exclude: Sequence[str] | None = None,
    stop_ids_to_include: Sequence[str] | None = None,
    stop_ids_to_exclude: Sequence[str] | None = None,
    buffer_distance: float | None = None,
    express_origin_buffer_distance: float | None = None,
    express_origin_stop_ids: Sequence[str] | None = None,
    express_origin_stops_file: str | Path | None = None,
    isochrone_walk_time_min: float | None = None,
    walk_speed_mph: float | None = None,
    isochrone_edge_buffer_ft: float | None = None,
    isochrone_max_snap_ft: float | None = None,
    fips_filter: Sequence[str] | None = None,
    crs_epsg_code: int | None = None,
    express_route_ids: Sequence[str] | None = None,
    express_routes_file: str | Path | None = None,
    express_origin_advisory: bool | None = None,
    express_origin_jobs_field: str | None = None,
    express_origin_jobs_threshold: float | None = None,
    express_unidirectional_route_ids: Sequence[str] | None = None,
    express_unidirectional_routes_file: str | Path | None = None,
    express_bidirectional_route_ids: Sequence[str] | None = None,
    express_bidirectional_routes_file: str | Path | None = None,
    express_zero_origin_employment: bool | None = None,
    express_zero_destination_population: bool | None = None,
    express_employment_fields: Sequence[str] | None = None,
    stop_output: str | None = None,
) -> None:
    """Run the catchment-area analysis.

    Unset args fall back to the CONFIGURATION block at the top of this file, so
    ``m.GTFS_PATH = ...; m.run()`` works after a plain import. The structural
    settings ``SYNTHETIC_FIELDS``, ``REQUIRED_GTFS_FILES``, and
    ``ROUTE_GEOMETRY_GTFS_FILE`` are always read from the config block.
    """
    analysis_mode = ANALYSIS_MODE if analysis_mode is None else analysis_mode
    stop_output = STOP_OUTPUT if stop_output is None else stop_output
    service_area_method = (
        SERVICE_AREA_METHOD if service_area_method is None else service_area_method
    )
    gtfs_data_path = GTFS_PATH if gtfs_data_path is None else gtfs_data_path
    demographics_shp_path = (
        DEMOGRAPHICS_SHP_PATH if demographics_shp_path is None else demographics_shp_path
    )
    output_directory = OUTPUT_DIRECTORY if output_directory is None else output_directory
    pedestrian_network_path = (
        PEDESTRIAN_NETWORK_PATH if pedestrian_network_path is None else pedestrian_network_path
    )
    service_ids_to_include = list(
        SERVICE_IDS_TO_INCLUDE if service_ids_to_include is None else service_ids_to_include
    )
    routes_to_include = list(ROUTES_TO_INCLUDE if routes_to_include is None else routes_to_include)
    routes_to_exclude = list(ROUTES_TO_EXCLUDE if routes_to_exclude is None else routes_to_exclude)
    stop_ids_to_include = list(
        STOP_IDS_TO_INCLUDE if stop_ids_to_include is None else stop_ids_to_include
    )
    stop_ids_to_exclude = list(
        STOP_IDS_TO_EXCLUDE if stop_ids_to_exclude is None else stop_ids_to_exclude
    )
    buffer_distance = BUFFER_DISTANCE if buffer_distance is None else buffer_distance
    express_origin_buffer_distance = (
        EXPRESS_ORIGIN_BUFFER_DISTANCE
        if express_origin_buffer_distance is None
        else express_origin_buffer_distance
    )
    express_origin_stop_ids = list(
        EXPRESS_ORIGIN_STOP_IDS if express_origin_stop_ids is None else express_origin_stop_ids
    )
    express_origin_stops_file = (
        EXPRESS_ORIGIN_STOPS_FILE
        if express_origin_stops_file is None
        else express_origin_stops_file
    )
    isochrone_walk_time_min = (
        ISOCHRONE_WALK_TIME_MIN if isochrone_walk_time_min is None else isochrone_walk_time_min
    )
    walk_speed_mph = WALK_SPEED_MPH if walk_speed_mph is None else walk_speed_mph
    isochrone_edge_buffer_ft = (
        ISOCHRONE_EDGE_BUFFER_FT if isochrone_edge_buffer_ft is None else isochrone_edge_buffer_ft
    )
    isochrone_max_snap_ft = (
        ISOCHRONE_MAX_SNAP_FT if isochrone_max_snap_ft is None else isochrone_max_snap_ft
    )
    fips_filter = list(FIPS_FILTER if fips_filter is None else fips_filter)
    crs_epsg_code = CRS_EPSG_CODE if crs_epsg_code is None else crs_epsg_code
    express_route_ids = list(EXPRESS_ROUTE_IDS if express_route_ids is None else express_route_ids)
    express_routes_file = (
        EXPRESS_ROUTES_FILE if express_routes_file is None else express_routes_file
    )
    express_unidirectional_route_ids = list(
        EXPRESS_UNIDIRECTIONAL_ROUTE_IDS
        if express_unidirectional_route_ids is None
        else express_unidirectional_route_ids
    )
    express_unidirectional_routes_file = (
        EXPRESS_UNIDIRECTIONAL_ROUTES_FILE
        if express_unidirectional_routes_file is None
        else express_unidirectional_routes_file
    )
    express_bidirectional_route_ids = list(
        EXPRESS_BIDIRECTIONAL_ROUTE_IDS
        if express_bidirectional_route_ids is None
        else express_bidirectional_route_ids
    )
    express_bidirectional_routes_file = (
        EXPRESS_BIDIRECTIONAL_ROUTES_FILE
        if express_bidirectional_routes_file is None
        else express_bidirectional_routes_file
    )
    # Union each inline list with its optional .txt. Unidirectional and
    # bidirectional express routes both count as "express" (the service_type
    # label + wide origin buffer + advisory); the legacy direction-agnostic list
    # is folded in as bidirectional (symmetric). Only the unidirectional set
    # drives directional accounting. Origin stop ids drive the drive-access buffer.
    unidirectional_route_id_set = load_id_set(
        express_unidirectional_route_ids,
        str(express_unidirectional_routes_file) if express_unidirectional_routes_file else None,
        kind="unidirectional express route",
    )
    bidirectional_route_id_set = load_id_set(
        express_bidirectional_route_ids,
        str(express_bidirectional_routes_file) if express_bidirectional_routes_file else None,
        kind="bidirectional express route",
    )
    conflicting_express = unidirectional_route_id_set & bidirectional_route_id_set
    if conflicting_express:
        logging.warning(
            "Route id(s) %s are in both the unidirectional and bidirectional express "
            "lists; treating them as unidirectional.",
            sorted(conflicting_express),
        )
    express_route_id_set = (
        load_express_route_ids(
            express_route_ids,
            str(express_routes_file) if express_routes_file else None,
        )
        | unidirectional_route_id_set
        | bidirectional_route_id_set
    )
    express_origin_stop_id_set = load_id_set(
        express_origin_stop_ids,
        str(express_origin_stops_file) if express_origin_stops_file else None,
        kind="express origin stop",
    )
    express_origin_advisory = (
        EXPRESS_ORIGIN_ADVISORY if express_origin_advisory is None else express_origin_advisory
    )
    express_origin_jobs_field = (
        EXPRESS_ORIGIN_JOBS_FIELD
        if express_origin_jobs_field is None
        else express_origin_jobs_field
    )
    express_origin_jobs_threshold = (
        EXPRESS_ORIGIN_JOBS_SHARE_THRESHOLD
        if express_origin_jobs_threshold is None
        else express_origin_jobs_threshold
    )
    express_zero_origin_employment = (
        EXPRESS_ZERO_ORIGIN_EMPLOYMENT
        if express_zero_origin_employment is None
        else express_zero_origin_employment
    )
    express_zero_destination_population = (
        EXPRESS_ZERO_DESTINATION_POPULATION
        if express_zero_destination_population is None
        else express_zero_destination_population
    )
    express_employment_fields = list(
        EXPRESS_EMPLOYMENT_FIELDS
        if express_employment_fields is None
        else express_employment_fields
    )

    stop_csv = None
    try:
        # --------------------------------------------------------------
        # 0) VALIDATE SERVICE-AREA METHOD AND CRS
        # --------------------------------------------------------------
        service_area_method = service_area_method.lower()
        valid_methods = {"stop_buffer", "route_buffer", "isochrone"}
        if service_area_method not in valid_methods:
            raise ValueError(
                f"Invalid SERVICE_AREA_METHOD: {service_area_method!r}. "
                f"Choose one of {sorted(valid_methods)}."
            )
        analysis_crs = validate_projected_crs(crs_epsg_code)
        mode = analysis_mode.lower()
        if stop_output not in ("individual", "csv", "resume-csv"):
            raise StopExportError(f"Invalid STOP_OUTPUT: {stop_output!r}.")
        if stop_output != "individual" and mode != "stop":
            raise StopExportError("CSV totals require --analysis-mode stop.")

        requested_method = service_area_method
        if stop_output != "individual":
            if (
                not re.fullmatch(r"[\w-][\w.-]*\.csv", STOP_CSV_FILENAME, re.IGNORECASE)
                or STOP_CSV_FILENAME.casefold() == "express_origin_candidates.csv"
            ):
                raise StopExportError(
                    "Set STOP_CSV_FILENAME to a plain .csv filename. "
                    "The name express_origin_candidates.csv is reserved for the advisory."
                )
            if requested_method == "route_buffer":
                logging.warning("Using stop_buffer because route_buffer needs a whole route.")
                service_area_method = "stop_buffer"

        def fingerprints() -> list[str]:
            return input_fingerprints(
                str(gtfs_data_path),
                str(demographics_shp_path),
                str(pedestrian_network_path) if service_area_method == "isochrone" else None,
                id_files=[
                    ("Express routes file", express_routes_file),
                    ("Unidirectional express routes file", express_unidirectional_routes_file),
                    ("Bidirectional express routes file", express_bidirectional_routes_file),
                    ("Express origin stops file", express_origin_stops_file),
                ],
                include_shapes=stop_output == "individual",
            )

        # Check both ends of a long export so a change during the run cannot
        # bless rows computed from an earlier input with the new file's hash.
        inputs: list[str] = []
        if stop_output != "individual":
            inputs = fingerprints()
            if "  sha256: unreadable" in inputs:
                source = inputs[inputs.index("  sha256: unreadable") - 1]
                raise StopExportError(f"Cannot verify {source}. Check the path and permissions.")
            identity = (
                "stop-csv-v2",
                inputs,
                requested_method,
                service_area_method,
                crs_epsg_code,
                service_ids_to_include,
                routes_to_include,
                routes_to_exclude,
                stop_ids_to_include,
                stop_ids_to_exclude,
                fips_filter,
                SYNTHETIC_FIELDS,
                buffer_distance,
                express_origin_buffer_distance,
                sorted(express_origin_stop_id_set),
                isochrone_walk_time_min,
                walk_speed_mph,
                isochrone_edge_buffer_ft,
                isochrone_max_snap_ft,
            )
            key = hashlib.sha256(json.dumps(identity).encode()).hexdigest().encode() + b"\n"
            path = Path(output_directory) / STOP_CSV_FILENAME
            resume = stop_output == "resume-csv"
            journal = _lock_stop_progress(path.with_suffix(".progress"), resume)
            stop_csv = _StopCSV(path, resume, key, journal)
            staged_log = stop_csv.log.with_suffix(".txt.partial")
            if stop_csv.pending.is_symlink() or staged_log.is_symlink():
                raise StopExportError("Choose an output folder without linked temporary files.")

        # --------------------------------------------------------------
        # 1) LOAD GTFS
        # --------------------------------------------------------------
        if stop_csv:
            # GTFS identifiers can literally be NA, NULL or NaN. Only empty cells are missing.
            gtfs_raw: dict[str, pd.DataFrame] = {}
            for name in REQUIRED_GTFS_FILES:
                with open_gtfs_file(gtfs_data_path, name) as source_file:
                    gtfs_raw[Path(name).stem] = pd.read_csv(
                        source_file,
                        dtype=str,
                        keep_default_na=False,
                        na_values=[""],
                        low_memory=False,
                    )
        else:
            gtfs_raw = load_gtfs_data(
                str(gtfs_data_path),
                files=REQUIRED_GTFS_FILES,
                dtype=str,  # keep everything as strings
            )
        trips = gtfs_raw["trips"]
        stop_times = gtfs_raw["stop_times"]
        routes_df = gtfs_raw["routes"]
        stops_df = gtfs_raw["stops"]

        # Distance distortion of the analysis CRS at the feed's own location.
        if {"stop_lat", "stop_lon"} <= set(stops_df.columns):
            stop_lon = pd.to_numeric(stops_df["stop_lon"], errors="coerce").median()
            stop_lat = pd.to_numeric(stops_df["stop_lat"], errors="coerce").median()
            if pd.notna(stop_lon) and pd.notna(stop_lat):
                warn_if_distorted_crs(analysis_crs, float(stop_lon), float(stop_lat))

        # Route geometry from shapes.txt — required for the "route_buffer"
        # method, optional otherwise. Loaded opportunistically, through
        # load_gtfs_data so a zipped feed is read the same way as a folder.
        shapes_df: Optional[pd.DataFrame] = None
        if not stop_csv:
            try:
                shapes_df = load_gtfs_data(
                    str(gtfs_data_path), files=[ROUTE_GEOMETRY_GTFS_FILE], dtype=str
                )[ROUTE_GEOMETRY_GTFS_FILE.replace(".txt", "")]
            except OSError as exc:
                if service_area_method == "route_buffer":
                    logging.warning(
                        "SERVICE_AREA_METHOD is 'route_buffer' but %s was not found in %s (%s); "
                        "the analysis will fall back to stop buffers.",
                        ROUTE_GEOMETRY_GTFS_FILE,
                        gtfs_data_path,
                        exc,
                    )

        # --------------------------------------------------------------
        # 1b) PEDESTRIAN NETWORK (only for the "isochrone" method)
        # --------------------------------------------------------------
        ped_graph: Optional[nx.MultiGraph] = None
        # Walking speed expressed in projected-CRS units per second.
        walk_speed_units_per_s = walk_speed_mph * crs_units_per_mile(analysis_crs) / 3_600.0
        if service_area_method == "isochrone":
            ped_path = Path(pedestrian_network_path)
            if not ped_path.is_file():
                raise FileNotFoundError(
                    f"Pedestrian network shapefile not found: {ped_path}. "
                    "It is required for the 'isochrone' method."
                )
            centerlines = (
                load_shapefile(str(ped_path))
                if str(ped_path).lower().endswith(".zip")
                else gpd.read_file(ped_path)
            ).to_crs(epsg=crs_epsg_code)
            ped_graph, _ = build_pedestrian_time_network(
                centerlines, walk_speed=walk_speed_units_per_s
            )

        # --------------------------------------------------------------
        # 2) SERVICE-DAY FILTER
        # --------------------------------------------------------------
        # calendar.txt is logged in full so the user can confirm (or pick) the
        # service_id; a requested service_id with no trips stops the run cleanly.
        log_service_calendar(gtfs_raw["calendar"])
        trips = select_trips_by_service(
            trips, service_ids_to_include, default_service_ids=_DEFAULT_SERVICE_IDS
        )

        # --------------------------------------------------------------
        # 3) DEMOGRAPHICS LAYER
        # --------------------------------------------------------------
        demographics_path = Path(demographics_shp_path)
        if not demographics_path.is_file():
            raise FileNotFoundError(f"Demographics shapefile not found: {demographics_path}")

        demographics_gdf = (
            load_shapefile(str(demographics_path))
            if str(demographics_path).lower().endswith(".zip")
            else gpd.read_file(demographics_path)
        )
        demographics_gdf = apply_fips_filter(demographics_gdf, fips_filter)
        demographics_gdf = demographics_gdf.to_crs(epsg=crs_epsg_code)
        # Original areas are measured once, here, from the full projected polygons
        # (replacing any the input carried); every clip below keeps them.
        demographics_gdf = prepare_source_areas(demographics_gdf)
        synthetic_fields = available_synthetic_fields(demographics_gdf, SYNTHETIC_FIELDS)

        # --------------------------------------------------------------
        # 3b) EXPRESS-ORIGIN ADVISORY (optional, non-fatal)
        # --------------------------------------------------------------
        # Suggest which express-route stops look like origins, for review. It
        # must never break the real analysis, so failures are logged and ignored.
        if express_origin_advisory and express_route_id_set:
            try:
                suggest_express_origin_stops(
                    trips,
                    stop_times,
                    routes_df,
                    stops_df,
                    demographics_gdf,
                    express_route_ids=express_route_id_set,
                    buffer_distance_mi=buffer_distance,
                    jobs_field=express_origin_jobs_field,
                    threshold=express_origin_jobs_threshold,
                    output_dir=str(output_directory),
                )
            except Exception:  # noqa: BLE001 — advisory must not abort the analysis
                logging.warning("Express-origin advisory failed; continuing.", exc_info=True)

        # --------------------------------------------------------------
        # 4) ANALYSIS DISPATCH
        # --------------------------------------------------------------
        # Shared positional arguments for all three analysis modes. Kwargs are
        # passed literally (not via a dict) so the static type checker keeps each
        # parameter's type. Directional accounting is a route-mode concept, so
        # only that analyzer additionally receives those settings.
        common_args = (
            trips,
            stop_times,
            routes_df,
            stops_df,
            demographics_gdf,
            routes_to_include,
            routes_to_exclude,
            stop_ids_to_include,
            stop_ids_to_exclude,
            buffer_distance,
            express_origin_buffer_distance,
            sorted(express_origin_stop_id_set),
            str(output_directory),
            synthetic_fields,
        )
        if mode == "route":
            do_route_by_route_analysis(
                *common_args,
                service_area_method=service_area_method,
                shapes_df=shapes_df,
                ped_graph=ped_graph,
                walk_time_min=isochrone_walk_time_min,
                walk_speed_units_per_s=walk_speed_units_per_s,
                isochrone_edge_buffer_ft=isochrone_edge_buffer_ft,
                isochrone_max_snap_ft=isochrone_max_snap_ft,
                express_route_ids=express_route_id_set,
                unidirectional_route_ids=unidirectional_route_id_set,
                employment_fields=express_employment_fields,
                zero_origin_employment=express_zero_origin_employment,
                zero_destination_population=express_zero_destination_population,
            )
        elif mode in ("network", "stop"):
            analyzer = (
                do_network_analysis
                if mode == "network"
                else partial(do_stop_by_stop_analysis, stop_csv=stop_csv)
            )
            analyzer(
                *common_args,
                service_area_method=service_area_method,
                shapes_df=shapes_df,
                ped_graph=ped_graph,
                walk_time_min=isochrone_walk_time_min,
                walk_speed_units_per_s=walk_speed_units_per_s,
                isochrone_edge_buffer_ft=isochrone_edge_buffer_ft,
                isochrone_max_snap_ft=isochrone_max_snap_ft,
                express_route_ids=express_route_id_set,
            )
        else:
            raise ValueError(f"Invalid ANALYSIS_MODE: {analysis_mode}")

        # --------------------------------------------------------------
        # 5) RUN LOG
        # --------------------------------------------------------------
        # Route and stop ID sets are recorded as resolved: the config block
        # records only the ID-file paths, and those files could be edited later.
        settings: list[tuple[str, object]] = [
            ("Analysis mode", mode),
            ("Service-area method", service_area_method),
            ("GTFS input", gtfs_data_path),
            ("Demographics layer", demographics_shp_path),
            ("Output directory", output_directory),
            ("Analysis CRS", f"EPSG:{crs_epsg_code} ({analysis_crs.name})"),
            ("Service IDs", _id_list(service_ids_to_include, "all (every trip, all days)")),
            ("Routes kept", _id_list(routes_to_include, "all")),
            ("Routes dropped", _id_list(routes_to_exclude, "none")),
            ("Stops kept", _id_list(stop_ids_to_include, "all")),
            ("Stops dropped", _id_list(stop_ids_to_exclude, "none")),
            ("FIPS filter", _id_list(fips_filter, "none")),
            ("Demographic features", f"{len(demographics_gdf):,} (after the FIPS filter)"),
            ("Fields allocated", ", ".join(synthetic_fields)),
            (
                "Fields unavailable",
                ", ".join(f for f in SYNTHETIC_FIELDS if f not in synthetic_fields) or "none",
            ),
        ]
        if service_area_method == "isochrone":
            settings += [
                ("Pedestrian network", pedestrian_network_path),
                ("Walk time (min)", isochrone_walk_time_min),
                ("Walk speed (mph)", walk_speed_mph),
                ("Edge buffer (ft)", isochrone_edge_buffer_ft),
                ("Max snap (ft)", isochrone_max_snap_ft),
            ]
        else:
            settings.append(("Buffer distance (mi)", buffer_distance))
        if service_area_method == "route_buffer":
            settings.append(
                (
                    "Route geometry",
                    f"{ROUTE_GEOMETRY_GTFS_FILE} found"
                    if shapes_df is not None
                    else f"{ROUTE_GEOMETRY_GTFS_FILE} not found; stop buffers used",
                )
            )
        settings += [
            ("Express routes", _id_list(express_route_id_set, "none")),
            ("Express origin stops", _id_list(express_origin_stop_id_set, "none")),
        ]
        if express_route_id_set:
            settings += [
                ("  Unidirectional", _id_list(unidirectional_route_id_set, "none")),
                ("  Bidirectional", _id_list(bidirectional_route_id_set, "none")),
                ("  Origin buffer (mi)", express_origin_buffer_distance),
                ("  Zero origin employment", express_zero_origin_employment),
                ("  Zero destination population", express_zero_destination_population),
                ("  Employment fields", ", ".join(express_employment_fields) or "none"),
                (
                    "  Origin advisory",
                    f"{'on' if express_origin_advisory else 'off'} "
                    f"({express_origin_jobs_field} below {express_origin_jobs_threshold} "
                    "of the route's job-richest stop)",
                ),
            ]
        input_log = fingerprints()
        log_name = RUN_LOG_FILENAME
        if stop_csv:
            if inputs != input_log:
                # Invalidate the header even if the original files are restored later.
                stop_csv.progress.seek(0)
                stop_csv.progress.write(b"!")
                raise StopExportError(
                    "An input changed during the export. Check the files, then restart "
                    "with --stop-output csv."
                )
            if requested_method != service_area_method:
                settings.append(("Requested service-area method", requested_method))
            log_name = stop_csv.log.with_suffix(".txt.partial").name
            settings += [
                ("Stop output", stop_output),
                ("Consolidated CSV", stop_csv.path),
                ("CSV SHA-256", sha256_of_file(str(stop_csv.pending))),
            ]
            if not express_route_id_set:
                settings.append(("Origin buffer (mi)", express_origin_buffer_distance))
        log_ok = write_run_log(
            output_directory,
            effective_settings=format_settings(settings),
            fingerprints=input_log,
            filename=log_name,
        )
        if not log_ok and REQUIRE_RUN_LOG:
            raise RuntimeError(
                f"Run log could not be written to '{output_directory}', so this run's outputs "
                "there have no configuration record. Set REQUIRE_RUN_LOG = False to suppress "
                "this error when a sidecar file is genuinely impossible."
            )

        if stop_csv:
            stop_csv.publish(log_ok)
            if log_ok:
                logging.info("Run log saved to '%s'.", stop_csv.log)
            logging.info("Exported stop totals: %s", stop_csv.path)
        logging.info("\nAnalysis completed successfully.")

    except ServiceSelectionError as exc:
        # A configuration problem, not a crash: report the fix without a traceback.
        logging.error("%s", exc)
        raise
    except (AllocationInputError, ServiceAreaGeometryError, StopExportError) as exc:
        # Bad input data or geometry: the message names what to fix, so no traceback.
        logging.error("Analysis stopped: %s", exc)
        raise
    except Exception:
        # Re-raise after logging: a swallowed error here exits 0 and looks
        # identical to "legitimately produced nothing" to a calling script or
        # pipeline, which is what once hid a missing-demographics-input chain.
        logging.error("Analysis terminated due to an error", exc_info=True)
        raise
    finally:
        if stop_csv:
            stop_csv.progress.close()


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
    """Parse command-line arguments, defaulting to the CONFIGURATION block.

    The structural ``SYNTHETIC_FIELDS`` list stays in the config block.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Estimate demographics within a GTFS-derived service area. Defaults come "
            "from the CONFIGURATION block at the top of this file; SYNTHETIC_FIELDS "
            "stays in the config block."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--analysis-mode",
        default=ANALYSIS_MODE,
        choices=("network", "route", "stop"),
        help="How results are grouped.",
    )
    parser.add_argument(
        "--stop-output",
        default=STOP_OUTPUT,
        choices=("individual", "csv", "resume-csv"),
        help="Stop mode: individual files and plots, one fresh CSV, or a CSV rebuilt from "
        "verified progress in the same output directory.",
    )
    parser.add_argument(
        "--service-area-method",
        default=SERVICE_AREA_METHOD,
        choices=("stop_buffer", "route_buffer", "isochrone"),
        help="How each catchment polygon is built.",
    )
    parser.add_argument("--gtfs-path", default=GTFS_PATH, help="GTFS feed folder or .zip.")
    parser.add_argument(
        "--demographics-shp", default=DEMOGRAPHICS_SHP_PATH, help="Demographics shapefile."
    )
    parser.add_argument("--output-dir", default=OUTPUT_DIRECTORY, help="Output directory.")
    parser.add_argument(
        "--pedestrian-network",
        default=PEDESTRIAN_NETWORK_PATH,
        help="Pedestrian centerline shapefile (isochrone method only).",
    )
    parser.add_argument(
        "--service-ids",
        nargs="*",
        default=SERVICE_IDS_TO_INCLUDE,
        metavar="SERVICE_ID",
        help="GTFS service_id(s) of the service day to analyze; the flag with no values "
        "uses every trip.",
    )
    parser.add_argument(
        "--routes-include",
        nargs="*",
        default=ROUTES_TO_INCLUDE,
        metavar="ROUTE_ID",
        help="Only these routes (empty = all).",
    )
    parser.add_argument(
        "--routes-exclude",
        nargs="*",
        default=ROUTES_TO_EXCLUDE,
        metavar="ROUTE_ID",
        help="Drop these routes.",
    )
    parser.add_argument(
        "--stops-include",
        nargs="*",
        default=STOP_IDS_TO_INCLUDE,
        metavar="STOP_ID",
        help="Only these stops (empty = all).",
    )
    parser.add_argument(
        "--stops-exclude",
        nargs="*",
        default=STOP_IDS_TO_EXCLUDE,
        metavar="STOP_ID",
        help="Drop these stops.",
    )
    parser.add_argument(
        "--buffer-distance",
        type=float,
        default=BUFFER_DISTANCE,
        help="Standard buffer distance in miles.",
    )
    parser.add_argument(
        "--express-origin-buffer-distance",
        type=float,
        default=EXPRESS_ORIGIN_BUFFER_DISTANCE,
        help="Drive-access buffer distance in miles for express origin stops.",
    )
    parser.add_argument(
        "--express-origin-stops",
        nargs="*",
        default=EXPRESS_ORIGIN_STOP_IDS,
        metavar="STOP_ID",
        help="Express origin (park-and-ride) stop_ids that use the drive-access "
        "buffer (stop_buffer method only).",
    )
    parser.add_argument(
        "--express-origin-stops-file",
        default=EXPRESS_ORIGIN_STOPS_FILE,
        help="Path to a text file of express origin stop_ids, one per line ('#' comments).",
    )
    parser.add_argument(
        "--express-origin-advisory",
        action=argparse.BooleanOptionalAction,
        default=EXPRESS_ORIGIN_ADVISORY,
        help="Suggest likely express origin stops from nearby jobs (when express routes are set).",
    )
    parser.add_argument(
        "--express-origin-jobs-field",
        default=EXPRESS_ORIGIN_JOBS_FIELD,
        help="Demographics column holding job counts for the express-origin advisory.",
    )
    parser.add_argument(
        "--express-origin-jobs-threshold",
        type=float,
        default=EXPRESS_ORIGIN_JOBS_SHARE_THRESHOLD,
        help="Flag a stop when its nearby jobs fall below this fraction of its route's max.",
    )
    parser.add_argument(
        "--isochrone-walk-time",
        type=float,
        default=ISOCHRONE_WALK_TIME_MIN,
        help="Walk-time budget in minutes (isochrone method).",
    )
    parser.add_argument(
        "--walk-speed-mph",
        type=float,
        default=WALK_SPEED_MPH,
        help="Assumed pedestrian walking speed.",
    )
    parser.add_argument(
        "--isochrone-edge-buffer",
        type=float,
        default=ISOCHRONE_EDGE_BUFFER_FT,
        help="Buffer (feet) around reachable pedestrian segments (isochrone method).",
    )
    parser.add_argument(
        "--isochrone-max-snap",
        type=float,
        default=ISOCHRONE_MAX_SNAP_FT,
        help="Farthest (feet) a stop may sit from the pedestrian network (isochrone method).",
    )
    parser.add_argument(
        "--fips",
        nargs="*",
        default=FIPS_FILTER,
        metavar="FIPS",
        help="Demographics FIPS codes to keep (empty = all).",
    )
    parser.add_argument(
        "--crs-epsg",
        type=int,
        default=CRS_EPSG_CODE,
        help="Projected EPSG code (any linear unit) for buffers and areas.",
    )
    parser.add_argument(
        "--express-routes",
        nargs="*",
        default=EXPRESS_ROUTE_IDS,
        metavar="ROUTE_ID",
        help="route_id values to label 'express' in route mode.",
    )
    parser.add_argument(
        "--express-routes-file",
        default=EXPRESS_ROUTES_FILE,
        help="Path to a text file of express route_ids, one per line ('#' comments). "
        "Direction-agnostic; treated as bidirectional (symmetric) accounting.",
    )
    parser.add_argument(
        "--express-unidirectional-routes",
        nargs="*",
        default=EXPRESS_UNIDIRECTIONAL_ROUTE_IDS,
        metavar="ROUTE_ID",
        help="route_id values for unidirectional (commuter) express routes, which get "
        "directional accounting in route mode.",
    )
    parser.add_argument(
        "--express-unidirectional-routes-file",
        default=EXPRESS_UNIDIRECTIONAL_ROUTES_FILE,
        help="Path to a text file of unidirectional express route_ids, one per line.",
    )
    parser.add_argument(
        "--express-bidirectional-routes",
        nargs="*",
        default=EXPRESS_BIDIRECTIONAL_ROUTE_IDS,
        metavar="ROUTE_ID",
        help="route_id values for bidirectional express routes (symmetric accounting).",
    )
    parser.add_argument(
        "--express-bidirectional-routes-file",
        default=EXPRESS_BIDIRECTIONAL_ROUTES_FILE,
        help="Path to a text file of bidirectional express route_ids, one per line.",
    )
    parser.add_argument(
        "--express-zero-origin-employment",
        action=argparse.BooleanOptionalAction,
        default=EXPRESS_ZERO_ORIGIN_EMPLOYMENT,
        help="Zero employment counted at the origin (park-and-ride) end of "
        "unidirectional express routes.",
    )
    parser.add_argument(
        "--express-zero-destination-population",
        action=argparse.BooleanOptionalAction,
        default=EXPRESS_ZERO_DESTINATION_POPULATION,
        help="Zero population counted at the destination (CBD) end of unidirectional "
        "express routes.",
    )
    parser.add_argument(
        "--express-employment-fields",
        nargs="*",
        default=EXPRESS_EMPLOYMENT_FIELDS,
        metavar="FIELD",
        help="SYNTHETIC_FIELDS that are employment counts, attributed to the destination "
        "end of unidirectional express routes.",
    )
    parser.add_argument(
        "--log-level",
        default=logging.getLevelName(LOG_LEVEL),
        help="DEBUG / INFO / WARNING / ERROR.",
    )
    return parser.parse_args(notebook_safe_argv(argv))


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point. Defaults fall back to the CONFIGURATION block.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders or a requested service_id
        has no trips in the feed.
    """
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), LOG_LEVEL),
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if args.stop_output != "individual" and args.analysis_mode != "stop":
        logging.error("CSV totals require --analysis-mode stop.")
        return 2
    if (
        str(args.gtfs_path) == GTFS_PATH
        or str(args.demographics_shp) == DEMOGRAPHICS_SHP_PATH
        or str(args.output_dir) == OUTPUT_DIRECTORY
    ):
        logging.warning(
            "GTFS_PATH, DEMOGRAPHICS_SHP_PATH, and/or OUTPUT_DIRECTORY are still set to "
            "their default placeholder values. Update the CONFIGURATION section (or pass "
            "--gtfs-path/--demographics-shp/--output-dir) before running."
        )
        return 2
    try:
        run(
            analysis_mode=args.analysis_mode,
            stop_output=args.stop_output,
            service_area_method=args.service_area_method,
            gtfs_data_path=args.gtfs_path,
            demographics_shp_path=args.demographics_shp,
            output_directory=args.output_dir,
            pedestrian_network_path=args.pedestrian_network,
            service_ids_to_include=args.service_ids,
            routes_to_include=args.routes_include,
            routes_to_exclude=args.routes_exclude,
            stop_ids_to_include=args.stops_include,
            stop_ids_to_exclude=args.stops_exclude,
            buffer_distance=args.buffer_distance,
            express_origin_buffer_distance=args.express_origin_buffer_distance,
            express_origin_stop_ids=args.express_origin_stops,
            express_origin_stops_file=args.express_origin_stops_file,
            isochrone_walk_time_min=args.isochrone_walk_time,
            walk_speed_mph=args.walk_speed_mph,
            isochrone_edge_buffer_ft=args.isochrone_edge_buffer,
            isochrone_max_snap_ft=args.isochrone_max_snap,
            fips_filter=args.fips,
            crs_epsg_code=args.crs_epsg,
            express_route_ids=args.express_routes,
            express_routes_file=args.express_routes_file,
            express_origin_advisory=args.express_origin_advisory,
            express_origin_jobs_field=args.express_origin_jobs_field,
            express_origin_jobs_threshold=args.express_origin_jobs_threshold,
            express_unidirectional_route_ids=args.express_unidirectional_routes,
            express_unidirectional_routes_file=args.express_unidirectional_routes_file,
            express_bidirectional_route_ids=args.express_bidirectional_routes,
            express_bidirectional_routes_file=args.express_bidirectional_routes_file,
            express_zero_origin_employment=args.express_zero_origin_employment,
            express_zero_destination_population=args.express_zero_destination_population,
            express_employment_fields=args.express_employment_fields,
        )
    except ServiceSelectionError:
        # run() already logged which service_ids exist; a configuration error.
        return 2
    except Exception:
        # run() already logged the traceback; exit non-zero so a calling process
        # records a real failure instead of "produced no tables".
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    # Strict parsing; in a notebook, notebook_safe_argv() keeps the kernel's
    # injected argv away from argparse so the CONFIG block stays in charge.
    raise SystemExit(main())
