"""Detect potential typos in GTFS stop names using spatial and fuzzy matching.

This script buffers GTFS stops, spatially joins them with nearby roadway
centerlines, and uses fuzzy string comparison to flag discrepancies between
stop names and adjacent road names.

Inputs:
    - GTFS 'stops.txt' file
    - Roadway centerline shapefile
    - Configuration parameters (paths, CRS, buffer distance, similarity threshold)
    - Optional user input for mapping non-standard roadway field names

Outputs:
    - CSV listing potential stop name typos and similarity scores. The CSV is
      rewritten on every run; a run with no findings writes a header-only CSV.
    - Separate street_type_mismatches.csv when CHECK_STREET_TYPES is enabled.
      A correction needs a same-base road within the candidate radius and
      exactly one recognized type within the larger ambiguity radius. These
      are review suggestions, not proof that the stop name is wrong.
      Street types are those in USPS Publication 28, Appendix C1
      (https://pe.usps.com/text/pub28/28apc_002.htm),
      plus STREET_TYPE_ALIASES.
    - A <output stem>_runlog.txt sidecar next to each CSV written, with the
      run timestamp, a run summary (including the roadway column mapping
      chosen at the prompts), and the CONFIGURATION block verbatim.

Typical usage:
    Update the paths in the CONFIGURATION section and run from a shell or a
    Jupyter notebook.
"""

from __future__ import annotations

import datetime as _dt  # aliased: notebooks often rebind 'datetime' to the module
import logging
import math
import os
import re
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import geopandas as gpd
import pandas as pd
from pyproj import CRS
from rapidfuzz import fuzz, process

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Paths to input files
GTFS_FOLDER = r"path\to\your\GTFS\folder"  # Replace with your GTFS folder path

# A .zip holding the shapefile also works.
ROADWAYS_PATH = r"path\to\your\roadways.shp"  # Replace with your roadways centerline shapefile path

# Output settings
OUTPUT_DIR = r"path\to\output\directory"  # Replace with your desired output directory
OUTPUT_CSV_NAME = "potential_typos.csv"
OUTPUT_CSV_PATH = os.path.join(OUTPUT_DIR, OUTPUT_CSV_NAME)

# Coordinate Reference Systems
STOPS_CRS = "EPSG:4326"  # WGS84 Latitude/Longitude. Typically standard for GTFS stops.
TARGET_CRS = "EPSG:2248"  # Projected CRS for spatial analysis (adjust as needed).

# Processing parameters
SIMILARITY_THRESHOLD = 80  # 0-100, higher number yields fewer results

# Buffer distance configuration
BUFFER_DISTANCE_VALUE = 50
BUFFER_DISTANCE_UNIT = "feet"  # 'feet', 'meters', or 'us survey foot'

# Suffix candidates must be within the candidate radius. Competing variants
# are checked within the larger ambiguity radius. Both use BUFFER_DISTANCE_UNIT
# and are independent of the fuzzy check's BUFFER_DISTANCE_VALUE. Suitable
# values depend on the local road layout.
CHECK_STREET_TYPES = True
STREET_TYPE_CANDIDATE_DISTANCE_VALUE = 100
STREET_TYPE_AMBIGUITY_DISTANCE_VALUE = 200
STREET_TYPE_OUTPUT_CSV_NAME = "street_type_mismatches.csv"

# Street types come from the USPS list below the CONFIGURATION section
# (Publication 28, Appendix C1, Street Suffix Abbreviations:
# https://pe.usps.com/text/pub28/28apc_002.htm).
# Add local spellings here as lower-case spelling -> USPS standard
# abbreviation; they take precedence over the USPS list. Map a spelling to ""
# to stop recognizing it. Unrecognized types are not proposed as corrections.
# These aliases do not change the existing fuzzy typo check's normalization.
STREET_TYPE_ALIASES = {
    "la": "LN",  # Local stop-name abbreviation, e.g. WILTSHIRE LA.
}

# Roadway Shapefile Column Configuration
REQUIRED_COLUMNS_ROADWAY = [
    "RW_PREFIX",
    "RW_TYPE_US",
    "RW_SUFFIX",
    "RW_SUFFIX_",
    "FULLNAME",
]

DESCRIPTIONS_ROADWAY = {
    "RW_PREFIX": "Directional prefix (e.g., 'N' in 'N Washington St')",
    "RW_TYPE_US": "Street type (e.g., 'St' in 'N Washington St')",
    "RW_SUFFIX": "Directional suffix (e.g., 'SE' in 'Park St SE')",
    "RW_SUFFIX_": "Additional suffix (e.g., 'EB' in 'RT267 EB')",
    "FULLNAME": "Full street name",
}

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write makes the script exit with code 1 so the
# analyst is never left with an output that lacks a matching configuration
# record. Set to False only when writing to a location where a sidecar file
# cannot be created (e.g. a read-only share).
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

# =============================================================================
# REFERENCE DATA
# =============================================================================

# Street suffixes from USPS Publication 28, Appendix C1, Street Suffix
# Abbreviations: https://pe.usps.com/text/pub28/28apc_002.htm
# Postal Service standard abbreviation -> the primary suffix name(s) and the
# commonly used spellings the table lists. Where two primary names share a
# standard (PARK and PARKS), their spellings are merged.
USPS_STREET_SUFFIXES: dict[str, tuple[str, ...]] = {
    "ALY": ("ALLEY", "ALLEE", "ALLY", "ALY"),
    "ANX": ("ANEX", "ANNEX", "ANNX", "ANX"),
    "ARC": ("ARCADE", "ARC"),
    "AVE": ("AVENUE", "AV", "AVE", "AVEN", "AVENU", "AVN", "AVNUE"),
    "BYU": ("BAYOU", "BAYOO"),
    "BCH": ("BEACH", "BCH"),
    "BND": ("BEND", "BND"),
    "BLF": ("BLUFF", "BLF", "BLUF"),
    "BLFS": ("BLUFFS",),
    "BTM": ("BOTTOM", "BOT", "BTM", "BOTTM"),
    "BLVD": ("BOULEVARD", "BLVD", "BOUL", "BOULV"),
    "BR": ("BRANCH", "BR", "BRNCH"),
    "BRG": ("BRIDGE", "BRDGE", "BRG"),
    "BRK": ("BROOK", "BRK"),
    "BRKS": ("BROOKS",),
    "BG": ("BURG",),
    "BGS": ("BURGS",),
    "BYP": ("BYPASS", "BYP", "BYPA", "BYPAS", "BYPS"),
    "CP": ("CAMP", "CP", "CMP"),
    "CYN": ("CANYON", "CANYN", "CNYN"),
    "CPE": ("CAPE", "CPE"),
    "CSWY": ("CAUSEWAY", "CAUSWA", "CSWY"),
    "CTR": ("CENTER", "CEN", "CENT", "CENTR", "CENTRE", "CNTER", "CNTR", "CTR"),
    "CTRS": ("CENTERS",),
    "CIR": ("CIRCLE", "CIR", "CIRC", "CIRCL", "CRCL", "CRCLE"),
    "CIRS": ("CIRCLES",),
    "CLF": ("CLIFF", "CLF"),
    "CLFS": ("CLIFFS", "CLFS"),
    "CLB": ("CLUB", "CLB"),
    "CMN": ("COMMON",),
    "CMNS": ("COMMONS",),
    "COR": ("CORNER", "COR"),
    "CORS": ("CORNERS", "CORS"),
    "CRSE": ("COURSE", "CRSE"),
    "CT": ("COURT", "CT"),
    "CTS": ("COURTS", "CTS"),
    "CV": ("COVE", "CV"),
    "CVS": ("COVES",),
    "CRK": ("CREEK", "CRK"),
    "CRES": ("CRESCENT", "CRES", "CRSENT", "CRSNT"),
    "CRST": ("CREST",),
    "XING": ("CROSSING", "CRSSNG", "XING"),
    "XRD": ("CROSSROAD",),
    "XRDS": ("CROSSROADS",),
    "CURV": ("CURVE",),
    "DL": ("DALE", "DL"),
    "DM": ("DAM", "DM"),
    "DV": ("DIVIDE", "DIV", "DV", "DVD"),
    "DR": ("DRIVE", "DR", "DRIV", "DRV"),
    "DRS": ("DRIVES",),
    "EST": ("ESTATE", "EST"),
    "ESTS": ("ESTATES", "ESTS"),
    "EXPY": ("EXPRESSWAY", "EXP", "EXPR", "EXPRESS", "EXPW", "EXPY"),
    "EXT": ("EXTENSION", "EXT", "EXTN", "EXTNSN"),
    "EXTS": ("EXTENSIONS", "EXTS"),
    "FALL": ("FALL",),
    "FLS": ("FALLS", "FLS"),
    "FRY": ("FERRY", "FRRY", "FRY"),
    "FLD": ("FIELD", "FLD"),
    "FLDS": ("FIELDS", "FLDS"),
    "FLT": ("FLAT", "FLT"),
    "FLTS": ("FLATS", "FLTS"),
    "FRD": ("FORD", "FRD"),
    "FRDS": ("FORDS",),
    "FRST": ("FOREST", "FORESTS", "FRST"),
    "FRG": ("FORGE", "FORG", "FRG"),
    "FRGS": ("FORGES",),
    "FRK": ("FORK", "FRK"),
    "FRKS": ("FORKS", "FRKS"),
    "FT": ("FORT", "FRT", "FT"),
    "FWY": ("FREEWAY", "FREEWY", "FRWAY", "FRWY", "FWY"),
    "GDN": ("GARDEN", "GARDN", "GRDEN", "GRDN"),
    "GDNS": ("GARDENS", "GDNS", "GRDNS"),
    "GTWY": ("GATEWAY", "GATEWY", "GATWAY", "GTWAY", "GTWY"),
    "GLN": ("GLEN", "GLN"),
    "GLNS": ("GLENS",),
    "GRN": ("GREEN", "GRN"),
    "GRNS": ("GREENS",),
    "GRV": ("GROVE", "GROV", "GRV"),
    "GRVS": ("GROVES",),
    "HBR": ("HARBOR", "HARB", "HARBR", "HBR", "HRBOR"),
    "HBRS": ("HARBORS",),
    "HVN": ("HAVEN", "HVN"),
    "HTS": ("HEIGHTS", "HT", "HTS"),
    "HWY": ("HIGHWAY", "HIGHWY", "HIWAY", "HIWY", "HWAY", "HWY"),
    "HL": ("HILL", "HL"),
    "HLS": ("HILLS", "HLS"),
    "HOLW": ("HOLLOW", "HLLW", "HOLLOWS", "HOLW", "HOLWS"),
    "INLT": ("INLET", "INLT"),
    "IS": ("ISLAND", "IS", "ISLND"),
    "ISS": ("ISLANDS", "ISLNDS", "ISS"),
    "ISLE": ("ISLE", "ISLES"),
    "JCT": ("JUNCTION", "JCT", "JCTION", "JCTN", "JUNCTN", "JUNCTON"),
    "JCTS": ("JUNCTIONS", "JCTNS", "JCTS"),
    "KY": ("KEY", "KY"),
    "KYS": ("KEYS", "KYS"),
    "KNL": ("KNOLL", "KNL", "KNOL"),
    "KNLS": ("KNOLLS", "KNLS"),
    "LK": ("LAKE", "LK"),
    "LKS": ("LAKES", "LKS"),
    "LAND": ("LAND",),
    "LNDG": ("LANDING", "LNDG", "LNDNG"),
    "LN": ("LANE", "LN"),
    "LGT": ("LIGHT", "LGT"),
    "LGTS": ("LIGHTS",),
    "LF": ("LOAF", "LF"),
    "LCK": ("LOCK", "LCK"),
    "LCKS": ("LOCKS", "LCKS"),
    "LDG": ("LODGE", "LDG", "LDGE", "LODG"),
    "LOOP": ("LOOP", "LOOPS"),
    "MALL": ("MALL",),
    "MNR": ("MANOR", "MNR"),
    "MNRS": ("MANORS", "MNRS"),
    "MDW": ("MEADOW",),
    "MDWS": ("MEADOWS", "MDW", "MDWS", "MEDOWS"),
    "MEWS": ("MEWS",),
    "ML": ("MILL",),
    "MLS": ("MILLS",),
    "MSN": ("MISSION", "MISSN", "MSSN"),
    "MTWY": ("MOTORWAY",),
    "MT": ("MOUNT", "MNT", "MT"),
    "MTN": ("MOUNTAIN", "MNTAIN", "MNTN", "MOUNTIN", "MTIN", "MTN"),
    "MTNS": ("MOUNTAINS", "MNTNS"),
    "NCK": ("NECK", "NCK"),
    "ORCH": ("ORCHARD", "ORCH", "ORCHRD"),
    "OVAL": ("OVAL", "OVL"),
    "OPAS": ("OVERPASS",),
    "PARK": ("PARK", "PRK", "PARKS"),
    "PKWY": ("PARKWAY", "PARKWY", "PKWAY", "PKWY", "PKY", "PARKWAYS", "PKWYS"),
    "PASS": ("PASS",),
    "PSGE": ("PASSAGE",),
    "PATH": ("PATH", "PATHS"),
    "PIKE": ("PIKE", "PIKES"),
    "PNE": ("PINE",),
    "PNES": ("PINES", "PNES"),
    "PL": ("PLACE", "PL"),
    "PLN": ("PLAIN", "PLN"),
    "PLNS": ("PLAINS", "PLNS"),
    "PLZ": ("PLAZA", "PLZ", "PLZA"),
    "PT": ("POINT", "PT"),
    "PTS": ("POINTS", "PTS"),
    "PRT": ("PORT", "PRT"),
    "PRTS": ("PORTS", "PRTS"),
    "PR": ("PRAIRIE", "PR", "PRR"),
    "RADL": ("RADIAL", "RAD", "RADIEL", "RADL"),
    "RAMP": ("RAMP",),
    "RNCH": ("RANCH", "RANCHES", "RNCH", "RNCHS"),
    "RPD": ("RAPID", "RPD"),
    "RPDS": ("RAPIDS", "RPDS"),
    "RST": ("REST", "RST"),
    "RDG": ("RIDGE", "RDG", "RDGE"),
    "RDGS": ("RIDGES", "RDGS"),
    "RIV": ("RIVER", "RIV", "RVR", "RIVR"),
    "RD": ("ROAD", "RD"),
    "RDS": ("ROADS", "RDS"),
    "RTE": ("ROUTE",),
    "ROW": ("ROW",),
    "RUE": ("RUE",),
    "RUN": ("RUN",),
    "SHL": ("SHOAL", "SHL"),
    "SHLS": ("SHOALS", "SHLS"),
    "SHR": ("SHORE", "SHOAR", "SHR"),
    "SHRS": ("SHORES", "SHOARS", "SHRS"),
    "SKWY": ("SKYWAY",),
    "SPG": ("SPRING", "SPG", "SPNG", "SPRNG"),
    "SPGS": ("SPRINGS", "SPGS", "SPNGS", "SPRNGS"),
    "SPUR": ("SPUR", "SPURS"),
    "SQ": ("SQUARE", "SQ", "SQR", "SQRE", "SQU"),
    "SQS": ("SQUARES", "SQRS"),
    "STA": ("STATION", "STA", "STATN", "STN"),
    "STRA": ("STRAVENUE", "STRA", "STRAV", "STRAVEN", "STRAVN", "STRVN", "STRVNUE"),
    "STRM": ("STREAM", "STREME", "STRM"),
    "ST": ("STREET", "STRT", "ST", "STR"),
    "STS": ("STREETS",),
    "SMT": ("SUMMIT", "SMT", "SUMIT", "SUMITT"),
    "TER": ("TERRACE", "TER", "TERR"),
    "TRWY": ("THROUGHWAY",),
    "TRCE": ("TRACE", "TRACES", "TRCE"),
    "TRAK": ("TRACK", "TRACKS", "TRAK", "TRK", "TRKS"),
    "TRFY": ("TRAFFICWAY",),
    "TRL": ("TRAIL", "TRAILS", "TRL", "TRLS"),
    "TRLR": ("TRAILER", "TRLR", "TRLRS"),
    "TUNL": ("TUNNEL", "TUNEL", "TUNL", "TUNLS", "TUNNELS", "TUNNL"),
    "TPKE": ("TURNPIKE", "TRNPK", "TURNPK"),
    "UPAS": ("UNDERPASS",),
    "UN": ("UNION", "UN"),
    "UNS": ("UNIONS",),
    "VLY": ("VALLEY", "VALLY", "VLLY", "VLY"),
    "VLYS": ("VALLEYS", "VLYS"),
    "VIA": ("VIADUCT", "VDCT", "VIA", "VIADCT"),
    "VW": ("VIEW", "VW"),
    "VWS": ("VIEWS", "VWS"),
    "VLG": ("VILLAGE", "VILL", "VILLAG", "VILLG", "VILLIAGE", "VLG"),
    "VLGS": ("VILLAGES", "VLGS"),
    "VL": ("VILLE", "VL"),
    "VIS": ("VISTA", "VIS", "VIST", "VST", "VSTA"),
    "WALK": ("WALK", "WALKS"),
    "WALL": ("WALL",),
    "WAY": ("WAY", "WY"),
    "WAYS": ("WAYS",),
    "WL": ("WELL",),
    "WLS": ("WELLS", "WLS"),
}


# =============================================================================
# FUNCTIONS
# =============================================================================


def get_crs_unit(crs_code: str) -> Optional[str]:
    """Determine the linear unit of a CRS.

    Args:
        crs_code: The CRS code (e.g., "EPSG:4326").

    Returns:
        str or None: The unit name if found, otherwise None.
    """
    try:
        crs = CRS.from_user_input(crs_code)
        if crs.axis_info:
            return crs.axis_info[0].unit_name
        logging.error("CRS has no axis information.")
        return None
    except ValueError as err:
        logging.error("Error determining CRS unit: %s", err)
        return None


# Metres per unit for the buffer units a user may configure. Keys are
# lower-case aliases, including the spellings PyProj reports (e.g. "metre").
UNIT_TO_METRES: Dict[str, float] = {
    "m": 1.0,
    "meter": 1.0,
    "meters": 1.0,
    "metre": 1.0,
    "metres": 1.0,
    "ft": 0.3048,
    "foot": 0.3048,
    "feet": 0.3048,
    "us survey foot": 1200 / 3937,
    "us survey feet": 1200 / 3937,
    "ftus": 1200 / 3937,
}


def convert_buffer_distance(value: float, from_unit: str, crs_code: str) -> float:
    """Convert a buffer distance into the linear units of a projected CRS.

    Uses the CRS's own numeric unit-conversion factor (metres per unit), so
    any projected CRS works regardless of how PyProj spells its unit name.

    Args:
        value (float): The distance value to convert.
        from_unit (str): The unit of the input value; a key of
            :data:`UNIT_TO_METRES` (e.g., "feet", "meters", "metre").
        crs_code (str): The target CRS (e.g., "EPSG:2248").

    Returns:
        float: The distance expressed in the CRS's linear units.

    Raises:
        ValueError: If ``from_unit`` is unknown or the CRS is not projected.
    """
    from_factor = UNIT_TO_METRES.get(from_unit.strip().lower())
    if from_factor is None:
        raise ValueError(
            f"Buffer unit '{from_unit}' not supported; use one of {sorted(UNIT_TO_METRES)}."
        )
    crs = CRS.from_user_input(crs_code)
    if not crs.is_projected or not crs.axis_info:
        raise ValueError(f"CRS {crs_code} is not a projected CRS with linear units.")
    crs_factor = crs.axis_info[0].unit_conversion_factor  # metres per CRS unit
    return value * from_factor / crs_factor


# -----------------------------------------------------------------------------
# DATA LOADING FUNCTIONS
# -----------------------------------------------------------------------------


def load_stops(stops_df: pd.DataFrame, crs: str = STOPS_CRS) -> gpd.GeoDataFrame:
    """Validate an in-memory GTFS stops DataFrame and return a GeoDataFrame.

    Args:
        stops_df (pandas.DataFrame): Frame created by `load_gtfs_data(..., files=["stops.txt"])`.
        crs (str, optional): CRS to assign to the resulting GeoDataFrame.
            Defaults to STOPS_CRS.

    Returns:
        geopandas.GeoDataFrame: Stops with point geometries in the requested CRS.

    Raises:
        ValueError: If required columns are missing or a non-blank lat/lon
            cannot be cast to float. Rows with blank coordinates (allowed by
            GTFS for some location types) are dropped with a warning.
    """
    required_cols = ["stop_id", "stop_name", "stop_lat", "stop_lon"]
    missing = [c for c in required_cols if c not in stops_df.columns]
    if missing:
        raise ValueError(f"Required columns missing from stops.txt: {', '.join(missing)}")

    # Ensure numeric latitude / longitude
    stops_df = stops_df.copy()
    blank = pd.Series(False, index=stops_df.index)
    for col in ("stop_lat", "stop_lon"):
        text = stops_df[col].astype("string").str.strip()
        blank |= text.isna() | (text == "")
    if blank.any():
        logging.warning("Dropping %d stop(s) with blank coordinates.", int(blank.sum()))
        stops_df = stops_df.loc[~blank].copy()
    stops_df["stop_lat"] = stops_df["stop_lat"].astype(float)
    stops_df["stop_lon"] = stops_df["stop_lon"].astype(float)

    gdf = gpd.GeoDataFrame(
        stops_df,
        geometry=gpd.points_from_xy(stops_df["stop_lon"], stops_df["stop_lat"]),
        crs=crs,
    )
    return gdf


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


def load_roadways(roadways_path: str) -> gpd.GeoDataFrame:
    """Load the roadway shapefile and return a GeoDataFrame.

    Args:
        roadways_path (str): The file path to the roadway shapefile.

    Returns:
        gpd.GeoDataFrame: A GeoDataFrame containing the roadway data.
    """
    return (
        load_shapefile(str(roadways_path))
        if str(roadways_path).lower().endswith(".zip")
        else gpd.read_file(roadways_path)
    )


# -----------------------------------------------------------------------------
# DATA PROCESSING FUNCTIONS
# -----------------------------------------------------------------------------


def map_roadway_columns(roadways_gdf: gpd.GeoDataFrame) -> Dict[str, str]:
    """Map the required roadway columns.

    Prompts the user to input the correct column names if missing.

    Args:
        roadways_gdf (gpd.GeoDataFrame): The GeoDataFrame containing roadway data.

    Returns:
        dict: A dictionary mapping required column names to their actual names in the
        GeoDataFrame (expected -> actual). Use :func:`apply_roadway_column_mapping`
        to give the data the expected names.
    """
    column_mapping = {}
    for col in REQUIRED_COLUMNS_ROADWAY:
        if col in roadways_gdf.columns:
            column_mapping[col] = col
        else:
            logging.warning("The column '%s' is missing from the roadway shapefile.", col)
            logging.info("Description: %s", DESCRIPTIONS_ROADWAY[col])
            logging.info("Available columns: %s", roadways_gdf.columns.tolist())
            new_col = input(
                f"Please enter the correct column name for '{col}' (or leave blank to skip): "
            ).strip()
            while new_col and new_col not in roadways_gdf.columns:
                logging.warning(
                    "'%s' is not among the available columns: %s",
                    new_col,
                    roadways_gdf.columns.tolist(),
                )
                new_col = input(
                    f"Please enter the correct column name for '{col}' (or leave blank to skip): "
                ).strip()
            if new_col:
                column_mapping[col] = new_col
                logging.info("Mapped '%s' to '%s'", col, new_col)
            else:
                logging.info("Skipped mapping for '%s'", col)
    return {k: v for k, v in column_mapping.items() if v is not None}


def apply_roadway_column_mapping(
    roadways_gdf: gpd.GeoDataFrame, column_mapping: Dict[str, str]
) -> gpd.GeoDataFrame:
    """Expose each mapped column under its expected name.

    Args:
        roadways_gdf (gpd.GeoDataFrame): The roadway data.
        column_mapping (dict): Expected name -> actual name, as returned by
            :func:`map_roadway_columns`.

    Returns:
        gpd.GeoDataFrame: A copy in which every expected name is a column.
        Columns are copied rather than renamed, so one source column may
        serve several expected names and existing columns are not clobbered.
    """
    roadways_gdf = roadways_gdf.copy()
    for expected, actual in column_mapping.items():
        if expected != actual:
            roadways_gdf[expected] = roadways_gdf[actual]
    return roadways_gdf


def extract_modifiers(
    roadways_gdf: gpd.GeoDataFrame, column_mapping_roadway: Dict[str, str]
) -> Set[str]:
    """Extract unique modifier values (e.g., street types) from the roadway GeoDataFrame.

    Args:
        roadways_gdf (gpd.GeoDataFrame): The GeoDataFrame containing roadway data.
        column_mapping_roadway (dict): A dictionary mapping required column names to
            their actual names.

    Returns:
        set: A set of unique, normalized modifier strings.
    """
    modifiers_fields = ["RW_TYPE_US"]
    modifiers = set()
    for field in modifiers_fields:
        mapped_field = column_mapping_roadway.get(field)
        if mapped_field and mapped_field in roadways_gdf.columns:
            unique_vals = roadways_gdf[mapped_field].dropna().unique()
            modifiers.update(unique_vals)
    modifiers = set(
        str(mod).lower().strip() for mod in modifiers if pd.notna(mod) and str(mod).strip()
    )
    return modifiers


def normalize_street_name(name: str, modifiers_set: Set[str]) -> str:
    """Normalize a street name by removing known modifiers, punctuation, and extra spaces.

    Only one modifier is removed: the last one that is not the first word. The
    street type follows the name ("Johns Rd", "Park St SE"), so "St Johns Rd"
    becomes "st johns" rather than "johns", which would equal "Johns Rd".
    Empty modifiers are ignored: one in the pattern matches at every word
    boundary, so no street type would ever be removed.

    Apostrophes and periods are dropped, so "Buckley's" equals "Buckleys" and
    "U.S.G.S" equals "USGS"; other punctuation becomes a space, so
    "Franconia-Springfield" equals "Franconia Springfield".

    Args:
        name (str): The street name to normalize.
        modifiers_set (set): A set of known modifiers to remove from the name.

    Returns:
        str: The normalized street name.
    """
    if pd.isna(name) or not isinstance(name, str):
        return ""
    modifiers_set = {m for m in modifiers_set if m}
    if modifiers_set:
        pattern = r"\b(" + "|".join(re.escape(m) for m in modifiers_set) + r")\b"
        matches = [
            m
            for m in re.finditer(pattern, name, flags=re.IGNORECASE)
            if re.search(r"\w", name[: m.start()])
        ]
        if matches:
            name = name[: matches[-1].start()] + " " + name[matches[-1].end() :]
    name = re.sub(r"['’.]", "", name)
    name = re.sub(r"[^\w\s]", " ", name)
    return re.sub(r"\s+", " ", name).strip().lower()


def create_buffered_stops(stops_gdf: gpd.GeoDataFrame, buffer_distance: float) -> gpd.GeoDataFrame:
    """Create a buffered geometry for each stop.

    Args:
        stops_gdf (gpd.GeoDataFrame): The GeoDataFrame of stops.
        buffer_distance (float): The distance to buffer the stops by.

    Returns:
        gpd.GeoDataFrame: The GeoDataFrame with a new 'buffered_geometry' column.
    """
    stops_gdf["buffered_geometry"] = stops_gdf.geometry.buffer(buffer_distance)
    return stops_gdf.set_geometry("buffered_geometry")  # type: ignore[no-any-return]


def spatial_join_stops_roadways(
    stops_buffered_gdf: gpd.GeoDataFrame, roadways_gdf: gpd.GeoDataFrame
) -> gpd.GeoDataFrame:
    """Spatially join the buffered stops with the roadways.

    Args:
        stops_buffered_gdf (gpd.GeoDataFrame): The GeoDataFrame of buffered stops.
        roadways_gdf (gpd.GeoDataFrame): The GeoDataFrame of roadways.

    Returns:
        gpd.GeoDataFrame: A GeoDataFrame resulting from the spatial join.
    """
    return gpd.sjoin(
        stops_buffered_gdf[["stop_id", "stop_name", "buffered_geometry"]],
        roadways_gdf[["FULLNAME", "FULLNAME_clean", "geometry"]],
        how="left",
        predicate="intersects",
    )


def extract_street_names(stop_name: str, modifiers: Set[str]) -> List[str]:
    """Extract potential street names from a stop name using common separators.

    Splits on '@', '&', '/', '+', 'and', 'at', and 'intersection of'.

    Args:
        stop_name (str): The name of the stop.
        modifiers (set): A set of known modifiers to assist in normalization.

    Returns:
        list: A list of normalized street names extracted from the stop name.
    """
    if pd.isna(stop_name) or not isinstance(stop_name, str):
        return []
    # Symbol separators split with or without surrounding spaces ("A&B", "A @ B");
    # word separators ("and", "at") need them. "Intersection of" also splits at
    # the start of the name, so it is not left attached to the first street.
    pattern = r"\s*[@&/+]\s*| and | at |(?:^|\s)intersection of "
    streets = re.split(pattern, stop_name, flags=re.IGNORECASE)
    return [normalize_street_name(street, modifiers) for street in streets if street]


def build_street_type_lookup(local_aliases: Mapping[str, str]) -> Dict[str, str]:
    """Map each recognized street-type spelling to its USPS standard abbreviation.

    Combines :data:`USPS_STREET_SUFFIXES` with *local_aliases*. Each standard
    abbreviation maps to itself ahead of any other listing: Publication 28
    lists MDW, the standard for MEADOW, as a common spelling of MEADOWS.
    Local aliases take precedence over both; one mapped to ``""`` stops that
    spelling from being recognized.

    Args:
        local_aliases: Lower-case spelling -> standard abbreviation, such as
            STREET_TYPE_ALIASES.

    Returns:
        Lower-case spelling -> upper-case standard abbreviation.
    """
    lookup: Dict[str, str] = {}
    for standard, spellings in USPS_STREET_SUFFIXES.items():
        for spelling in spellings:
            lookup.setdefault(spelling.lower(), standard)
    lookup.update({standard.lower(): standard for standard in USPS_STREET_SUFFIXES})
    lookup.update({k.strip().lower(): v.strip().upper() for k, v in local_aliases.items()})
    return lookup


def parse_street_type(
    name: str, street_types: Optional[Mapping[str, str]] = None
) -> tuple[str, str]:
    """Return a normalized base (including direction) and canonical street type.

    Recognize a type only at the end, optionally before a trailing direction.
    This preserves 'St Johns' and 'Old Court Rd'. A one-word name such as
    'Broadway' or 'Court' has no inferred type. Unknown types remain in the
    base and return an empty type; extend STREET_TYPE_ALIASES to recognize them.

    Args:
        name: A road name or one street from a stop name.
        street_types: Output of :func:`build_street_type_lookup`. Defaults to
            the USPS list plus STREET_TYPE_ALIASES; pass a prebuilt lookup
            when parsing many names.

    Returns:
        ``(base, street type)``; the type is ``""`` when none is recognized.
    """
    if street_types is None:
        street_types = build_street_type_lookup(STREET_TYPE_ALIASES)
    words = normalize_street_name(name, set()).split()
    if not words:
        return "", ""
    directions = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "nb", "sb", "eb", "wb"}
    directions.update(
        {
            "north",
            "south",
            "east",
            "west",
            "northeast",
            "northwest",
            "southeast",
            "southwest",
            "northbound",
            "southbound",
            "eastbound",
            "westbound",
        }
    )
    position = len(words) - 1
    if words[position] in directions:
        position -= 1
    if position < 1:
        return " ".join(words), ""
    street_type = street_types.get(words[position], "")
    if street_type:
        del words[position]
    return " ".join(words), street_type


def process_street_type_mismatches(
    stops_gdf: gpd.GeoDataFrame,
    roadways_gdf: gpd.GeoDataFrame,
    candidate_distance: float,
    ambiguity_distance: float,
) -> pd.DataFrame:
    """Flag unique nearby type conflicts using two inclusive distance limits.

    Distances use the layers' common projected CRS units. Both layers must
    have their original point/line geometry active. A candidate must lie
    within candidate_distance. All same-base road features within the larger
    ambiguity_distance must have one recognized type, different from the
    stop's type. A missing type on a same-base road also suppresses a finding.

    Names come from FULLNAME. Base matching is exact after punctuation/case
    normalization, with directional words preserved. Multiple segments or
    equivalent type spellings count as one variant. Unknown types and missing
    stop types are skipped. This check is independent of fuzzy similarity.
    """
    columns = [
        "stop_id",
        "stop_name",
        "street_in_stop_name",
        "issue_type",
        "street_base",
        "stop_street_type",
        "road_street_type",
        "candidate_road_name",
        "candidate_distance",
        "distance_unit",
        "candidate_radius",
        "ambiguity_radius",
    ]
    if (
        not math.isfinite(candidate_distance)
        or not math.isfinite(ambiguity_distance)
        or candidate_distance <= 0
        or ambiguity_distance < candidate_distance
    ):
        raise ValueError("Require finite radii with 0 < candidate_distance <= ambiguity_distance.")
    if (
        stops_gdf.crs is None
        or roadways_gdf.crs is None
        or stops_gdf.crs != roadways_gdf.crs
        or not stops_gdf.crs.is_projected
    ):
        raise ValueError("Street-type checks require matching projected CRSs.")
    if not stops_gdf.geometry.geom_type.eq("Point").all():
        raise ValueError("Street-type checks require original stop point geometries.")

    street_types = build_street_type_lookup(STREET_TYPE_ALIASES)
    parsed_roads = [parse_street_type(name, street_types) for name in roadways_gdf["FULLNAME"]]
    road_index = roadways_gdf.sindex
    unit = stops_gdf.crs.axis_info[0].unit_name
    findings = []
    for _, stop in stops_gdf.iterrows():
        point = stop.geometry
        if point is None or point.is_empty:
            continue
        radius = ambiguity_distance
        positions = list(
            road_index.intersection(
                (point.x - radius, point.y - radius, point.x + radius, point.y + radius)
            )
        )
        nearby = []
        for position in positions:
            road = roadways_gdf.iloc[position]
            distance = point.distance(road.geometry)
            if distance <= ambiguity_distance:
                base, street_type = parsed_roads[position]
                nearby.append((base, street_type, str(road["FULLNAME"]), distance))

        # An empty modifier set preserves types while reusing the existing
        # intersection-name splitting rules. Compare each named street alone.
        for street in extract_street_names(stop["stop_name"], set()):
            base, stop_type = parse_street_type(street, street_types)
            if not base or not stop_type:
                continue
            same_base = [road for road in nearby if road[0] == base]
            types = {road[1] for road in same_base}
            if len(types) != 1 or "" in types or stop_type in types:
                continue
            candidates = [road for road in same_base if road[3] <= candidate_distance]
            if not candidates:
                continue
            # One finding per named street; report the closest supporting
            # segment, with a deterministic name tie-breaker.
            candidate = min(candidates, key=lambda road: (road[3], road[2]))
            findings.append(
                {
                    "stop_id": stop["stop_id"],
                    "stop_name": stop["stop_name"],
                    "street_in_stop_name": street,
                    "issue_type": "street_type_mismatch",
                    "street_base": base,
                    "stop_street_type": stop_type,
                    "road_street_type": candidate[1],
                    "candidate_road_name": candidate[2],
                    "candidate_distance": candidate[3],
                    "distance_unit": unit,
                    "candidate_radius": candidate_distance,
                    "ambiguity_radius": ambiguity_distance,
                }
            )
    return (
        pd.DataFrame(findings, columns=pd.Index(columns)).drop_duplicates().reset_index(drop=True)
    )


def compare_stop_to_roads(
    stop_id: str,
    stop_name: str,
    stop_streets: List[str],
    road_names: Mapping[str, Set[str]],
    threshold: int,
) -> List[Dict[str, Any]]:
    """Compare each portion of the stop name to known road names via fuzzy matching.

    A street that exactly equals a nearby normalized road name is not
    reported. Any other street scoring at or above ``threshold`` is reported,
    including a score of 100: ``token_set_ratio`` scores subsets (e.g.
    "mill" vs. "old mill"), reordered words, and duplicated words as 100,
    and those unequal names are discrepancies worth flagging.

    Args:
        stop_id (str): The ID of the stop.
        stop_name (str): The original name of the stop.
        stop_streets (list): A list of potential street names extracted from the stop
            name.
        road_names (Mapping[str, set]): Normalized name of each road inside the
            stop's buffer -> the original names of those same road features.
        threshold (int): The similarity score threshold (0-100) for considering a
            match.

    Returns:
        list[dict]: A list of dictionaries, each representing a potential typo.
    """
    potential_typos_list = []
    candidates = list(road_names)
    for street in stop_streets:
        if not street or street in road_names:
            continue
        match_tuples = process.extract(street, candidates, scorer=fuzz.token_set_ratio, limit=3)
        for match_clean, score, _ in match_tuples:
            if score >= threshold:
                for original_match in sorted(road_names[match_clean]):
                    potential_typos_list.append(
                        {
                            "stop_id": stop_id,
                            "stop_name": stop_name,
                            "street_in_stop_name": street,
                            "similar_road_name_clean": match_clean,
                            "similar_road_name_original": original_match,
                            "similarity_score": score,
                        }
                    )
    return potential_typos_list


def process_typos(
    stops_gdf: gpd.GeoDataFrame,
    modifiers: Set[str],
    join_gdf: gpd.GeoDataFrame,
    threshold: int,
) -> pd.DataFrame:
    """Process each stop and perform fuzzy matching to identify potential typos.

    Fuzzy comparison is restricted to the roads that intersect each stop's
    buffer (the per-stop local set), as determined by ``join_gdf``. A stop is
    therefore never compared against a similarly-named road elsewhere in the
    region, and reported original road names come only from the road
    features that actually intersect the buffer. Stops with no named road in
    their buffer are skipped, and their number is logged.

    Args:
        stops_gdf (gpd.GeoDataFrame): The GeoDataFrame of stops.
        modifiers (set): A set of known street name modifiers.
        join_gdf (gpd.GeoDataFrame): Output of
            :func:`spatial_join_stops_roadways`. Each stop is compared only
            against roads inside its own buffer.
        threshold (int): The similarity score threshold for fuzzy matching.

    Returns:
        pd.DataFrame: A deduplicated DataFrame of potential typos, sorted by
        similarity score. Empty DataFrame if no candidates are found.
    """
    # Build per-stop {normalized name -> original names} from the spatial join,
    # so both the comparison set and the reported names are buffer-local.
    # A blank cleaned name can never match a street, so it does not make a
    # stop assessable.
    local = join_gdf.dropna(subset=["FULLNAME_clean", "FULLNAME"])
    local = local.loc[local["FULLNAME_clean"] != ""]
    nearby_by_stop: Dict[str, Dict[str, Set[str]]] = {}
    for s_id, clean, original in zip(local["stop_id"], local["FULLNAME_clean"], local["FULLNAME"]):
        nearby_by_stop.setdefault(s_id, {}).setdefault(clean, set()).add(original)

    potential_typos: List[Dict[str, Any]] = []
    unassessed = 0
    for _, stop in stops_gdf.iterrows():
        s_id = stop["stop_id"]
        s_name = stop["stop_name"]
        s_streets = extract_street_names(s_name, modifiers)

        local_road_names = nearby_by_stop.get(s_id, {})
        if not local_road_names:
            # No roads within this stop's buffer -- nothing to compare against.
            unassessed += 1
            continue

        typos = compare_stop_to_roads(s_id, s_name, s_streets, local_road_names, threshold)
        potential_typos.extend(typos)

    if unassessed:
        logging.info(
            "%d of %d stop(s) had no named road within the buffer and were not assessed.",
            unassessed,
            len(stops_gdf),
        )

    logging.info("Total potential typos found before deduplication: %d", len(potential_typos))
    if not potential_typos:
        return pd.DataFrame(
            columns=[
                "stop_id",
                "stop_name",
                "street_in_stop_name",
                "similar_road_name_clean",
                "similar_road_name_original",
                "similarity_score",
            ]
        )
    typos_df = pd.DataFrame(potential_typos)
    typos_df_sorted = typos_df.sort_values(by="similarity_score", ascending=False).drop_duplicates()
    return typos_df_sorted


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
            Pandas' default NA parsing is disabled (``keep_default_na=False``),
            so values such as ``"NA"`` stay literal strings and empty fields
            load as ``""``.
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
                        os.path.join(gtfs_path, file_name),
                        dtype=dtype,
                        keep_default_na=False,
                        low_memory=False,
                    )
                else:
                    with archive.open(resolved[file_name]) as handle:
                        df = pd.read_csv(
                            handle, dtype=dtype, keep_default_na=False, low_memory=False
                        )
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
# RUN LOG
# -----------------------------------------------------------------------------


def resolve_source_file() -> Path | None:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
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


def run_log_path(output_file: Path) -> Path:
    """Return the run-log sidecar path for *output_file* (same folder and stem)."""
    return output_file.with_name(f"{output_file.stem}_runlog.txt")


def write_run_log(output_file: Path, summary_lines: list[str]) -> bool:
    """Write the run-log sidecar for *output_file*.

    The log records the run timestamp, the source script, *summary_lines*, and
    the CONFIGURATION block verbatim, so it cannot drift from the settings that
    produced the output.

    Args:
        output_file: A CSV this run wrote.
        summary_lines: What the run read and wrote. Includes the roadway
            column mapping, which can come from prompts rather than the
            CONFIGURATION block.

    Returns:
        ``True`` if the log was written, ``False`` otherwise.
    """
    log_path = run_log_path(output_file)

    source_file = resolve_source_file()
    if source_file is None:
        config_text = "(config block unavailable: interactive session, no __file__ on disk)"
        source_display = "<interactive>"
    else:
        try:
            config_text = extract_config_block(source_file)
        except (OSError, ValueError) as exc:
            logging.error("Could not extract config block for run log: %s", exc)
            return False
        source_display = str(source_file)

    lines: list[str] = [
        "=" * 72,
        "STOP VS ROADNAME CHECKER RUN LOG",
        "=" * 72,
        f"Run timestamp: {_dt.datetime.now().isoformat(timespec='seconds')}",
        f"Output file:   {output_file}",
        f"Source script: {source_display}",
        "",
        "-" * 72,
        "RUN SUMMARY",
        "-" * 72,
        *summary_lines,
        "",
        "-" * 72,
        "CONFIGURATION (verbatim from source)",
        "-" * 72,
        config_text,
        "=" * 72,
    ]
    try:
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False
    logging.info("Run log saved to '%s'.", log_path)
    return True


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Entry point for the GTFS stop-vs-road typo-checker script.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    # ------------------------------------------------------------------
    # 1. Configure logging *inside* main so importing this module is silent
    # ------------------------------------------------------------------
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if GTFS_FOLDER == r"path\to\your\GTFS\folder" or OUTPUT_DIR == r"path\to\output\directory":
        logging.warning(
            "GTFS_FOLDER and/or OUTPUT_DIR are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2
    logging.info("Starting processing …")

    # ------------------------------------------------------------------
    # 2. Ensure the output directory exists
    # ------------------------------------------------------------------
    if not os.path.exists(OUTPUT_DIR):
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        logging.info("Created output directory %s", OUTPUT_DIR)

    # ------------------------------------------------------------------
    # 3. Load GTFS data (only stops.txt is required for this task)
    # ------------------------------------------------------------------
    gtfs_data = load_gtfs_data(GTFS_FOLDER, files=["stops.txt"])
    stops_df = gtfs_data["stops"]  # key name = file name w/o ".txt"
    stops_gdf = load_stops(stops_df)  # validate and convert to GDF

    # 4. Load roadway shapefile
    roadways_gdf = load_roadways(ROADWAYS_PATH)

    # 5. Re-project both layers to TARGET_CRS
    stops_gdf = stops_gdf.to_crs(TARGET_CRS)
    roadways_gdf = roadways_gdf.to_crs(TARGET_CRS)

    # ------------------------------------------------------------------
    # 6. Map roadway columns (prompting user if needed)
    # ------------------------------------------------------------------
    column_mapping = map_roadway_columns(roadways_gdf)
    if not column_mapping.get("FULLNAME"):
        raise ValueError("The 'FULLNAME' column is required in the roadway data.")
    roadways_gdf = apply_roadway_column_mapping(roadways_gdf, column_mapping)

    # 7. Extract modifiers and normalise roadway names. Mapped columns now
    #    carry their expected names, so look them up by those names.
    modifiers = extract_modifiers(roadways_gdf, {col: col for col in column_mapping})
    logging.info("Extracted modifiers (%d): %s", len(modifiers), modifiers)
    roadways_gdf["FULLNAME_clean"] = roadways_gdf["FULLNAME"].apply(
        lambda x: normalize_street_name(x, modifiers)
    )

    # ------------------------------------------------------------------
    # 8. Compute buffer distance in target CRS units
    # ------------------------------------------------------------------
    buffer_distance = convert_buffer_distance(
        BUFFER_DISTANCE_VALUE, BUFFER_DISTANCE_UNIT, TARGET_CRS
    )
    logging.info(
        "Buffer distance: %s %s = %.4f %s",
        BUFFER_DISTANCE_VALUE,
        BUFFER_DISTANCE_UNIT,
        buffer_distance,
        get_crs_unit(TARGET_CRS),
    )

    # For the run logs: the column mapping can come from prompts, which the
    # CONFIGURATION block does not record.
    outputs: List[str] = []
    summary = [
        f"Stops loaded: {len(stops_gdf)}",
        "Roadway column mapping: "
        + ", ".join(f"{expected} -> {actual}" for expected, actual in column_mapping.items()),
    ]

    # Run on original points before creating buffers for the fuzzy check.
    # A disabled check leaves any earlier suffix report untouched.
    if not CHECK_STREET_TYPES:
        summary.append("Street-type check: disabled")
    else:
        candidate_distance = convert_buffer_distance(
            STREET_TYPE_CANDIDATE_DISTANCE_VALUE, BUFFER_DISTANCE_UNIT, TARGET_CRS
        )
        ambiguity_distance = convert_buffer_distance(
            STREET_TYPE_AMBIGUITY_DISTANCE_VALUE, BUFFER_DISTANCE_UNIT, TARGET_CRS
        )
        suffix_df = process_street_type_mismatches(
            stops_gdf, roadways_gdf, candidate_distance, ambiguity_distance
        )
        suffix_path = os.path.join(OUTPUT_DIR, STREET_TYPE_OUTPUT_CSV_NAME)
        suffix_df.to_csv(suffix_path, index=False)
        logging.info("%d street-type mismatches saved to %s", len(suffix_df), suffix_path)
        outputs.append(suffix_path)
        summary.append(f"Street-type mismatches: {len(suffix_df)}")

    # 9. Buffer stops, spatial-join with roadways
    stops_buffered = create_buffered_stops(stops_gdf, buffer_distance)
    join_gdf = spatial_join_stops_roadways(stops_buffered, roadways_gdf)
    # The left join keeps one row, with no road, for each stop that matched
    # nothing, so count only rows that carry a road.
    matched = join_gdf["index_right"].notna()
    logging.info(
        "Spatial join found %d stop-road intersection(s) across %d of %d stop(s).",
        int(matched.sum()),
        join_gdf.index[matched].nunique(),
        len(stops_buffered),
    )

    # ------------------------------------------------------------------
    # 10. Fuzzy-match street names to find potential typos
    # ------------------------------------------------------------------
    typos_df = process_typos(
        stops_gdf,
        modifiers,
        join_gdf,
        SIMILARITY_THRESHOLD,
    )

    # 11. Save results. Always write, so a clean run replaces stale findings
    #     from an earlier run with a header-only CSV.
    out_path = os.path.join(OUTPUT_DIR, OUTPUT_CSV_NAME)
    typos_df.to_csv(out_path, index=False)
    if typos_df.empty:
        logging.info("No potential typos found; wrote header-only CSV to %s", out_path)
    else:
        logging.info("%d potential typos saved to %s", len(typos_df), out_path)
    outputs.append(out_path)
    summary.append(f"Potential typos: {len(typos_df)}")

    # 12. Sidecar run log next to each CSV written — required by default so
    #     outputs are always traceable.
    summary += ["Outputs written:", *(f"  {path}" for path in outputs)]
    for path in outputs:
        if not write_run_log(Path(path), summary) and REQUIRE_RUN_LOG:
            logging.error(
                "Run log could not be written. Set REQUIRE_RUN_LOG = False to "
                "suppress this error when a sidecar file is genuinely impossible."
            )
            return 1

    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
