"""Compute service-area demographics from transit stops.

Builds stop buffers (from GTFS or a point FC), dissolves to service areas,
clips a demographics layer, and produces area-weighted counts for equity and
employment metrics. Supports whole-network and per-route runs and optional CSV
and feature exports.

Workflow:
  1) Create stops layer (GTFS filter by service_id and route_short_name, or
     shapefile).
  2) Copy the demographics layer to a verified copy in a private local geodatabase and
     compute `area_ac_og` (original area, acres) there for every polygon. The input
     layer is never modified; an `area_ac_og` it already carries is ignored.
  3) Buffer and dissolve (optional processing CRS for stability). The geometry is
     checked: one valid buffer per stop, each containing its stop, and a valid
     dissolved area covering every buffer.
  4) Clip the working copy (SR alignment, PairwiseClip with fallbacks); clipped
     pieces keep their whole polygon's `area_ac_og`.
  5) Add areas (`area_ac_cl`, `area_perc`) and area-weighted counts. Prefer
     counts on layers marked `CNT_ALLOC` by uscensus_tiger_join_arcpy. On
     unmarked layers prefer a rate times its total when both are available,
     otherwise use the supplied counts.
  6) Summarize totals and export.

The run stops (exit code 1) rather than produce a silent zero or an inflated total
when a required demographic value is missing, non-numeric, non-finite, or negative,
an original area is unusable, a covered fraction falls outside [0, 1] by more than
clip snapping can explain, or generated geometry is invalid or lost coverage. A
service area that no demographic feature intersects is reported, not rejected: a
route can lie outside the supplied Census geography.

GTFS trips are limited to the service day(s) in `SERVICE_IDS_TO_INCLUDE` (GTFS
`service_id`; default `"4"`). Each run logs `calendar.txt` in full so the
right id can be checked or picked, warns while the default is unchanged, and
stops with exit code 2 if a listed service_id has no trips in the feed. A
per-route run skips, with a warning, a route with no trips on that day.

Inputs:
  - GTFS: stops.txt, routes.txt, trips.txt, stop_times.txt (calendar.txt, if
    present, is logged)
  - Demographics FC with HH_LOWINC/PCT_LOWINC/HH_TOT, MINOR_CNT/PCT_MINOR/POP_TOT,
    EMP_LO/EMP_TOT; LEP/YOUTH/ELDER optional.

Outputs:
  - Clipped polygons with area fields and synthetic metrics:
    loinc_hh, total_hh, minor_pop, total_pop, loinc_jobs, all_jobs (+ extras).
  - Final FC/shapefile; optional per-route CSV.
  - ``<RUN_TAG>_runlog.txt`` beside the per-route CSV: verbatim CONFIGURATION,
    resolved settings and output fields, and SHA-256 fingerprints of file inputs.
  - When WITHIN flags buffers, a per-attempt CSV records the measured uncovered area.
  - Projected copies of the service-area buffers (proj_buffers_for_clip*.shp),
    kept only when PROJECTED_BUFFERS_DIR is set; otherwise written to ArcPy's
    scratch folder and deleted after the clip.

Typical usage:
  Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
  Pro's Python window, or a Jupyter notebook (requires ArcGIS Pro's `arcpy`).
"""

from __future__ import annotations

import csv
import hashlib
import logging
import math
import os
import shutil
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

import arcpy
import numpy as np
import pandas as pd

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
# Overwrite behavior
OVERWRITE_OUTPUTS: bool = True

# --- Stops input mode ---
# Choose one: "shapefile" or "gtfs"
STOPS_INPUT_MODE: str = "gtfs"

# For "shapefile" mode
STOPS_FEATURE_CLASS: str = r""

# For "gtfs" mode: the GTFS feed folder or .zip
GTFS_PATH: str = r"Path\To\Your\GTFS_Folder"

# Optional: filter GTFS to the following route_short_name values. Leave as [] or None
# to include all routes, in every OUTPUT_MODE. A per-route run processes one route at a
# time, so list routes here to shorten it on a large feed.
GTFS_ROUTE_SHORT_NAMES: Optional[Sequence[str]] = []  # e.g. ["101", "202"]

# Service day(s) to analyze, by GTFS service_id ("gtfs" mode only). The default "4" is
# the typical weekday service_id in the source agency's GTFS; other feeds use other
# ids. Each run logs calendar.txt so you can check or pick, warns while this is still
# the default, and stops (exit code 2) if a listed service_id has no trips. For
# Saturday or Sunday, rerun with that day's service_id(s) and its own RUN_TAG.
# Set [] to use every trip (all days combined).
SERVICE_IDS_TO_INCLUDE: Sequence[str] = ["4"]

# Input demographics (from the census-join pipeline).
# This may be a FileGDB feature class or a shapefile; both work.
DEMOGRAPHICS_FC: str = (
    # "File/Path/To/Your/output_final/scratch_join.gdb/joined_blocks"
    "File/Path/To/Your/output_final/blocks_with_attrs.shp"
)

# Optional disk outputs for intermediates (used only for the "network" run).
# Blank paths use temporary feature classes in this run's private geodatabase.
BUFFERED_STOPS_OUT: str = r""
DISSOLVED_BUFFERS_OUT: str = r""
CLIPPED_DEMOGRAPHICS_OUT: str = r""

# Optional folder to keep the projected copy of the service-area buffers
# (proj_buffers_for_clip*.shp), written when the buffers' spatial reference differs
# from DEMOGRAPHICS_FC's (the usual case, since GTFS stops arrive in WGS 84).
# If left as an empty string, the copy goes to ArcPy's scratch folder and is
# deleted after the clip.
PROJECTED_BUFFERS_DIR: str = r""

# Final export target:
#   If this ends with ".gdb", results are written as a feature class into that GDB.
#   Otherwise it's treated as a directory and a shapefile is written there.
FINAL_EXPORT_TARGET: str = r"File\Path\To\Your\output_final\output.gdb"

# Processing parameters
# Stop buffer radius in miles (0.25 mi = 1,320 feet, a typical walk-access catchment).
BUFFER_DISTANCE_MILES: float = 0.25

# Optional: project just the *processing* into a local planar CRS (WKID),
# while area computations remain geodesic. Leave as None to skip reprojection.
PROCESS_CRS_WKID: Optional[int] = None

# Run label used for final export naming and console prints
RUN_TAG: str = "tsp_service"  # e.g., "weekday_2024q3"

# -----------------------------------------------------------------------------
# OUTPUT MODE
# -----------------------------------------------------------------------------
# One of: "network" | "by_route" | "both"
OUTPUT_MODE: str = "by_route"

# Per-route runs are supported only when STOPS_INPUT_MODE == "gtfs".
# When True, also write a CSV of per-route results to FINAL_EXPORT_TARGET (folder or peer to gdb).
BY_ROUTE_WRITE_CSV: bool = True

# Optional: export per-route clipped polygons to FINAL_EXPORT_TARGET (gdb or folder).
BY_ROUTE_EXPORT_FEATURES: bool = False

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write ends the run with exit code 1 so the analyst
# is never left with outputs that lack a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# In a Jupyter kernel __file__ is undefined, so the run log cannot read this
# script's own source to capture the config block verbatim. Optionally point
# this at the .py on disk to restore verbatim capture. If left empty, the run
# log falls back to a snapshot of the live config values instead.
SOURCE_FILE_OVERRIDE: str = r""

# === END CONFIG ===

# =============================================================================
# PREFERRED DEMOGRAPHIC FIELD NAMES (from the census-join pipeline)
# =============================================================================


class _Pref(NamedTuple):
    """Preference tuple for sourcing a metric: count, percent, total."""

    count: str | None
    pct: str | None
    total: str | None


# What we want to produce in the clipped layer → how to source it: the block count
# when the layer's counts were split to blocks (COUNT_ALLOCATION_FIELD present),
# otherwise prefer percent * total when available.
_PREFS: dict[str, _Pref] = {
    # Households
    "loinc_hh": _Pref(count="HH_LOWINC", pct="PCT_LOWINC", total="HH_TOT"),
    "total_hh": _Pref(count="HH_TOT", pct=None, total=None),
    # Population
    "minor_pop": _Pref(count="MINOR_CNT", pct="PCT_MINOR", total="POP_TOT"),
    "total_pop": _Pref(count="POP_TOT", pct=None, total=None),
    # Jobs (LODES)
    "loinc_jobs": _Pref(count="EMP_LO", pct=None, total=None),
    "all_jobs": _Pref(count="EMP_TOT", pct=None, total=None),
    # Optional extras (auto-included if present/derivable)
    "lep_cnt": _Pref(count="LEP_CNT", pct="PCT_LEP", total="POP_TOT"),
    "youth_cnt": _Pref(count="YOUTH_CNT", pct="PCT_YOUTH", total="POP_TOT"),
    "elder_cnt": _Pref(count="ELDER_CNT", pct="PCT_ELDER", total="POP_TOT"),
}


# Marker field written by uscensus_tiger_join_arcpy (value 1) when its *_CNT fields
# hold counts split from tract totals to blocks, rather than whole-tract figures.
COUNT_ALLOCATION_FIELD: str = "CNT_ALLOC"
_UNMARKED_LAYERS_LOGGED: set[str] = set()  # log once per layer across routes


@dataclass(frozen=True)
class DemogSchema:
    """Resolved strategies for computing metrics from a demographics layer."""

    outputs: tuple[str, ...]
    # strategy:
    #   ("count", "FIELD") or ("derived", ("PCT_FIELD","TOTAL_FIELD"))
    strategies: dict[str, tuple[str, str | tuple[str, str]]]
    resolved_inputs: Dict[str, str]  # mapping of canonical→resolved name (for diagnostics)
    # True when the layer's *_CNT fields are block-allocated counts (marker present).
    counts_allocated: bool = False


# =============================================================================
# VALIDATION: ERRORS AND TOLERANCES
#
# Every count is allocated as count * (clipped area / original area). The checks
# built on these stop a run whose inputs or intermediate geometry would otherwise
# turn into a silent zero or an inflated total. Finding no demographic feature in
# a service area is reported, not rejected: a route can lie outside the supplied
# Census geography.
# =============================================================================
class AllocationInputError(ValueError):
    """An input to the area-weighted allocation cannot be trusted.

    Raised for a missing, non-finite, or non-positive original area; a required
    demographic value that is missing, non-numeric, non-finite, or negative (or a
    percentage above 100); a covered fraction materially outside [0, 1]; or
    demographic geometry that ArcGIS reports as invalid.
    """


class ServiceAreaGeometryError(ValueError):
    """Generated service-area geometry is invalid or lost coverage it should hold."""


#: Field holding each demographic polygon's ORIGINAL (unclipped) area in acres: the
#: denominator of every covered fraction. Written only on a working copy, never on
#: DEMOGRAPHICS_FC itself.
ORIGINAL_AREA_FIELD: str = "area_ac_og"

#: Smallest slack (as a fraction) by which a covered fraction may fall outside
#: [0, 1] and be clamped as numerical noise. The slack actually allowed per feature
#: is the larger of this and the area a clip can add by snapping vertices within
#: the XY tolerance (perimeter x XY tolerance); anything beyond that is rejected.
AREA_FRACTION_TOLERANCE: float = 1e-6

SQ_METERS_PER_ACRE: float = 4046.86

#: Working copies made by prepare_working_demographics in this process. Only these
#: carry verified original areas, so the pipeline refuses any other layer.
_PREPARED_WORKING_FCS: set[str] = set()
_RUN_GDB: ContextVar[Optional[str]] = ContextVar("coverage_gdb", default=None)


def _parse_count(value: Any) -> Tuple[Optional[float], Optional[str]]:
    """Parse a demographic value; return ``(number, None)`` or ``(None, problem)``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, "missing or blank"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, "non-numeric"
    if not math.isfinite(number):
        return None, "non-finite"
    if number < 0:
        return None, "negative"
    return number, None


def _fraction_slack(original_acres: float, perimeter_m: float, xy_tolerance_m: float) -> float:
    """Return how far a covered fraction may stray outside [0, 1] for one feature.

    A clip may move vertices by up to the XY tolerance, which can change a fully
    covered polygon's area by at most its perimeter times that tolerance.
    """
    snap_m2 = max(perimeter_m, 0.0) * max(xy_tolerance_m, 0.0)
    return max(AREA_FRACTION_TOLERANCE, snap_m2 / (original_acres * SQ_METERS_PER_ACRE))


def _summarize_problems(problems: Mapping[str, Sequence[Any]], limit: int = 5) -> str:
    """Format ``{problem: [ids]}`` as ``'3 negative (ids 1, 2, 3); ...'``."""
    parts = []
    for kind, ids in problems.items():
        shown = ", ".join(str(i) for i in list(ids)[:limit])
        more = f" (+{len(ids) - limit} more)" if len(ids) > limit else ""
        parts.append(f"{len(ids)} {kind} (ids {shown}{more})")
    return "; ".join(parts)


# =============================================================================
# UTILITIES
# =============================================================================
def _as_distance_miles(miles: float) -> str:
    """Return an ArcPy-friendly distance string in miles."""
    return f"{miles} Miles"


def ensure_dir(path: str) -> None:
    """Create directory if it does not exist."""
    if not path:
        return
    os.makedirs(path, exist_ok=True)


def field_exists(feature_class: str, field_name: str) -> bool:
    """Return True if a field exists in the feature class."""
    return any(f.name.lower() == field_name.lower() for f in arcpy.ListFields(feature_class))


def safe_add_field(
    feature_class: str,
    field_name: str,
    field_type: str,
    **kwargs: Any,
) -> None:
    """Add a field if it does not already exist."""
    if not field_exists(feature_class, field_name):
        arcpy.management.AddField(feature_class, field_name, field_type, **kwargs)


def calc_field(feature_class: str, field_name: str, expression: str) -> None:
    """Calculate a field using PYTHON3 expression type."""
    arcpy.management.CalculateField(
        feature_class,
        field_name,
        expression,
        expression_type="PYTHON3",
    )


def _sanitize_name(token: str) -> str:
    """Return a safe token for in_memory names and filenames."""
    return "".join(ch for ch in str(token) if ch.isalnum() or ch in ("_", "-"))[:40]


def _route_scoped_temp(name: str, scope: str) -> str:
    """Build an in_memory path unique per scope (e.g., route short name)."""
    safe = _sanitize_name(scope)
    return rf"in_memory\{name}_{safe}"


def _resolve_field(dataset: str, desired: str) -> Optional[str]:
    """Resolve a logical field name to the actual field on *dataset*.

    Strategies (in order):
      1) Exact match (case-insensitive).
      2) Endswith match (case-insensitive), e.g., 'attrs_csv_POP_TOT' for 'POP_TOT'.
      3) Endswith match ignoring prefixes before the last underscore in the dataset.
    """
    desired_l = desired.lower()
    fields = arcpy.ListFields(dataset)
    # 1) Exact (case-insensitive)
    for f in fields:
        if f.name.lower() == desired_l:
            return f.name
    # 2) Endswith w/ case-insensitive
    for f in fields:
        if f.name.lower().endswith(desired_l):
            return f.name
    # 3) Try to strip to tail in dataset names and compare
    for f in fields:
        tail = f.name.split("_")[-1].lower()
        if tail == desired_l:
            return f.name
    return None


def _resolve_many(dataset: str, names: Iterable[str]) -> Dict[str, Optional[str]]:
    """Resolve many desired names → actual names on dataset."""
    out: Dict[str, Optional[str]] = {}
    for n in names:
        out[n] = _resolve_field(dataset, n)
    return out


# =============================================================================
# GTFS LOADING
# =============================================================================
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


# Shipped default for SERVICE_IDS_TO_INCLUDE, so an unedited value can be flagged.
_DEFAULT_SERVICE_IDS: Sequence[str] = ["4"]


class RoutesNotInServiceError(ServiceSelectionError):
    """The selected routes run no trips on the selected service day(s).

    A per-route run skips such a route with a warning; for the whole run it is a
    configuration error, like its parent.
    """


def _check_service_selection(gtfs_folder: str, service_ids: Sequence[str]) -> None:
    """Log calendar.txt and confirm that every requested service_id has trips.

    Runs once, before any geoprocessing, so a wrong service_id stops the run early.

    Raises:
        ServiceSelectionError: A requested service_id is used by no trip.
    """
    trips = load_gtfs_data(gtfs_folder, files=("trips.txt",), dtype=str)["trips"]
    calendar: Optional[pd.DataFrame] = None
    try:
        calendar = load_gtfs_data(gtfs_folder, files=("calendar.txt",), dtype=str)["calendar"]
    except (OSError, ValueError):
        pass  # optional: calendar_dates.txt alone can define every service day
    log_service_calendar(calendar)
    select_trips_by_service(trips, service_ids, default_service_ids=_DEFAULT_SERVICE_IDS)


def _filter_gtfs_stops_by_route_short_name(
    gtfs: dict[str, pd.DataFrame],
    route_short_names: Optional[Sequence[str]],
    service_ids: Optional[Sequence[str]] = None,
) -> pd.DataFrame:
    """Return stops DataFrame filtered to those used by routes with given short names.

    Only trips on *service_ids* count; empty or ``None`` keeps every trip. With
    neither filter set, every stop in stops.txt is returned.

    Raises:
        RoutesNotInServiceError: The selected routes run no trips on *service_ids*.
    """
    stops = gtfs["stops"]
    target = {str(x) for x in route_short_names or ()}
    service = [str(s).strip() for s in service_ids or () if str(s).strip()]
    if not target and not service:
        return stops.copy()

    routes = gtfs["routes"]
    trips = gtfs["trips"]
    stop_times = gtfs["stop_times"]

    if target:
        routes_sel = routes[routes["route_short_name"].astype(str).isin(target)]
        if routes_sel.empty:
            raise ValueError(
                f"No routes matched the provided route_short_name filter: {sorted(target)}"
            )

        route_ids = set(routes_sel["route_id"].astype(str))
        trips = trips[trips["route_id"].astype(str).isin(route_ids)]
        if trips.empty:
            raise RoutesNotInServiceError(f"Route(s) {sorted(target)} have no trips in trips.txt.")

    if service:
        trips = trips[trips["service_id"].astype(str).str.strip().isin(service)]
        if trips.empty:
            raise RoutesNotInServiceError(
                f"Route(s) {sorted(target)} run no trips on service_id(s) {service}."
            )

    trip_ids = set(trips["trip_id"].astype(str))
    st_sel = stop_times[stop_times["trip_id"].astype(str).isin(trip_ids)]
    if st_sel.empty:
        raise ValueError("Trips matched, but no stop_times rows found.")

    stop_ids = set(st_sel["stop_id"].astype(str))
    out = stops[stops["stop_id"].astype(str).isin(stop_ids)].copy()
    if out.empty:
        raise ValueError("Filtering produced zero stops. Verify stop_times and stops tables.")
    return out


def _routes_to_run(gtfs_folder: str, route_short_names: Optional[Sequence[str]]) -> List[str]:
    """Return the routes of a per-route run: those listed, or all in routes.txt.

    Raises:
        ValueError: No route is listed and routes.txt has no route_short_name.
    """
    if route_short_names:
        return [str(name) for name in route_short_names]
    routes = load_gtfs_data(gtfs_folder, files=("routes.txt",), dtype=str)["routes"]
    if "route_short_name" not in routes.columns:
        raise ValueError("Per-route output needs route_short_name in routes.txt.")
    names = routes["route_short_name"].fillna("")
    blank = names.str.strip().eq("")
    if blank.any():
        logging.warning(
            "Per-route output leaves out %d route(s) with no route_short_name.", int(blank.sum())
        )
    if blank.all():
        raise ValueError("Per-route output needs route_short_name in routes.txt.")
    return sorted(names[~blank].unique())


def _points_layer_from_stops_df(stops_df: pd.DataFrame, layer_name: str = "gtfs_stops") -> str:
    """Create an in-memory point feature layer from a GTFS stops DataFrame.

    Expects columns: stop_id, stop_name, stop_lat, stop_lon.
    Uses a strict NumPy structured array (no 'object' dtypes).
    """
    required = {"stop_id", "stop_name", "stop_lat", "stop_lon"}
    missing = required.difference(stops_df.columns)
    if missing:
        raise ValueError(f"GTFS stops missing required columns: {sorted(missing)}")

    df = stops_df.loc[:, ["stop_id", "stop_name", "stop_lat", "stop_lon"]].copy()

    # Coerce coordinates to float; drop rows with invalid coords.
    df["stop_lat"] = pd.to_numeric(df["stop_lat"], errors="coerce")
    df["stop_lon"] = pd.to_numeric(df["stop_lon"], errors="coerce")
    df = df.dropna(subset=["stop_lat", "stop_lon"])

    # Normalize text columns to strings and clamp to safe lengths.
    max_id_len = 64
    max_name_len = 255
    df["stop_id"] = df["stop_id"].astype(str).str.slice(0, max_id_len)
    df["stop_name"] = df["stop_name"].astype(str).str.slice(0, max_name_len)

    # Structured array (no 'object' dtype)
    dtype = np.dtype(
        [
            ("stop_id", f"<U{max_id_len}"),
            ("stop_name", f"<U{max_name_len}"),
            ("stop_lat", "<f8"),
            ("stop_lon", "<f8"),
        ]
    )
    rec = np.empty(len(df), dtype=dtype)
    rec["stop_id"] = df["stop_id"].to_numpy()
    rec["stop_name"] = df["stop_name"].to_numpy()
    rec["stop_lat"] = df["stop_lat"].to_numpy(dtype=np.float64)
    rec["stop_lon"] = df["stop_lon"].to_numpy(dtype=np.float64)

    # Write to in_memory, then convert XY to points.
    tbl_path = r"in_memory\gtfs_stops_tbl"
    pt_path = r"in_memory\gtfs_stops_points"

    if arcpy.Exists(tbl_path):
        arcpy.management.Delete(tbl_path)
    if arcpy.Exists(pt_path):
        arcpy.management.Delete(pt_path)

    arcpy.da.NumPyArrayToTable(rec, tbl_path)

    wgs84 = arcpy.SpatialReference(4326)
    arcpy.management.XYTableToPoint(
        tbl_path,
        pt_path,
        x_field="stop_lon",
        y_field="stop_lat",
        coordinate_system=wgs84,
    )

    lyr_result = arcpy.management.MakeFeatureLayer(pt_path, layer_name)
    return str(lyr_result)


# GTFS files needed to find the stops a route serves on a service day.
_STOP_FILTER_FILES: Tuple[str, ...] = ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt")


def make_stops_layer(
    mode: str,
    shapefile_fc: Optional[str] = None,
    gtfs_folder: Optional[str] = None,
    route_short_names: Optional[Sequence[str]] = None,
    service_ids: Optional[Sequence[str]] = None,
    layer_name: str = "stops",
    gtfs: Optional[dict[str, pd.DataFrame]] = None,
) -> str:
    """Create a feature layer of stops for downstream processing.

    In "gtfs" mode, keeps the stops served by *route_short_names* on *service_ids*
    (either empty or ``None``: no filter on it). *gtfs* supplies tables already
    read from *gtfs_folder*, so a per-route run reads the feed once.
    """
    m = mode.strip().lower()
    if m not in {"shapefile", "gtfs"}:
        raise ValueError("STOPS_INPUT_MODE must be 'shapefile' or 'gtfs'.")

    if m == "shapefile":
        if not shapefile_fc or not arcpy.Exists(shapefile_fc):
            raise FileNotFoundError(f"Stops feature class not found: {shapefile_fc}")
        return str(arcpy.management.MakeFeatureLayer(shapefile_fc, layer_name))

    # GTFS mode
    if not gtfs_folder or not os.path.exists(gtfs_folder):
        raise FileNotFoundError(f"GTFS feed not found: {gtfs_folder}")

    if gtfs is None:
        gtfs = load_gtfs_data(gtfs_folder, files=_STOP_FILTER_FILES, dtype=str)
    stops_df = _filter_gtfs_stops_by_route_short_name(gtfs, route_short_names, service_ids)
    return _points_layer_from_stops_df(stops_df, layer_name=layer_name)


# =============================================================================
# DEMOGRAPHIC SCHEMA DETECTION & AREA-WEIGHTED METRICS
# =============================================================================
def _has(dataset: str, field: Optional[str]) -> bool:
    return bool(field) and field_exists(dataset, field or "")


def detect_demog_schema(demographics_fc: str) -> DemogSchema:
    """Inspect the demographics layer and decide how to compute each metric.

    Layers from the current uscensus_tiger_join_arcpy carry ``COUNT_ALLOCATION_FIELD``:
    their ``*_CNT`` fields are tract counts split to blocks by block population or
    households, the same count allocation uscensus_tiger_join_gpd uses. For those:
      1) Use the direct count field if present (e.g., MINOR_CNT).
      2) Otherwise derive from percent + total (e.g., PCT_MINOR × POP_TOT).

    Older block joins may repeat tract counts. Without the marker, prefer a
    rate and total where possible. Independent sources can supply direct counts
    without a marker or rates. Metrics with neither source are skipped.
    """
    strategies: dict[str, tuple[str, str | tuple[str, str]]] = {}
    outputs: list[str] = []
    resolved_inputs: Dict[str, str] = {}
    counts_allocated = _resolve_field(demographics_fc, COUNT_ALLOCATION_FIELD) is not None
    rate_choices = []

    # Pre-resolve all canonical names that might be referenced
    all_needed: set[str] = set()
    for pref in _PREFS.values():
        for cand in (pref.count, pref.pct, pref.total):
            if cand:
                all_needed.add(cand)
    resolved = _resolve_many(demographics_fc, sorted(all_needed))

    for out_name, pref in _PREFS.items():
        rcount = resolved.get(pref.count) if pref.count else None
        rpct = resolved.get(pref.pct) if pref.pct else None
        rtot = resolved.get(pref.total) if pref.total else None
        count_ok = bool(rcount) and _has(demographics_fc, rcount)
        derived_ok = (
            bool(rpct and rtot) and _has(demographics_fc, rpct) and _has(demographics_fc, rtot)
        )
        # Allocated layers: count first. Unmarked layers: derived first, count last.
        if count_ok and (counts_allocated or not derived_ok):
            strategies[out_name] = ("count", str(rcount))
            resolved_inputs[str(pref.count)] = str(rcount)
        elif derived_ok:
            if count_ok:
                rate_choices.append(f"{rpct} x {rtot} in place of {rcount}")
            strategies[out_name] = ("derived", (str(rpct), str(rtot)))
            resolved_inputs[str(pref.pct)] = str(rpct)
            resolved_inputs[str(pref.total)] = str(rtot)
        else:
            continue
        outputs.append(out_name)

    if not counts_allocated and outputs and demographics_fc not in _UNMARKED_LAYERS_LOGGED:
        _UNMARKED_LAYERS_LOGGED.add(demographics_fc)
        if rate_choices:
            logging.warning(
                "Demographics layer '%s' has no %s field. Older block joins can repeat "
                "tract counts. Using %s. Re-run uscensus_tiger_join_arcpy if you need "
                "block-allocated counts.",
                demographics_fc,
                COUNT_ALLOCATION_FIELD,
                ", ".join(rate_choices),
            )
        direct = [str(source) for kind, source in strategies.values() if kind == "count"]
        if direct:
            logging.info(
                "Demographics layer '%s' uses direct counts from %s. Check that each "
                "count represents its own polygon.",
                demographics_fc,
                ", ".join(direct),
            )

    return DemogSchema(
        outputs=tuple(outputs),
        strategies=strategies,
        resolved_inputs=resolved_inputs,
        counts_allocated=counts_allocated,
    )


def add_original_area_acres(demographics_fc: str, field_name: str = ORIGINAL_AREA_FIELD) -> None:
    """Set original area (acres) on every polygon of *demographics_fc*.

    Call it only on a working copy (see :func:`prepare_working_demographics`),
    never on the source layer.
    """
    safe_add_field(demographics_fc, field_name, "DOUBLE")
    calc_field(demographics_fc, field_name, "!shape.area@SQUAREMETERS! / 4046.86")


def _xy_tolerance_m(fc: str) -> Tuple[float, bool]:
    """Return *fc*'s XY tolerance in metres, and whether its SR is projected."""
    sr = arcpy.Describe(fc).spatialReference
    tolerance = float(getattr(sr, "XYTolerance", 0.0) or 0.0)
    if getattr(sr, "type", "") == "Projected":
        return tolerance * float(getattr(sr, "metersPerUnit", 1.0) or 1.0), True
    return tolerance * 111_320.0, False  # degrees -> metres at the equator (generous)


def add_clipped_area_and_percentage(
    clipped_fc: str,
    area_field: str = "area_ac_cl",
    pct_field: str = "area_perc",
    original_area_field: str = ORIGINAL_AREA_FIELD,
) -> None:
    """Add clipped area (acres) and the covered fraction of each original polygon.

    The fraction divides by the original area carried through the clip from the
    working copy. A missing, non-finite, or non-positive original area, or a
    fraction outside [0, 1] by more than the clip's snapping can explain (see
    :func:`_fraction_slack`), stops the run; only that slack is clamped.

    Raises:
        AllocationInputError: An original area or covered fraction is unusable.
    """
    safe_add_field(clipped_fc, area_field, "DOUBLE")
    calc_field(clipped_fc, area_field, "!shape.area@SQUAREMETERS! / 4046.86")
    safe_add_field(clipped_fc, pct_field, "DOUBLE")

    xy_tolerance_m, projected = _xy_tolerance_m(clipped_fc)
    length_method = "PLANAR" if projected else "GEODESIC"
    fractions: Dict[Any, float] = {}
    problems: Dict[str, List[Any]] = {}
    with arcpy.da.SearchCursor(
        clipped_fc, ["OID@", original_area_field, area_field, "SHAPE@"]
    ) as cur:
        for oid, original, clipped, geom in cur:
            original_v, problem = _parse_count(original)
            if problem is None and original_v == 0:
                problem = "zero"
            if problem is not None or original_v is None:
                kind = f"{problem} original area '{original_area_field}'"
                problems.setdefault(kind, []).append(oid)
                continue
            clipped_v = float(clipped or 0.0)
            perimeter = geom.getLength(length_method, "METERS") if geom is not None else 0.0
            slack = _fraction_slack(original_v, perimeter, xy_tolerance_m)
            fraction = clipped_v / original_v
            if not (-slack <= fraction <= 1.0 + slack):
                problems.setdefault("covered fraction(s) outside [0, 1]", []).append(
                    f"{oid}={fraction:.6g}"
                )
                continue
            fractions[oid] = min(max(fraction, 0.0), 1.0)
    if problems:
        raise AllocationInputError(
            f"{clipped_fc}: {_summarize_problems(problems)}. The original areas do not "
            "describe these polygons."
        )
    with arcpy.da.UpdateCursor(clipped_fc, ["OID@", pct_field]) as cur:
        for row in cur:
            row[1] = fractions[row[0]]
            cur.updateRow(row)


def _normalize_pct(x: float) -> float:
    """Normalize a percentage that may be expressed 0–1 or 0–100."""
    if x is None:
        return 0.0
    try:
        v = float(x)
    except (ValueError, TypeError):
        return 0.0
    if v < 0:
        return 0.0
    if v > 1.0:
        # Heuristic: treat as 0–100
        return v / 100.0
    return v


def _geom_area_m2(fc: str) -> Optional[float]:
    """Compute total geodesic area (m^2) of a feature class, safely."""
    total = 0.0
    try:
        with arcpy.da.SearchCursor(fc, ["SHAPE@"]) as cur:
            for (geom,) in cur:
                if geom:
                    total += geom.getArea("GEODESIC", "SQUAREMETERS")
        return total
    except Exception as exc:  # noqa: BLE001
        logging.warning("Diagnostics: could not compute geodesic area (%s)", exc)
        return None


def add_synthetic_fields(
    clipped_fc: str,
    area_pct_field: str = "area_perc",
    demographics_fc_for_schema: Optional[str] = None,
) -> Tuple[Tuple[str, ...], Dict[str, str]]:
    """Create area-weighted counts on the clipped layer using auto-detected schema.

    Scale the count or the rate times its total selected by detect_demog_schema
    by the fraction of the polygon within the service area.

    Safety (unmarked layers only, see ``detect_demog_schema``):
      - When a metric on a layer without block-allocated counts resolves to a direct
        count but the pct+total pair is also present on the clipped data, use the
        derived value if the raw count would exceed the implied total for that row.
        Layers with allocated counts use the counts as-is, so every row follows the
        same method.
    """
    if not field_exists(clipped_fc, area_pct_field):
        raise ValueError(
            f"Missing '{area_pct_field}' on {clipped_fc}. "
            "Run add_clipped_area_and_percentage() first."
        )

    probe_fc = demographics_fc_for_schema or clipped_fc
    schema = detect_demog_schema(probe_fc)
    outputs = schema.outputs
    strategies = schema.strategies

    if not outputs:
        logging.info("Synthetic outputs: <none>")
        return tuple(), {}

    # Ensure output fields exist
    for out_name in outputs:
        safe_add_field(clipped_fc, out_name, "DOUBLE")

    # Required inputs: what each output is computed from (the count field, or the
    # pct + total pair). Every one must hold a usable value on every clipped row.
    required_inputs: set[str] = set()
    for mode, spec in strategies.values():
        if mode == "count":
            required_inputs.add(str(spec))  # spec is the count field
        else:
            pct_field, tot_field = spec  # type: ignore[misc]
            required_inputs.add(str(pct_field))
            required_inputs.add(str(tot_field))
    pct_inputs = {str(spec[0]) for mode, spec in strategies.values() if mode != "count"}

    # Optional helpers: pct/total for count-based metrics (the legacy sanity cap
    # only; allocated counts are used as-is). A missing helper value just skips
    # the cap for that row.
    derived_helpers: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    helper_inputs: set[str] = set()
    for out_name, (mode, _spec) in strategies.items():
        if mode == "count" and not schema.counts_allocated:
            # Look up matching pct/total names from _PREFS (canonical), then resolve on clipped FC
            pref = _PREFS.get(out_name)
            if pref and pref.pct and pref.total:
                derived_helpers[out_name] = (pref.pct, pref.total)
                helper_inputs.update((pref.pct, pref.total))

    # Re-resolve against the *clipped* layer (it inherits prefixes from source)
    remap = _resolve_many(clipped_fc, sorted(required_inputs | helper_inputs))
    lost = sorted(f for f in required_inputs if remap.get(f) is None)
    if lost:
        raise AllocationInputError(
            f"{clipped_fc}: required demographic field(s) {lost} did not survive the clip."
        )

    present_inputs = sorted({v for v in remap.values() if v is not None})
    input_on_clip: Dict[str, str] = {k: v for k, v in remap.items() if v is not None}
    required_on_clip = {input_on_clip[f] for f in required_inputs}
    pct_on_clip = {input_on_clip[f] for f in pct_inputs}

    # Validation pass: reject required values that cannot be counts (or rates).
    problems: Dict[str, List[Any]] = {}
    with arcpy.da.SearchCursor(clipped_fc, ["OID@", area_pct_field, *present_inputs]) as cur:
        for row in cur:
            oid = row[0]
            if row[1] is None:
                problems.setdefault(f"missing '{area_pct_field}'", []).append(oid)
            for fname, value in zip(present_inputs, row[2:]):
                if fname not in required_on_clip:
                    continue
                number, problem = _parse_count(value)
                if problem is None and fname in pct_on_clip and number is not None:
                    if number > 100.0:
                        problem = "above 100%"
                if problem is not None:
                    problems.setdefault(f"{problem} '{fname}'", []).append(oid)
    if problems:
        raise AllocationInputError(
            f"{clipped_fc}: {_summarize_problems(problems)}. Fix the demographics layer; if a "
            "dataset was deliberately not supplied, drop its fields so the metric is "
            "reported as unavailable instead."
        )

    cursor_fields = [area_pct_field] + present_inputs + list(outputs)
    idx = {name: i for i, name in enumerate(cursor_fields)}

    with arcpy.da.UpdateCursor(clipped_fc, cursor_fields) as cur:
        for row in cur:
            a = float(row[idx[area_pct_field]])

            # Read all input values present on this row (required ones validated
            # above; a helper that is not a usable count reads as None).
            vals: dict[str, Optional[float]] = {}
            for fname in present_inputs:
                vals[fname] = _parse_count(row[idx[fname]])[0]

            for out_name in outputs:
                mode, spec = strategies[out_name]
                if mode == "count":
                    src_clip = input_on_clip[str(spec)]
                    raw = a * float(vals[src_clip])  # type: ignore[arg-type]

                    # Optional derived fallback if pct+total are available
                    dspec = derived_helpers.get(out_name)
                    pct_clip = input_on_clip.get(dspec[0] or "") if dspec else None
                    tot_clip = input_on_clip.get(dspec[1] or "") if dspec else None
                    pct_val = vals.get(pct_clip) if pct_clip else None
                    tot_val = vals.get(tot_clip) if tot_clip else None
                    if pct_val is not None and tot_val is not None:
                        pct_val = pct_val / 100.0 if pct_val > 1.0 else pct_val
                        derived = a * (pct_val * tot_val)
                        # If raw would exceed the derived-total expectation,
                        # use the safer derived value.
                        row[idx[out_name]] = derived if 0.0 < derived < raw else raw
                    else:
                        row[idx[out_name]] = raw

                else:
                    pct_field, tot_field = spec  # type: ignore[misc]
                    pct_val = float(vals[input_on_clip[str(pct_field)]])  # type: ignore[arg-type]
                    pct_val = pct_val / 100.0 if pct_val > 1.0 else pct_val
                    tot_val = float(vals[input_on_clip[str(tot_field)]])  # type: ignore[arg-type]
                    row[idx[out_name]] = a * (pct_val * tot_val)

            cur.updateRow(row)

    pretty_map: Dict[str, str] = {}
    for out_name, (mode, spec) in strategies.items():
        if mode == "count":
            pretty_map[out_name] = f"{out_name} := area_perc * {spec}"
        else:
            pct_field, tot_field = spec  # type: ignore[misc]
            pretty_map[out_name] = f"{out_name} := area_perc * ({pct_field} * {tot_field})"

    logging.info("Synthetic outputs: %s", ", ".join(outputs))
    for k, v in pretty_map.items():
        logging.info("  %s -> %s", k, v)

    # Quick diagnostics on area-perc distribution
    try:
        vals = []
        with arcpy.da.SearchCursor(clipped_fc, [area_pct_field]) as cur2:
            for (v,) in cur2:
                try:
                    vals.append(float(v))
                except (ValueError, TypeError):
                    pass
        if vals:
            logging.info(
                "Diagnostics: area_perc per-source: max=%.3f, mean=%.3f (N=%d)",
                max(vals),
                sum(vals) / max(len(vals), 1),
                len(vals),
            )
    except Exception:
        pass

    return outputs, pretty_map


def resolved_clipped_fields(demographics_fc: str) -> List[str]:
    """Return the list of outputs we can produce given the source schema.

    Keeps the original six at the front if present; appends extras in a stable order.
    """
    sch = detect_demog_schema(demographics_fc)
    base = ["loinc_hh", "total_hh", "minor_pop", "total_pop", "loinc_jobs", "all_jobs"]
    extras = [x for x in sch.outputs if x not in base]
    return [x for x in base if x in sch.outputs] + sorted(extras)


# =============================================================================
# GEOPROCESSING STEPS
# =============================================================================
@contextmanager
def _processing_input(in_fc: str, name_hint: str) -> Iterator[str]:
    """Project once to a disk feature class. ArcGIS Project rejects in_memory output."""
    if PROCESS_CRS_WKID is None:
        yield in_fc
        return
    target = arcpy.SpatialReference(PROCESS_CRS_WKID)
    current = arcpy.Describe(in_fc).spatialReference
    if target.factoryCode and current.factoryCode == target.factoryCode:
        yield in_fc
        return
    output = arcpy.CreateUniqueName(f"proc_{name_hint}", _scratch_gdb())
    logging.info("Projecting %s to WKID %s in %s", name_hint, PROCESS_CRS_WKID, output)
    try:
        arcpy.management.Project(in_fc, output, target)
        yield output
    finally:
        _delete_temporary(output)


def check_geometry(
    fc: str,
    *,
    what: str,
    error: type[ValueError] = ServiceAreaGeometryError,
) -> None:
    """Raise *error* if ArcGIS Check Geometry (OGC rules) reports any problem in *fc*.

    Null geometry is reported as a problem too.

    Raises:
        ValueError: *error*, summarizing the problems by type.
    """
    out_table = arcpy.CreateUniqueName("geom_check", _scratch_gdb())
    problems: Dict[str, List[Any]] = {}
    try:
        arcpy.management.CheckGeometry(fc, out_table, "OGC")
        with arcpy.da.SearchCursor(out_table, ["PROBLEM", "FEATURE_ID"]) as cur:
            for problem, feature_id in cur:
                problems.setdefault(str(problem).lower(), []).append(feature_id)
    finally:
        if arcpy.Exists(out_table):
            arcpy.management.Delete(out_table)
    if problems:
        raise error(
            f"{what}: ArcGIS Check Geometry (OGC) found {_summarize_problems(problems)}. "
            "Repair the geometry (Repair Geometry tool) and re-run."
        )


def check_buffers_contain_stops(stops_fc: str, buffer_fc: str, *, what: str) -> None:
    """Check there is one valid buffer per stop and each contains the stop it was built from.

    Buffers are matched to stops through the ``ORIG_FID`` field the Buffer tool
    writes; if it is absent, every stop must at least fall inside some buffer.

    Raises:
        ServiceAreaGeometryError: Counts differ, a buffer is invalid or empty, or a
            buffer does not contain its stop.
    """
    n_stops, n_buffers = _count(stops_fc), _count(buffer_fc)
    if n_stops != n_buffers:
        raise ServiceAreaGeometryError(
            f"{what}: buffering {n_stops} stop(s) produced {n_buffers} buffer(s)."
        )
    check_geometry(buffer_fc, what=f"{what}: stop buffers")

    orig_field = _resolve_field(buffer_fc, "ORIG_FID")
    if orig_field is None:
        lyr = "stops_buffer_check"
        arcpy.management.MakeFeatureLayer(stops_fc, lyr)
        try:
            arcpy.management.SelectLayerByLocation(
                lyr, "INTERSECT", buffer_fc, invert_spatial_relationship=True
            )
            outside = int(arcpy.management.GetCount(lyr).getOutput(0))
        finally:
            arcpy.management.Delete(lyr)
        if outside:
            raise ServiceAreaGeometryError(
                f"{what}: {outside} stop(s) fall outside every buffer built from them."
            )
        return

    stops: Dict[Any, Any] = {}
    with arcpy.da.SearchCursor(stops_fc, ["OID@", "SHAPE@"]) as cur:
        for oid, geom in cur:
            stops[oid] = geom
    misplaced: List[Any] = []
    with arcpy.da.SearchCursor(buffer_fc, [orig_field, "SHAPE@"]) as cur:
        for orig, geom in cur:
            stop = stops.get(orig)
            if geom is None or stop is None or geom.area <= 0 or not geom.contains(stop):
                misplaced.append(orig)
    if misplaced:
        raise ServiceAreaGeometryError(
            f"{what}: {len(misplaced)} buffer(s) are empty or do not contain the stop they "
            f"were built from ({_summarize_problems({'stop OIDs': misplaced})})."
        )


class DissolveCoverageLoss(ServiceAreaGeometryError):
    """At least one measured remainder exceeded the per-buffer area limit."""


def _remaining_area(
    buffer: Any, pieces: List[Any], method: str, tolerance_m: float
) -> Tuple[float, float, float]:
    """Subtract every dissolved feature, including adjacent tiles, from one candidate."""
    if buffer is None or buffer.pointCount == 0:
        raise ServiceAreaGeometryError("Empty input buffer during dissolve verification.")
    area = buffer.getArea(method, "SQUAREMETERS")
    perimeter = buffer.getLength(method, "METERS")
    if not all(math.isfinite(v) and v > 0 for v in (area, perimeter)):
        raise ServiceAreaGeometryError("Cannot measure the original buffer area or perimeter.")
    # Allow at most a one-XY-tolerance strip and never more than 0.001% of this buffer.
    limit = min(area * 1e-5, perimeter * tolerance_m)
    residual = buffer
    for part in pieces:
        residual = residual.difference(part)
        if residual is None:
            raise ServiceAreaGeometryError("ArcGIS returned no difference geometry.")
        if residual.pointCount == 0:
            return area, 0.0, limit
    missing = residual.getArea(method, "SQUAREMETERS")
    if not math.isfinite(missing) or missing < 0:
        raise ServiceAreaGeometryError("Invalid uncovered area during dissolve verification.")
    return area, missing, limit


_AUDIT_BATCH = 50


def _local_footprint(footprint: Any) -> Callable[[Any], Any]:
    """Reuse padded clips of one projected footprint for nearby buffer checks.

    The original buffer is never clipped. A local piece must add no area to the
    original footprint. Only accept a zero remainder from this shortcut.
    The cache belongs to one dissolve attempt and uses native units.
    """

    @lru_cache(maxsize=32)
    def window(x: int, y: int, size: float) -> Any:
        """Clip once per cell with a full buffer width of padding on each side."""
        pad = size / 8
        extent = arcpy.Extent(x - pad, y - pad, x + size + pad, y + size + pad)
        local = footprint.clip(extent)
        if local is None or not local.pointCount:
            return None
        if footprint.hasCurves and not local.hasCurves:
            return None
        extra = local.difference(footprint)
        if extra is None or extra.pointCount:
            return None
        return local

    def lookup(buffer: Any) -> Any:
        """Choose a cell by the buffer centre, rounding its width up for reuse."""
        bounds = buffer.extent
        diameter = max(bounds.XMax - bounds.XMin, bounds.YMax - bounds.YMin)
        if not math.isfinite(diameter) or diameter <= 0:
            return None
        # Equal-radius buffers can have slightly different floating-point extents.
        size = 8 * math.ceil(diameter)
        x = math.floor((bounds.XMin + bounds.XMax) / (2 * size)) * size
        y = math.floor((bounds.YMin + bounds.YMax) / (2 * size)) * size
        return window(x, y, size)

    return lookup


def _audit_remainders(
    layer: str, buffer_fc: str, dissolved_fc: str, candidates: int, what: str, attempt: str
) -> None:
    """Audit WITHIN failures against the entire footprint and save evidence outside scratch."""
    tolerance, projected = _xy_tolerance_m(buffer_fc)
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ServiceAreaGeometryError("Invalid buffer XY tolerance.")
    method = "PLANAR" if projected else "GEODESIC"
    with arcpy.da.SearchCursor(dissolved_fc, ["SHAPE@"]) as rows:
        pieces = [row[0] for row in rows]
    if not pieces or any(g is None or g.pointCount == 0 for g in pieces):
        raise ServiceAreaGeometryError(f"{what}: empty dissolved geometry.")
    columns = ["OID@", "SHAPE@"]
    for key in ("ORIG_FID", "stop_id"):
        name = _resolve_field(buffer_fc, key)
        if name:
            columns.append(name)
    folder = Path(_sidecar_folder(FINAL_EXPORT_TARGET))
    folder.mkdir(parents=True, exist_ok=True)
    audit = folder / f"{_sanitize_name(what)}_dissolve_{attempt}.csv"
    logging.info(
        "%s: measuring %d flagged buffers against %d dissolved features. Audit %s",
        what,
        candidates,
        len(pieces),
        audit,
    )
    # Small audits and already tiled dissolves use the original subtraction.
    local = (
        _local_footprint(pieces[0])
        if projected and len(pieces) == 1 and candidates >= _AUDIT_BATCH
        else None
    )
    started = last_report = time.monotonic()
    checked = failed = localized = 0
    largest = 0.0
    with audit.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "buffer_oid",
                *columns[2:],
                "buffer_m2",
                "uncovered_m2",
                "uncovered_pct",
                "limit_m2",
                "status",
            ]
        )
        handle.flush()
        with arcpy.da.SearchCursor(layer, columns) as rows:
            for oid, shape, *ids in rows:
                result = None
                if local is not None:
                    try:
                        part = local(shape)
                        if part is not None:
                            result = _remaining_area(shape, [part], method, tolerance)
                    except Exception as exc:
                        # ArcPy geometry operations can fail on an individual clip.
                        # Retry with the original and let any error there propagate.
                        logging.info("%s: using the full footprint after clip error: %s", what, exc)
                        local = None
                # Even a sub-tolerance sliver gets its original area in the CSV.
                if result is None or result[1] > 0:
                    area, missing, limit = _remaining_area(shape, pieces, method, tolerance)
                else:
                    area, missing, limit = result
                    localized += 1
                status = (
                    "COVERED"
                    if missing == 0
                    else "WITHIN_TOLERANCE"
                    if missing <= limit
                    else "LOSS"
                )
                writer.writerow([oid, *ids, area, missing, 100 * missing / area, limit, status])
                checked += 1
                largest = max(largest, missing)
                if missing > limit:
                    failed += 1
                # Stop paying for clips when none of the first batch helped.
                if checked == _AUDIT_BATCH and not localized:
                    local = None
                now = time.monotonic()
                if checked % _AUDIT_BATCH == 0 or checked == candidates or now - last_report >= 60:
                    last_report = now
                    handle.flush()
                    logging.info(
                        "%s (%s): checked %d/%d flagged buffers, %d local, "
                        "%d exceed tolerance, %.1fs elapsed.",
                        what,
                        attempt,
                        checked,
                        candidates,
                        localized,
                        failed,
                        now - started,
                    )
    if checked != candidates:
        raise ServiceAreaGeometryError(
            f"{what}: measured {checked} of {candidates} flagged buffers."
        )
    logging.info(
        "%s: %d checked, %d exceed tolerance. Largest uncovered area %.6f m². %s",
        what,
        checked,
        failed,
        largest,
        audit,
    )
    if failed:
        raise DissolveCoverageLoss(
            f"{what}: dissolving lost coverage: {failed} of {_count(buffer_fc)} buffer(s) exceed "
            f"the limit. Largest uncovered area {largest:.6f} m². See {audit}."
        )


def check_dissolve_preserves_coverage(
    buffer_fc: str, dissolved_fc: str, *, what: str, attempt: str = "standard"
) -> None:
    """Screen with WITHIN, then measure any uncovered area across all dissolved features."""
    if _count(dissolved_fc) < 1:
        raise ServiceAreaGeometryError(f"{what}: dissolving produced no service area.")
    check_geometry(dissolved_fc, what=f"{what}: dissolved service area")
    lyr = "buffers_dissolve_check"
    arcpy.management.MakeFeatureLayer(buffer_fc, lyr)
    try:
        arcpy.management.SelectLayerByLocation(
            lyr, "WITHIN", dissolved_fc, invert_spatial_relationship=True
        )
        outside = int(arcpy.management.GetCount(lyr).getOutput(0))
        if outside:
            _audit_remainders(lyr, buffer_fc, dissolved_fc, outside, what, attempt)
    finally:
        arcpy.management.Delete(lyr)


def buffer_stops(stops_layer: str, out_path: str, miles: float, *, what: str = "Stops") -> str:
    """Buffer stops by the given distance in miles (optionally after projection).

    The buffers are checked before they are returned: one valid polygon per stop,
    each containing its stop.
    """
    with _processing_input(stops_layer, "stops") as src:
        distance = _as_distance_miles(miles)
        result = str(arcpy.analysis.Buffer(src, out_path, distance))
        check_buffers_contain_stops(src, result, what=what)
    return result


def dissolve_buffers(
    buffer_fc: str,
    out_path: str,
    *,
    what: str = "Stops",
) -> str:
    """Validate the footprint. Retry measured loss once from the original buffers."""
    with _processing_input(buffer_fc, "buffer") as src:
        result = str(arcpy.management.Dissolve(src, out_path, dissolve_field=""))
        try:
            check_dissolve_preserves_coverage(src, result, what=what)
        except DissolveCoverageLoss as exc:
            if not arcpy.env.overwriteOutput or not hasattr(arcpy.analysis, "PairwiseDissolve"):
                raise
            logging.warning("%s Retrying with Pairwise Dissolve on the original buffers.", exc)
            settings = {}
            if hasattr(arcpy.env, "maintainCurveSegments"):
                settings["maintainCurveSegments"] = True
            if hasattr(arcpy.env, "curveProcessingMethod"):
                settings["curveProcessingMethod"] = "EXACT"
            with arcpy.EnvManager(**settings):
                result = str(arcpy.analysis.PairwiseDissolve(src, out_path))
            check_dissolve_preserves_coverage(src, result, what=what, attempt="pairwise")
            logging.info("%s: Pairwise Dissolve passed the coverage check.", what)
    return result


def _sr_name(obj_path: str) -> str:
    try:
        return arcpy.Describe(obj_path).spatialReference.name
    except Exception:
        return "<unknown>"


def _count(obj_path: str) -> int:
    try:
        return int(arcpy.management.GetCount(obj_path).getOutput(0))
    except Exception:
        return -1


def _log_env() -> None:
    env = arcpy.env
    logging.info(
        "Env: extent=%s mask=%s snapRaster=%s",
        getattr(env, "extent", None),
        getattr(env, "mask", None),
        getattr(env, "snapRaster", None),
    )


def _project_to_match_sr(in_fc: str, like_fc: str, name_hint: str) -> str:
    """Project *in_fc* to the spatial reference of *like_fc* if they differ.

    Writes a shapefile to the folder returned by _intermediate_buffer_folder()
    (PROJECTED_BUFFERS_DIR, or ArcPy's scratch folder when that is unset). A
    folder, rather than scratch.gdb, avoids scratch.gdb visibility issues.

    Args:
        in_fc: Input feature class or layer to (maybe) project.
        like_fc: Dataset whose spatial reference we want to match.
        name_hint: Short token used in naming the output.

    Returns:
        Path to a shapefile in the same spatial reference as *like_fc*.
        Returns *in_fc* unchanged when spatial references already match.
    """
    try:
        in_sr = arcpy.Describe(in_fc).spatialReference
        like_sr = arcpy.Describe(like_fc).spatialReference
    except Exception as exc:  # noqa: BLE001
        logging.warning("SR inspection failed; proceeding without projection (%s)", exc)
        return in_fc

    def _sr_eq(a: arcpy.SpatialReference, b: arcpy.SpatialReference) -> bool:
        try:
            if a.factoryCode and b.factoryCode:
                return int(a.factoryCode) == int(b.factoryCode)
        except Exception:
            pass
        try:
            return (a.name or "").strip().lower() == (b.name or "").strip().lower()
        except Exception:
            return False

    if _sr_eq(in_sr, like_sr):
        return in_fc

    folder = _intermediate_buffer_folder()
    base = f"proj_{_sanitize_name(name_hint)}.shp"
    out_fc = arcpy.CreateUniqueName(base, folder)

    # Best-effort: choose a geographic transformation if recommended
    transform = None
    try:
        cands = arcpy.ListTransformations(in_sr, like_sr) or []
        if cands:
            transform = cands[0]
    except Exception:
        pass

    logging.info(
        "Projecting '%s' SR [%s] → match '%s' SR [%s] (transform=%s) → '%s' …",
        in_fc,
        getattr(in_sr, "name", "<unknown>"),
        like_fc,
        getattr(like_sr, "name", "<unknown>"),
        transform or "<none>",
        out_fc,
    )
    arcpy.management.Project(in_fc, out_fc, like_sr, transform)
    return out_fc


def _intermediate_buffer_folder() -> str:
    """Return the folder for projected buffer intermediates (shapefiles).

    Uses PROJECTED_BUFFERS_DIR when set, so the copies persist for review;
    otherwise ArcPy's scratch folder (or the OS temp folder if that is unavailable).

    Returns:
        Path to the folder, created if missing.
    """
    folder = (
        PROJECTED_BUFFERS_DIR or getattr(arcpy.env, "scratchFolder", None) or tempfile.gettempdir()
    )
    ensure_dir(folder)
    return folder


def _delete_temporary(path: str) -> None:
    """Do not hide the processing error if ArcGIS still holds a lock."""
    try:
        if arcpy.Exists(path):
            arcpy.management.Delete(path)
    except Exception as exc:  # noqa: BLE001
        logging.warning("Could not delete temporary dataset %s (%s)", path, exc)


@contextmanager
def _coverage_workspace() -> Iterator[str]:
    """Give each run a private file geodatabase and restore the caller's environment."""
    local = os.environ.get("LOCALAPPDATA")
    parent = Path(local) / "Temp" if local else None
    folder = tempfile.mkdtemp(
        prefix="coverage_", dir=parent if parent and parent.is_dir() else None
    )
    gdb = os.path.join(folder, "coverage.gdb")
    try:
        result = arcpy.management.CreateFileGDB(folder, "coverage.gdb")
        if Path(str(result.getOutput(0))).resolve() != Path(gdb).resolve() or not arcpy.Exists(gdb):
            raise AllocationInputError(f"ArcGIS could not open the new working geodatabase {gdb}.")
        logging.info("Private coverage geodatabase: %s", gdb)
        with arcpy.EnvManager(scratchWorkspace=gdb, extent=None, overwriteOutput=OVERWRITE_OUTPUTS):
            token = _RUN_GDB.set(gdb)
            try:
                yield gdb
            finally:
                _RUN_GDB.reset(token)
    finally:
        try:
            if arcpy.Exists(gdb):
                arcpy.management.ClearWorkspaceCache(gdb)
        except Exception as exc:  # noqa: BLE001
            logging.warning("Could not release workspace cache for %s (%s)", gdb, exc)
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            logging.warning("Could not remove temporary folder %s (%s)", folder, exc)


def _scratch_gdb() -> str:
    """Return a writable scratch file geodatabase path, creating it if needed.

    Prefers arcpy.env.scratchGDB. Falls back to <scratchFolder>/sr_temp.gdb,
    or OS temp if scratchFolder is unavailable.
    """
    private = _RUN_GDB.get()
    if private:
        return private
    gdb = getattr(arcpy.env, "scratchGDB", None)
    if gdb and arcpy.Exists(gdb):
        return gdb

    folder = getattr(arcpy.env, "scratchFolder", None) or os.environ.get("TEMP") or os.getcwd()
    ensure_dir(folder)
    gdb = os.path.join(folder, "sr_temp.gdb")
    if not arcpy.Exists(gdb):
        arcpy.management.CreateFileGDB(folder, "sr_temp.gdb")
    return gdb


def clip_demographics_to_buffers(
    demographics_fc: str,
    buffers_fc: str,
    out_path: str,
) -> str:
    """Clip demographics by buffers with SR-alignment, diagnostics, and fallbacks.

    Steps:
      1) Ensure the buffer geometry is in the demographics SR (project if needed).
      2) Add a spatial index to demographics (idempotent).
      3) Prefer PairwiseClip; fall back to Clip; then Intersect on failure.

    Args:
        demographics_fc: Polygon feature class with demographic attributes.
        buffers_fc: Dissolved service-area polygons (any SR).
        out_path: Destination path for clipped output.

    Returns:
        Path to the clipped feature class.
    """
    _log_env()

    # Align SRs for robust and predictable overlay
    buffers_for_clip = _project_to_match_sr(
        in_fc=buffers_fc,
        like_fc=demographics_fc,
        name_hint="buffers_for_clip",
    )

    # Pre-flight diagnostics
    logging.info(
        "Clip preflight: DEMO SR=%s, count=%s",
        _sr_name(demographics_fc),
        _count(demographics_fc),
    )
    logging.info(
        "Clip preflight: BUFF SR=%s, count=%s",
        _sr_name(buffers_for_clip),
        _count(buffers_for_clip),
    )

    # Make sure large FCs have a spatial index (idempotent)
    try:
        arcpy.management.AddSpatialIndex(demographics_fc)
    except arcpy.ExecuteError:
        pass

    # Ensure output container exists and is writable
    out_dir = os.path.dirname(out_path)
    if out_dir and out_dir.lower().endswith(".gdb") and not arcpy.Exists(out_dir):
        dir_, name = os.path.split(out_dir)
        if dir_:
            os.makedirs(dir_, exist_ok=True)
        arcpy.management.CreateFileGDB(dir_, name)

    # Primary attempt: PairwiseClip (when available) or Clip
    result_path = out_path
    try:
        if hasattr(arcpy.analysis, "PairwiseClip"):
            logging.info("Running PairwiseClip …")
            arcpy.analysis.PairwiseClip(demographics_fc, buffers_for_clip, result_path)
        else:
            logging.info("Running Clip …")
            arcpy.analysis.Clip(demographics_fc, buffers_for_clip, result_path)
    except arcpy.ExecuteError as exc1:
        logging.warning("Primary clip failed: %s", exc1)
        # Fallback: Intersect polygons with buffer
        try:
            logging.info("Fallback: Intersect (polygons ∩ buffer) …")
            tmp = result_path + "_ix_tmp"
            arcpy.analysis.Intersect([demographics_fc, buffers_for_clip], tmp, "ALL", "", "INPUT")
            if arcpy.Exists(result_path):
                arcpy.management.Delete(result_path)
            arcpy.management.CopyFeatures(tmp, result_path)
            arcpy.management.Delete(tmp)
        except Exception:
            logging.error("Fallback Intersect also failed.\nGP Messages:\n%s", arcpy.GetMessages(2))
            raise
    finally:
        # A projected copy in scratch space is not kept; one in PROJECTED_BUFFERS_DIR is.
        if buffers_for_clip != buffers_fc and not PROJECTED_BUFFERS_DIR:
            try:
                arcpy.management.Delete(buffers_for_clip)
            except Exception as exc:  # noqa: BLE001
                logging.warning("Could not delete scratch copy '%s' (%s)", buffers_for_clip, exc)

    n = _count(result_path)
    logging.info(
        "Clip result: %s features at %s (SR=%s)",
        n,
        result_path,
        _sr_name(result_path),
    )
    if n == 0:
        logging.warning(
            "No demographic features intersect this service area, so its totals are zero. "
            "This is expected if it lies outside the supplied Census geography. Otherwise "
            "check:\n"
            "  • Extent/Mask env excludes overlaps (current env logged above).\n"
            "  • No actual overlap (check buffer distance and SR).\n"
            "  • Selection on inputs (layer with empty selection)."
        )
    else:
        check_geometry(result_path, what=f"Clipped demographics '{result_path}'")

    return str(result_path)


def summarize_fields(feature_class: str, fields: Iterable[str]) -> Dict[str, int]:
    """Sum a set of numeric fields and return rounded integers."""
    fields_list = list(fields)
    if not fields_list:
        return {}

    totals = {f: 0.0 for f in fields_list}
    with arcpy.da.SearchCursor(feature_class, fields_list) as cur:
        for row in cur:
            for i, f in enumerate(fields_list):
                val = row[i]
                if val is not None:
                    totals[f] += float(val)
    return {k: int(round(v)) for k, v in totals.items()}


def export_final_copy(
    in_feature_class: str,
    out_target: str,
    run_tag: str,
) -> str:
    """Copy features to final destination.

    If out_target ends with '.gdb', create a feature class '{run_tag}_service_buffer_data'.
    Otherwise treat out_target as a directory and write a shapefile with that name.
    """
    if out_target.lower().endswith(".gdb"):
        gdb = out_target
        if not arcpy.Exists(gdb):
            dir_, name = os.path.split(gdb)
            ensure_dir(dir_)
            arcpy.management.CreateFileGDB(dir_, name)
        out_name = f"{run_tag}_service_buffer_data"
        out_fc = os.path.join(gdb, out_name)
        if arcpy.Exists(out_fc):
            arcpy.management.Delete(out_fc)
        arcpy.management.CopyFeatures(in_feature_class, out_fc)
        return out_fc

    # shapefile directory
    ensure_dir(out_target)
    out_fc = os.path.join(out_target, f"{run_tag}_service_buffer_data.shp")
    if arcpy.Exists(out_fc):
        arcpy.management.Delete(out_fc)
    arcpy.management.CopyFeatures(in_feature_class, out_fc)
    return out_fc


# =============================================================================
# RUN LOG
# =============================================================================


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


def _sidecar_folder(final_export_target: str) -> str:
    """Return the folder that takes the per-route CSV and the run log.

    That is *final_export_target* itself when it is a folder, or the folder
    holding it when it is a file geodatabase.
    """
    if final_export_target.lower().endswith(".gdb"):
        return os.path.dirname(final_export_target)
    return final_export_target


def _in_geodatabase(path: str) -> bool:
    """Return True if *path* names a dataset inside a file geodatabase."""
    return any(part.lower().endswith(".gdb") for part in path.replace("\\", "/").split("/"))


def _layer_files(label: str, path: str) -> List[Tuple[str, str]]:
    """Return the ``(label, path)`` files that fingerprint a vector layer.

    A shapefile is fingerprinted by its .shp (geometry), .dbf (attributes), and
    .prj (coordinate system, which the areas are measured in); anything else,
    including a geodatabase feature class, is listed under its own path.
    """
    root, ext = os.path.splitext(path)
    if ext.lower() != ".shp":
        return [(label, path)]
    files = [(f"{label} .shp", path)]
    for sidecar in (".dbf", ".prj"):
        if os.path.isfile(root + sidecar):
            files.append((f"{label} {sidecar}", root + sidecar))
    return files


def input_fingerprints(
    stops_input_mode: str,
    stops_feature_class: str,
    gtfs_folder: str,
    demographics_fc: str,
) -> List[str]:
    """Return SHA-256 fingerprint lines for the inputs a run read, for provenance.

    In "gtfs" mode a folder feed fingerprints each GTFS file the run reads
    (``calendar.txt`` only when present) and a zipped feed the archive; in
    "shapefile" mode the stops layer is fingerprinted instead. A feature class
    inside a file geodatabase is not a single file, so it is listed without a
    digest.

    Args:
        stops_input_mode: ``"gtfs"`` or ``"shapefile"``.
        stops_feature_class: The stops layer read in "shapefile" mode.
        gtfs_folder: The GTFS folder or .zip read in "gtfs" mode.
        demographics_fc: The demographics layer the working copy was made from.

    Returns:
        Formatted "label: path" / "sha256: ..." line pairs for the run log.
    """
    targets: List[Tuple[str, str]] = []
    if stops_input_mode.lower() == "gtfs":
        if os.path.isdir(gtfs_folder):
            for name in ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt"):
                targets.append((f"GTFS {name}", os.path.join(gtfs_folder, name)))
            calendar_path = os.path.join(gtfs_folder, "calendar.txt")
            if os.path.isfile(calendar_path):
                targets.append(("GTFS calendar.txt", calendar_path))
        else:
            targets.append(("GTFS input", gtfs_folder))
    else:
        targets += _layer_files("Stops", stops_feature_class)
    targets += _layer_files("Demographics", demographics_fc)

    lines: List[str] = []
    for label, path in targets:
        lines.append(f"{label}: {path}")
        if _in_geodatabase(path):
            lines.append("  sha256: not computed (geodatabase feature class)")
        else:
            digest = sha256_of_file(path)
            lines.append(f"  sha256: {digest if digest else 'unreadable'}")
    return lines


def format_settings(rows: Sequence[Tuple[str, object]]) -> List[str]:
    """Return ``(label, value)`` pairs as aligned ``label: value`` run-log lines."""
    width = max((len(label) for label, _ in rows), default=0) + 2
    return [f"{(label + ':').ljust(width)}{value}" for label, value in rows]


def write_run_log(
    output_folder: str,
    effective_settings: Sequence[str],
    fingerprints: Sequence[str],
) -> bool:
    """Write ``<RUN_TAG>_runlog.txt`` into *output_folder*.

    When the script's source is readable, the config block is captured
    verbatim. Otherwise (e.g. a Jupyter kernel with no __file__) it falls back
    to a live snapshot of the config globals so a run still produces a
    configuration record. The effective-settings section records the values as
    resolved for this run, such as the output fields the demographics layer
    supports and the routes that produced results.

    Args:
        output_folder: Directory the run log is written into (created if needed).
        effective_settings: Pre-formatted lines describing the resolved
            settings for this run.
        fingerprints: Pre-formatted input fingerprint lines (from
            :func:`input_fingerprints`).

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    log_path = Path(output_folder) / f"{RUN_TAG}_runlog.txt"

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

    lines: List[str] = [
        "=" * 72,
        "GTFS SERVICE DEMOGRAPHICS (ARCPY) RUN LOG",
        "=" * 72,
        f"Run timestamp:    {datetime.now().isoformat(timespec='seconds')}",
        f"Output folder:    {output_folder}",
        f"Source script:    {source_label}",
        "",
        "-" * 72,
        "EFFECTIVE SETTINGS (as resolved for this run)",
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
        logging.info("Run log saved to '%s'.", log_path)
        return True
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False


def write_run_record(
    by_route: Optional[pd.DataFrame] = None, requested: Sequence[str] = ()
) -> bool:
    """Write this run's log beside its outputs; return whether it was written.

    Args:
        by_route: The per-route results, when per-route output ran.
        requested: The routes that per-route output was run for; used to record
            which of them produced results.

    Returns:
        ``True`` if the run log was written, ``False`` otherwise.
    """
    stops_mode = STOPS_INPUT_MODE.lower()
    settings: List[Tuple[str, object]] = [
        ("Run tag", RUN_TAG),
        ("Output mode", OUTPUT_MODE),
        ("Stops input mode", stops_mode),
    ]
    if stops_mode == "gtfs":
        settings += [
            ("GTFS input", GTFS_PATH),
            ("Routes", ", ".join(str(r) for r in GTFS_ROUTE_SHORT_NAMES or []) or "all"),
            (
                "Service IDs",
                ", ".join(str(s) for s in SERVICE_IDS_TO_INCLUDE) or "all (every trip, all days)",
            ),
        ]
    else:
        settings.append(("Stops layer", STOPS_FEATURE_CLASS))
    settings += [
        ("Demographics layer", DEMOGRAPHICS_FC),
        ("Final export target", FINAL_EXPORT_TARGET),
        ("Buffer distance (mi)", BUFFER_DISTANCE_MILES),
        (
            "Processing CRS",
            f"WKID {PROCESS_CRS_WKID}" if PROCESS_CRS_WKID else "none (inputs' own)",
        ),
        ("Output fields", ", ".join(resolved_clipped_fields(DEMOGRAPHICS_FC))),
    ]
    if by_route is not None:
        done = (
            set(by_route["route_short_name"].astype(str))
            if "route_short_name" in by_route.columns
            else set()
        )
        skipped = [r for r in requested if r not in done]
        settings += [
            ("Routes with results", f"{len(requested) - len(skipped)} of {len(requested)}"),
            ("Routes skipped", ", ".join(skipped) or "none"),
        ]
    return write_run_log(
        _sidecar_folder(FINAL_EXPORT_TARGET),
        format_settings(settings),
        input_fingerprints(STOPS_INPUT_MODE, STOPS_FEATURE_CLASS, GTFS_PATH, DEMOGRAPHICS_FC),
    )


# =============================================================================
# CONSOLIDATED EXECUTION HELPERS
# =============================================================================


def _verify_copy(path: str, expected: int, required: set[str]) -> None:
    """Retry short catalog visibility delays, then reject unreadable or incomplete copies."""
    for delay in (0, 0.35, 1.0):
        if delay:
            time.sleep(delay)
        try:
            if not arcpy.Exists(path):
                raise OSError(f"ArcGIS cannot find {path}")
            fields = {f.name.upper() for f in arcpy.ListFields(path)}
            if not fields or required - fields:
                raise OSError(f"Missing fields on {path}: {sorted(required - fields)}")
            count = int(arcpy.management.GetCount(path).getOutput(0))
            if count != expected:
                raise OSError(f"Copied {count:,} of {expected:,} polygons to {path}.")
            logging.info("Verified %s of %s polygons in %s", f"{count:,}", f"{expected:,}", path)
            return
        except (OSError, RuntimeError, arcpy.ExecuteError) as exc:
            issue = str(exc)
    raise OSError(issue)


def _copy_demographics(source_fc: str, run_tag: str) -> str:
    """Check CopyFeatures output before field calculations. Retry via a separate export."""
    expected = int(arcpy.management.GetCount(source_fc).getOutput(0))
    if expected <= 0:
        raise AllocationInputError(f"Empty demographics layer: {source_fc}")
    schema = detect_demog_schema(source_fc)
    required = {name.upper() for name in schema.resolved_inputs.values() if name}
    identity = {"CNT_ALLOC", "GEOID20", "FIPS"}
    required.update(identity.intersection(f.name.upper() for f in arcpy.ListFields(source_fc)))
    gdb = _scratch_gdb()
    failures = []
    for method in ("copy", "export"):
        path = arcpy.CreateUniqueName(f"demog_{method}_{_sanitize_name(run_tag)}", gdb)
        logging.info("Demographics %s: %s -> %s", method, source_fc, path)
        try:
            if method == "copy":
                result = arcpy.management.CopyFeatures(source_fc, path)
            else:
                result = arcpy.conversion.FeatureClassToFeatureClass(
                    source_fc, gdb, os.path.basename(path)
                )
            actual = str(result.getOutput(0))
            if Path(actual).resolve() != Path(path).resolve():
                raise OSError(f"Expected {path}, ArcGIS returned {actual}")
            _verify_copy(path, expected, required)
            return path
        except (OSError, RuntimeError, arcpy.ExecuteError) as exc:
            detail = f"{method}: {exc}"
            failures.append(detail)
            logging.warning("Unusable demographic working copy. %s", detail)
            _delete_temporary(path)
    raise AllocationInputError("Failed to copy demographics. " + " | ".join(failures))


def prepare_working_demographics(source_fc: str, run_tag: str = RUN_TAG) -> str:
    """Copy the demographics layer and give the copy authoritative original areas.

    The pipeline never writes into *source_fc*. Earlier versions wrote
    ``area_ac_og`` into it, for only the features near that run's buffer, so a
    later run, or the GeoPandas script, could read stale or blank areas back. The
    copy goes to the scratch geodatabase; ``area_ac_og`` is computed there for
    every feature from its full, unclipped polygon, replacing any value the source
    carried. Clips copy it, so the denominators stay those of the whole polygons.

    Args:
        source_fc: The demographics feature class or shapefile (read only).
        run_tag: Names the working copy.

    Returns:
        Path to the working copy, registered as prepared.

    Raises:
        AllocationInputError: The source geometry is invalid, or a polygon has no
            usable area.
    """
    work = _copy_demographics(source_fc, run_tag)
    if field_exists(work, ORIGINAL_AREA_FIELD):
        logging.warning(
            "'%s' already carries '%s' (earlier runs of this script wrote partial areas "
            "into their input). Its values are ignored: original areas are recomputed on "
            "the working copy and the source is left unchanged. Delete that field from "
            "the source so other tools do not trust it.",
            source_fc,
            ORIGINAL_AREA_FIELD,
        )
    check_geometry(work, what=f"Demographics layer '{source_fc}'", error=AllocationInputError)
    add_original_area_acres(work)

    problems: Dict[str, List[Any]] = {}
    with arcpy.da.SearchCursor(work, ["OID@", ORIGINAL_AREA_FIELD]) as cur:
        for oid, value in cur:
            number, problem = _parse_count(value)
            if problem is None and number == 0:
                problem = "zero"
            if problem is not None:
                problems.setdefault(f"{problem} area", []).append(oid)
    if problems:
        raise AllocationInputError(
            f"Demographics layer '{source_fc}': {_summarize_problems(problems)}; these "
            "polygons cannot carry counts."
        )
    _PREPARED_WORKING_FCS.add(work)
    return work


def _process_service_area_from_stops_layer(
    stops_layer: str,
    run_tag: str,
    *,
    export_final: bool,
    final_export_target: str,
    demographics_fc: str,
    buffered_path: Optional[str] = None,
    dissolved_path: Optional[str] = None,
    clipped_path: Optional[str] = None,
) -> Tuple[Dict[str, int], Optional[str]]:
    """Run the buffer→dissolve→clip→synthetics→summaries pipeline for any stops layer.

    *demographics_fc* must be a working copy from
    :func:`prepare_working_demographics`: only it carries verified original areas,
    and nothing here writes to it. When disk paths are provided for
    buffered/dissolved/clipped, they are used. Otherwise, unique in_memory paths are
    allocated (per-route use case).

    Raises:
        ValueError: *demographics_fc* was not prepared.
        AllocationInputError: An original area, demographic value, or covered
            fraction is unusable.
        ServiceAreaGeometryError: Buffering, dissolving, or clipping produced
            invalid geometry or lost coverage.
    """
    if demographics_fc not in _PREPARED_WORKING_FCS:
        raise ValueError(
            f"'{demographics_fc}' is not a prepared working copy; pass the path returned by "
            "prepare_working_demographics() so original areas are verified and the source "
            "is never modified."
        )

    # Allocate paths if not given
    buffered_path = buffered_path or _route_scoped_temp("buffered_stops", run_tag)
    dissolved_path = dissolved_path or _route_scoped_temp("dissolved_buffers", run_tag)
    clipped_path = clipped_path or _route_scoped_temp("clipped_demog", run_tag)

    # 1) Buffer (checked: one valid buffer per stop, containing it)
    logging.info("Buffering stops (%s)…", run_tag)
    buffered = buffer_stops(stops_layer, buffered_path, BUFFER_DISTANCE_MILES, what=run_tag)

    # 2) Dissolve (checked: valid, and covering every buffer)
    logging.info("Dissolving buffers (%s)…", run_tag)
    dissolved = dissolve_buffers(buffered, dissolved_path, what=run_tag)

    # 2b) Diagnostics: compute area of dissolved
    area_m2 = _geom_area_m2(dissolved)
    if area_m2 is not None:
        logging.info("Diagnostics: dissolved geodesic area = %.2f sq.m", area_m2)

    # 3) Clip the working copy; each clipped piece inherits its polygon's
    #    full-polygon area_ac_og, computed once in prepare_working_demographics.
    logging.info("Clipping demographics (%s)…", run_tag)
    clipped = clip_demographics_to_buffers(demographics_fc, dissolved, clipped_path)

    # 4) Areas and validated covered fractions on the clipped output
    add_clipped_area_and_percentage(clipped)

    # 5) Synthetic metrics (auto-detected schema from original FC; resolved again on clip)
    outputs, _strategy_map = add_synthetic_fields(
        clipped,
        area_pct_field="area_perc",
        demographics_fc_for_schema=DEMOGRAPHICS_FC,
    )

    # 6) Summaries
    fields_for_summary = resolved_clipped_fields(DEMOGRAPHICS_FC) if outputs else []
    totals = summarize_fields(clipped, fields_for_summary)

    # Optional export to disk/GDB
    exported_path: Optional[str] = None
    if export_final:
        exported_path = export_final_copy(clipped, final_export_target, run_tag)

    return totals, exported_path


def _run_network_total(stops_layer: str, *, demographics_fc: str) -> None:
    """Whole-network summary using the already-prepared stops layer.

    *demographics_fc* is the working copy from :func:`prepare_working_demographics`.
    Blank paths use the private geodatabase during a full run.
    """
    workspace = _RUN_GDB.get()

    def intermediate(configured: str, name: str) -> Optional[str]:
        return configured or (os.path.join(workspace, name) if workspace else None)

    logging.info("Buffering stops to %s mi", BUFFER_DISTANCE_MILES)

    svc_totals, exported = _process_service_area_from_stops_layer(
        stops_layer=stops_layer,
        run_tag=RUN_TAG,
        export_final=True,
        final_export_target=FINAL_EXPORT_TARGET,
        demographics_fc=demographics_fc,
        buffered_path=intermediate(BUFFERED_STOPS_OUT, "stop_buffers"),
        dissolved_path=intermediate(DISSOLVED_BUFFERS_OUT, "dissolved"),
        clipped_path=intermediate(CLIPPED_DEMOGRAPHICS_OUT, "clipped"),
    )

    logging.info("[%s] Service buffer totals (area-weighted, rounded):", RUN_TAG)
    for k in resolved_clipped_fields(DEMOGRAPHICS_FC):
        logging.info("  %s: %s", k, f"{svc_totals.get(k, 0):,}")

    if exported:
        logging.info("Final export: %s", exported)


def _run_by_route(
    gtfs_folder: str,
    route_short_names: Sequence[str],
    service_ids: Optional[Sequence[str]] = None,
    *,
    demographics_fc: str,
) -> pd.DataFrame:
    """Per-route summaries (GTFS only). Returns a DataFrame of results.

    For each route_short_name, rebuilds its own stops layer from GTFS (trips on
    *service_ids* only), runs the service-area pipeline (in_memory by default) on
    the working copy *demographics_fc*, and collects totals. A route with no trips
    on *service_ids* is skipped with a warning.
    """
    gtfs = load_gtfs_data(gtfs_folder, files=_STOP_FILTER_FILES, dtype=str)
    results: List[Dict[str, int | str]] = []
    for route_sn in route_short_names:
        tag = f"{RUN_TAG}_route_{_sanitize_name(route_sn)}"
        logging.info("Processing route %s", route_sn)

        # Build a route-scoped stops layer directly from GTFS
        try:
            stops_layer = make_stops_layer(
                mode="gtfs",
                gtfs_folder=gtfs_folder,
                route_short_names=[route_sn],
                service_ids=service_ids,
                layer_name=f"stops_{_sanitize_name(route_sn)}",
                gtfs=gtfs,
            )
        except RoutesNotInServiceError as exc:
            logging.warning("Skipping route %s: %s", route_sn, exc)
            continue

        totals, exported = _process_service_area_from_stops_layer(
            stops_layer=stops_layer,
            run_tag=tag,
            export_final=BY_ROUTE_EXPORT_FEATURES,
            final_export_target=FINAL_EXPORT_TARGET,
            demographics_fc=demographics_fc,
        )

        row: Dict[str, int | str] = {"route_short_name": str(route_sn)}
        for k in resolved_clipped_fields(DEMOGRAPHICS_FC):
            row[k] = int(totals.get(k, 0))
        results.append(row)

        if BY_ROUTE_EXPORT_FEATURES and exported:
            logging.info("  Exported per-route features: %s", exported)

    if not results:
        logging.warning("No route produced per-route results.")
        return pd.DataFrame()
    df = pd.DataFrame(results).sort_values("route_short_name").reset_index(drop=True)

    # CSV output adjacent to the target (folder or alongside GDB)
    if BY_ROUTE_WRITE_CSV and not df.empty:
        out_dir = _sidecar_folder(FINAL_EXPORT_TARGET)
        ensure_dir(out_dir)
        csv_path = os.path.join(out_dir, f"{RUN_TAG}_by_route_summary.csv")
        df.to_csv(csv_path, index=False)
        logging.info("Per-route summary written: %s", csv_path)

    # Console view
    if not df.empty:
        cols = ["route_short_name"] + resolved_clipped_fields(DEMOGRAPHICS_FC)
        logging.info(
            "Per-route totals (area-weighted, rounded):\n%s", df[cols].to_string(index=False)
        )

    return df


# =============================================================================
# MAIN
# =============================================================================
def main() -> int:
    """Run the end-to-end pipeline according to OUTPUT_MODE.

    Returns:
        Process exit code: 0 on success, 1 on failure (including demographic
        values, areas, or generated geometry that fail validation, and a run log
        that could not be written while REQUIRE_RUN_LOG is set), 2 if required
        CONFIGURATION values are still placeholders, a requested service_id has
        no trips in the feed, or the selected routes have none on that day.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if GTFS_PATH == r"Path\To\Your\GTFS_Folder":
        logging.warning(
            "GTFS_PATH is still set to a placeholder value. "
            "Please update it in the CONFIGURATION section before running."
        )
        return 2

    arcpy.env.overwriteOutput = OVERWRITE_OUTPUTS

    # Basic input checks (mode-specific)
    m = STOPS_INPUT_MODE.lower()
    if m == "shapefile":
        if not arcpy.Exists(STOPS_FEATURE_CLASS):
            raise FileNotFoundError(f"Stops feature class not found: {STOPS_FEATURE_CLASS}")
    elif m == "gtfs":
        if not os.path.exists(GTFS_PATH):
            raise FileNotFoundError(f"GTFS feed not found: {GTFS_PATH}")
    else:
        raise ValueError("STOPS_INPUT_MODE must be 'shapefile' or 'gtfs'.")

    if not arcpy.Exists(DEMOGRAPHICS_FC):
        raise FileNotFoundError(f"Input not found: {DEMOGRAPHICS_FC}")

    # Prepare stops layer (network scope) once
    logging.info("Preparing stops layer...")
    try:
        if m == "gtfs":
            # calendar.txt is logged in full so the user can confirm (or pick) the
            # service_id; a requested service_id with no trips stops the run here.
            _check_service_selection(GTFS_PATH, SERVICE_IDS_TO_INCLUDE)
        stops_layer = make_stops_layer(
            mode=STOPS_INPUT_MODE,
            shapefile_fc=STOPS_FEATURE_CLASS,
            gtfs_folder=GTFS_PATH,
            route_short_names=GTFS_ROUTE_SHORT_NAMES,
            service_ids=SERVICE_IDS_TO_INCLUDE,
            layer_name="stops_for_buffering",
        )
    except ServiceSelectionError as exc:
        # A configuration problem, not a crash: report the fix without a traceback.
        logging.error("%s", exc)
        return 2

    mode = OUTPUT_MODE.lower().strip()
    if mode not in {"network", "by_route", "both"}:
        raise ValueError("OUTPUT_MODE must be one of {'network','by_route','both'}.")

    run_by_route = mode in {"by_route", "both"}
    run_network = mode in {"network", "both"}
    routes_to_run: List[str] = []
    if run_by_route:
        if STOPS_INPUT_MODE.lower() != "gtfs":
            raise RuntimeError(
                "Per-route output requires STOPS_INPUT_MODE='gtfs' so that "
                "stops can be reconstructed by route_short_name."
            )
        routes_to_run = _routes_to_run(GTFS_PATH, GTFS_ROUTE_SHORT_NAMES)
        logging.info("Per-route output: %d route(s) to process.", len(routes_to_run))

    working_fc: Optional[str] = None
    by_route_df: Optional[pd.DataFrame] = None
    try:
        # Analysis fields are written only to this copy, never to DEMOGRAPHICS_FC.
        with _coverage_workspace():
            try:
                working_fc = prepare_working_demographics(DEMOGRAPHICS_FC, run_tag=RUN_TAG)
                if run_network:
                    _run_network_total(stops_layer, demographics_fc=working_fc)
                if run_by_route:
                    by_route_df = _run_by_route(
                        GTFS_PATH,
                        routes_to_run,
                        SERVICE_IDS_TO_INCLUDE,
                        demographics_fc=working_fc,
                    )
            finally:
                if working_fc is not None:
                    _PREPARED_WORKING_FCS.discard(working_fc)
                    _delete_temporary(working_fc)
    except (AllocationInputError, ServiceAreaGeometryError) as exc:
        # Bad input data or geometry: the message names what to fix, so no traceback.
        logging.error("Processing stopped: %s", exc)
        return 1
    except arcpy.ExecuteError:
        logging.exception("ArcGIS coverage failed: %s", arcpy.GetMessages(2))
        return 1

    if not write_run_record(by_route_df, routes_to_run) and REQUIRE_RUN_LOG:
        logging.error(
            "Run log could not be written to '%s', so this run's outputs have no "
            "configuration record. Set REQUIRE_RUN_LOG = False to suppress this error "
            "when a sidecar file is genuinely impossible.",
            _sidecar_folder(FINAL_EXPORT_TARGET),
        )
        return 1

    logging.info("Processing completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
