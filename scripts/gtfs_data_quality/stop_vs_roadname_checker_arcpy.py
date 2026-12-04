"""Identify potential typos in GTFS stop names by comparing them to nearby roadway names.

Creates a spatial buffer around each GTFS stop, joins to intersecting roadway segments,
and uses fuzzy string matching to flag stop names that are similar—but not identical—
to adjacent street names. Intended for QA of stop name consistency in GIS-based transit data.

Outputs:
    - CSV of potential stop name typos and similarity scores. The CSV is
      rewritten on every run; a run with no findings writes a header-only CSV.
    - Separate street_type_mismatches.csv when CHECK_STREET_TYPES is enabled.
      A correction needs a same-base road within the candidate radius and
      exactly one recognized type within the larger ambiguity radius. These
      are review suggestions, not proof that the stop name is wrong.
      Street types are those in USPS Publication 28, Appendix C1
      (https://pe.usps.com/text/pub28/28apc_002.htm),
      plus STREET_TYPE_ALIASES.
    - A <output stem>_runlog.txt sidecar next to each CSV written, with the
      run timestamp, a run summary (including the roadway field mapping
      chosen at the prompts), and the CONFIGURATION block verbatim.
    - File geodatabase with intermediate feature classes for inspection.

Typical usage:
    Run in ArcGIS Pro's Python environment or any ArcPy-enabled session
    after configuring input paths and parameters at the top of the script.
"""

from __future__ import annotations

import datetime as _dt  # aliased: notebooks often rebind 'datetime' to the module
import difflib
import logging
import math
import os
import re
import sys
import zipfile
from collections import defaultdict
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import IO

import arcpy  # type: ignore
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

GTFS_FOLDER = r"path\to\your\GTFS"  # GTFS feed folder or .zip
ROADWAYS_PATH = r"path\to\your\roadways.shp"
OUTPUT_DIR = r"path\to\output"  # any writable folder
OUTPUT_CSV = "potential_typos.csv"

# Spatial references
STOPS_CRS = 4326  # GTFS lat/lon – WGS-84
TARGET_CRS = 2248  # example: NAD83 / Maryland (US ft). change if needed

# Processing parameters
BUFFER_DISTANCE = 50
BUFFER_DISTANCE_UNIT = "feet"  # 'feet' or 'meters'
SIMILARITY_THRESHOLD = 80  # 0-100

# Suffix candidates must be within the candidate radius. Competing variants
# are checked within the larger ambiguity radius. Both use BUFFER_DISTANCE_UNIT
# and are independent of the fuzzy check's BUFFER_DISTANCE. Suitable values
# depend on the local road layout.
CHECK_STREET_TYPES = True
STREET_TYPE_CANDIDATE_DISTANCE = 100
STREET_TYPE_AMBIGUITY_DISTANCE = 200
STREET_TYPE_OUTPUT_CSV = "street_type_mismatches.csv"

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

# Roadway field requirements
REQUIRED_COLUMNS_ROADWAY = [
    "RW_PREFIX",
    "RW_TYPE_US",
    "RW_SUFFIX",
    "RW_SUFFIX_",
    "FULLNAME",
]

DESCRIPTIONS_ROADWAY = {
    "RW_PREFIX": "Directional prefix (e.g. 'N' in 'N Washington St')",
    "RW_TYPE_US": "Street type (e.g. 'St' in 'N Washington St')",
    "RW_SUFFIX": "Directional suffix (e.g. 'SE' in 'Park St SE')",
    "RW_SUFFIX_": "Additional suffix (e.g. 'EB' in 'I-66 EB')",
    "FULLNAME": "Full street name",
}

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write makes the script exit with code 1 so the
# analyst is never left with an output that lacks a matching configuration
# record. Set to False only when writing to a location where a sidecar file
# cannot be created (e.g. a read-only share).
REQUIRE_RUN_LOG: bool = True

arcpy.env.overwriteOutput = True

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


def create_work_gdb(base_dir: str) -> str:
    """Create <base_dir>/typo_work_<timestamp>.gdb and return its path.

    Re-use if it already exists in this session.
    """
    Path(base_dir).mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"typo_work_{ts}.gdb"
    gdb = os.path.join(base_dir, name)
    if not arcpy.Exists(gdb):
        arcpy.management.CreateFileGDB(base_dir, name)
        logging.info("Created workspace %s", gdb)
    else:
        logging.info("Using existing workspace %s", gdb)
    return gdb


def fgdb_path(gdb: str, fc_name: str) -> str:
    """Return full path inside the work GDB."""
    return os.path.join(gdb, fc_name)


# -----------------------------------------------------------------------------
# OTHER FUNCTIONS
# -----------------------------------------------------------------------------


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


def load_gtfs_stops(folder: str) -> pd.DataFrame:
    """Loads GTFS stops from stops.txt into a pandas DataFrame.

    Args:
        folder: The GTFS feed folder containing `stops.txt`, or a ``.zip`` of
            the feed.

    Returns:
        A pandas DataFrame with stop data. Pandas' default NA parsing is
        disabled, so literal values such as ``"NA"`` stay strings. Rows with
        blank coordinates (allowed by GTFS for some location types) are
        dropped with a warning.

    Raises:
        FileNotFoundError: If `stops.txt` is not found in the feed.
        ValueError: If the `stops.txt` file is missing required columns, a
            non-blank lat/lon cannot be cast to float, or *folder* is neither
            a folder nor a valid ``.zip``.
    """
    with open_gtfs_file(folder, "stops.txt") as handle:
        df = pd.read_csv(handle, dtype=str, keep_default_na=False, low_memory=False)
    need = {"stop_id", "stop_name", "stop_lat", "stop_lon"}
    if not need.issubset(df.columns):
        raise ValueError(f"stops.txt missing columns: {', '.join(need - set(df.columns))}")
    blank = pd.Series(False, index=df.index)
    for col in ("stop_lat", "stop_lon"):
        text = df[col].astype("string").str.strip()
        blank |= text.isna() | (text == "")
    if blank.any():
        logging.warning("Dropping %d stop(s) with blank coordinates.", int(blank.sum()))
        df = df.loc[~blank].copy()
    df["stop_lat"] = df["stop_lat"].astype(float)
    df["stop_lon"] = df["stop_lon"].astype(float)
    return df


def normalize_street(name: str, mods: set[str]) -> str:
    """Cleans and standardizes a street name string.

    Removes one modifier (e.g., 'St', 'Ave'), punctuation, and extra whitespace,
    and converts the string to lowercase. The modifier removed is the last one
    that is not the first word: the street type follows the name ("Johns Rd",
    "Park St SE"), so "St Johns Rd" becomes "st johns" rather than "johns",
    which would equal "Johns Rd".

    Empty modifiers are ignored: one in the pattern matches at every word
    boundary, so no street type would ever be removed.

    Apostrophes and periods are dropped, so "Buckley's" equals "Buckleys" and
    "U.S.G.S" equals "USGS"; other punctuation becomes a space, so
    "Franconia-Springfield" equals "Franconia Springfield".

    Args:
        name: The street name to normalize.
        mods: A set of modifier words (like 'rd', 'st', 'blvd') to remove.

    Returns:
        The normalized street name string.
    """
    if not isinstance(name, str):
        return ""
    mods = {m for m in mods if m}
    if mods:
        pattern = r"\b(" + "|".join(map(re.escape, mods)) + r")\b"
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


def split_stop_name(stop_name: str, mods: set[str]) -> list[str]:
    """Splits a GTFS stop name into normalized street name components.

    Uses common intersection separators (e.g., '@', '&', '/', '+', 'and', 'at',
    'intersection of') to divide the stop name and then normalizes each
    resulting part.

    Args:
        stop_name: The full stop name string.
        mods: A set of modifier words to be removed during normalization.

    Returns:
        A list of normalized street name fragments from the stop name.
    """
    if not isinstance(stop_name, str):
        return []
    # Symbol separators split with or without surrounding spaces ("A&B", "A @ B");
    # word separators ("and", "at") need them. "Intersection of" also splits at
    # the start of the name, so it is not left attached to the first street.
    pattern = r"\s*[@&/+]\s*| and | at |(?:^|\s)intersection of "
    parts = re.split(pattern, stop_name, flags=re.IGNORECASE)
    return [normalize_street(p, mods) for p in parts if p.strip()]


def dl_score(a: str, b: str) -> float:
    """Calculates difflib's SequenceMatcher similarity ratio between two strings.

    The ratio is 2*M/T, where M is the number of characters in the matching
    blocks SequenceMatcher finds and T is the combined length of both strings.
    It is not an edit distance (Damerau-Levenshtein or otherwise), and swapping
    the arguments can change the result, so score and filter in the same order.

    Args:
        a: The first string.
        b: The second string.

    Returns:
        A similarity score between 0.0 and 100.0.
    """
    return difflib.SequenceMatcher(None, a, b).ratio() * 100


def make_stops_fc(df: pd.DataFrame, out_fc: str, sr: int) -> None:
    """Creates a point feature class from a DataFrame of GTFS stops.

    Args:
        df: DataFrame containing stop_id, stop_name, stop_lon, stop_lat.
        out_fc: The full path for the output feature class.
        sr: The spatial reference ID (WKID) for the output feature class.
    """
    if arcpy.Exists(out_fc):
        arcpy.management.Delete(out_fc)
    arcpy.management.CreateFeatureclass(
        os.path.dirname(out_fc),
        os.path.basename(out_fc),
        "POINT",
        spatial_reference=arcpy.SpatialReference(sr),
    )
    # Widen past the defaults if needed: an over-long value fails on insert.
    id_len = int(max([50, *df["stop_id"].str.len()]))
    name_len = int(max([255, *df["stop_name"].str.len()]))
    arcpy.management.AddField(out_fc, "stop_id", "TEXT", field_length=id_len)
    arcpy.management.AddField(out_fc, "stop_name", "TEXT", field_length=name_len)
    with arcpy.da.InsertCursor(out_fc, ["SHAPE@XY", "stop_id", "stop_name"]) as cur:
        for r in df.itertuples(index=False):
            cur.insertRow([(r.stop_lon, r.stop_lat), r.stop_id, r.stop_name])


def safe_project_or_copy(in_fc: str, out_fc: str, out_sr: int) -> None:
    """Project `in_fc` to `out_fc`, or copy it if it already uses `out_sr`.

    Ensures `out_fc` exists, in `out_sr`, on return. A failed projection stops
    the run: copying the input unprojected would let the buffer and spatial
    join run with layers in different coordinate systems.

    Raises:
        RuntimeError: If `in_fc` has no defined coordinate system, Project
            fails, or `out_fc` is not created.
    """
    if arcpy.Exists(out_fc):
        arcpy.management.Delete(out_fc)

    desc = arcpy.Describe(in_fc)
    src_sr = desc.spatialReference
    tgt_sr = arcpy.SpatialReference(out_sr)

    if not src_sr.name or src_sr.name == "Unknown":
        raise RuntimeError(
            f"{in_fc} has no defined coordinate system (a shapefile may be missing "
            "its .prj file). Set it with ArcGIS Pro's Define Projection tool, then rerun."
        )

    try:
        if src_sr.name and src_sr.factoryCode == tgt_sr.factoryCode:
            # Already in target SR
            arcpy.management.CopyFeatures(in_fc, out_fc)
        else:
            arcpy.management.Project(in_fc, out_fc, tgt_sr)
    except arcpy.ExecuteError as exc:
        raise RuntimeError(f"Could not project {in_fc} to WKID {out_sr}: {exc}") from exc

    if not arcpy.Exists(out_fc):
        raise RuntimeError(f"Failed to create {out_fc}")


def buffer_fc(in_fc: str, out_fc: str, dist: float, unit: str) -> None:
    """Creates a buffer around features in a feature class.

    Args:
        in_fc: The input feature class.
        out_fc: The path for the output buffer feature class.
        dist: The buffer distance.
        unit: The units for the buffer distance (e.g., 'feet', 'meters').
    """
    if arcpy.Exists(out_fc):
        arcpy.management.Delete(out_fc)
    arcpy.analysis.Buffer(in_fc, out_fc, f"{dist} {unit}", dissolve_option="NONE")


def spatial_join_fc(target: str, join: str, out_fc: str) -> None:
    """Performs a one-to-many spatial join.

    Finds all join features that intersect with each target feature.

    Args:
        target: The target feature class.
        join: The feature class to join to the target.
        out_fc: The path for the output joined feature class.
    """
    if arcpy.Exists(out_fc):
        arcpy.management.Delete(out_fc)
    arcpy.analysis.SpatialJoin(
        target,
        join,
        out_fc,
        join_operation="JOIN_ONE_TO_MANY",
        match_option="INTERSECT",
    )


def field_set(fc: str) -> set[str]:
    """Gets a set of field names from a feature class or table."""
    return {f.name for f in arcpy.ListFields(fc)}


def map_road_fields(fc: str) -> dict[str, str]:
    """Prompts user to map required roadway fields if they are not found.

    Args:
        fc: The roadway feature class to check.

    Returns:
        A dictionary mapping required field names to the actual field names
        found in the feature class.

    Raises:
        ValueError: If a user-provided alternative field does not exist, or
            if a mapping for the 'FULLNAME' field is not provided.
    """
    exists = field_set(fc)
    mapping: dict[str, str] = {}
    for col in REQUIRED_COLUMNS_ROADWAY:
        if col in exists:
            mapping[col] = col
        else:
            logging.warning("Field '%s' missing.", col)
            logging.info("Description: %s", DESCRIPTIONS_ROADWAY[col])
            logging.info("Available: %s", ", ".join(sorted(exists)))
            alt = input(f"Enter field name for '{col}' or blank to skip: ").strip()
            if alt:
                if alt in exists:
                    mapping[col] = alt
                else:
                    raise ValueError(f"Field '{alt}' not present.")
    if "FULLNAME" not in mapping:
        raise ValueError("You must supply a field for FULLNAME.")
    return mapping


def modifiers_from_roads(fc: str, fld: str) -> set[str]:
    """Extracts a set of unique string values from a feature class field.

    Used to build a set of street modifiers (e.g., 'St', 'Rd', 'N') for
    normalization.

    Args:
        fc: The feature class to query.
        fld: The field from which to extract values.

    Returns:
        A set of unique, lowercase string values from the specified field.
        Blank values are skipped, including whitespace-only ones: ArcPy reads
        an empty shapefile text field as spaces (e.g. ``"    "``), which
        would otherwise add ``""`` to the set.
    """
    mods = set()
    with arcpy.da.SearchCursor(fc, [fld]) as cur:
        for (v,) in cur:
            text = str(v).strip().lower() if v is not None else ""
            if text:
                mods.add(text)
    return mods


def stop_to_candidate_roads(
    join_fc: str, fullname: str, mods: set[str]
) -> dict[str, dict[str, set[str]]]:
    """Maps each stop ID to the roads inside its buffer.

    Args:
        join_fc: The feature class from the stop-to-road spatial join.
        fullname: The field containing the full roadway name.
        mods: A set of modifiers to remove during road name normalization.

    Returns:
        A dictionary where keys are 'stop_id's and values map each normalized
        name of a road spatially joined to that stop to the original names of
        those same road features. Stops with no roads in their buffer are absent.
    """
    sc: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    with arcpy.da.SearchCursor(join_fc, ["stop_id", fullname]) as cur:
        for sid, full in cur:
            if full:
                sc[sid][normalize_street(full, mods)].add(full)
    return sc


def detect_typos(
    stops_df: pd.DataFrame,
    stop2roads: dict[str, dict[str, set[str]]],
    mods: set[str],
    thresh: int,
) -> pd.DataFrame:
    """Compares stop name parts to nearby road names to find likely typos.

    For each stop, it splits the stop name into parts. Each part is then
    compared against the set of nearby road names for that stop. If a part
    is very similar (but not identical) to a nearby road name, it's flagged
    as a potential typo: each nearby road is scored once with
    :func:`dl_score`, and up to three scoring at least ``thresh`` are
    reported. Stops with no roads in their buffer are skipped and counted as
    unassessed.

    Args:
        stops_df: DataFrame of all GTFS stops.
        stop2roads: A mapping from stop_id to {normalized road name -> original
            names} for the roads inside that stop's buffer.
        mods: A set of modifiers to remove during name normalization.
        thresh: The similarity score (0-100) threshold for flagging a typo.

    Returns:
        A pandas DataFrame containing details of each potential typo found.
        Has the same columns, with no rows, when nothing is found.
    """
    out_rows = []
    unassessed = 0

    for rec in stops_df.itertuples(index=False):
        # Ensure sid and sname are strings to satisfy the type checker
        sid, sname = str(rec.stop_id), str(rec.stop_name)
        pieces = split_stop_name(sname, mods)
        candidates = stop2roads.get(sid)
        if not candidates:
            # No roads within this stop's buffer -- nothing to compare against.
            unassessed += 1
            continue

        for frag in pieces:
            if frag in candidates:
                continue
            # Score each road once, in the order reported. get_close_matches
            # scored (road, fragment) instead, which can differ, so it dropped
            # some pairs whose reported score met the threshold.
            scored = sorted(((dl_score(frag, m), m) for m in candidates), reverse=True)
            for score, match in scored[:3]:
                if thresh <= score < 100:
                    for orig in sorted(candidates[match]):
                        out_rows.append(
                            {
                                "stop_id": sid,
                                "stop_name": sname,
                                "street_in_stop_name": frag,
                                "similar_road_name_clean": match,
                                "similar_road_name_orig": orig,
                                "similarity_score": round(score, 1),
                            }
                        )

    if unassessed:
        logging.info("%d stop(s) had no roads within the buffer and were not assessed.", unassessed)

    if not out_rows:
        return pd.DataFrame(
            columns=[
                "stop_id",
                "stop_name",
                "street_in_stop_name",
                "similar_road_name_clean",
                "similar_road_name_orig",
                "similarity_score",
            ]
        )

    return pd.DataFrame(out_rows).sort_values("similarity_score", ascending=False).drop_duplicates()


# -----------------------------------------------------------------------------
# STREET-TYPE CHECK
# -----------------------------------------------------------------------------

# Metres per unit for the units BUFFER_DISTANCE_UNIT accepts.
UNIT_TO_METRES: dict[str, float] = {"feet": 0.3048, "meters": 1.0}


def distance_in_sr_units(value: float, unit: str, meters_per_unit: float) -> float:
    """Convert a distance into the linear units of a projected spatial reference.

    Args:
        value: The distance to convert.
        unit: The unit of *value*; a key of :data:`UNIT_TO_METRES`.
        meters_per_unit: Metres per linear unit of the spatial reference, e.g.
            ``arcpy.SpatialReference(2248).metersPerUnit``.

    Returns:
        The distance expressed in the spatial reference's linear units.

    Raises:
        ValueError: If *unit* is not supported or *meters_per_unit* is not
            positive (the spatial reference is not projected).
    """
    factor = UNIT_TO_METRES.get(unit.strip().lower())
    if factor is None:
        raise ValueError(f"Unit '{unit}' not supported; use one of {sorted(UNIT_TO_METRES)}.")
    if not meters_per_unit or meters_per_unit <= 0:
        raise ValueError("Street-type checks require a projected TARGET_CRS with linear units.")
    return value * factor / meters_per_unit


def build_street_type_lookup(local_aliases: Mapping[str, str]) -> dict[str, str]:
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
    lookup: dict[str, str] = {}
    for standard, spellings in USPS_STREET_SUFFIXES.items():
        for spelling in spellings:
            lookup.setdefault(spelling.lower(), standard)
    lookup.update({standard.lower(): standard for standard in USPS_STREET_SUFFIXES})
    lookup.update({k.strip().lower(): v.strip().upper() for k, v in local_aliases.items()})
    return lookup


def parse_street_type(name: str, street_types: Mapping[str, str] | None = None) -> tuple[str, str]:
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
    words = normalize_street(name, set()).split()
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


def within_distance_join_fc(target: str, join: str, out_fc: str, dist: float, unit: str) -> None:
    """Join each target feature to every join feature within a distance.

    Args:
        target: The target feature class (stop points).
        join: The feature class to join (roads).
        out_fc: The path for the output feature class. Its ``TARGET_FID`` and
            ``JOIN_FID`` fields hold the object IDs of each pair.
        dist: The search distance.
        unit: The units for the search distance (e.g., 'feet', 'meters').
    """
    if arcpy.Exists(out_fc):
        arcpy.management.Delete(out_fc)
    arcpy.analysis.SpatialJoin(
        target,
        join,
        out_fc,
        join_operation="JOIN_ONE_TO_MANY",
        join_type="KEEP_COMMON",
        match_option="WITHIN_A_DISTANCE",
        search_radius=f"{dist} {unit}",
    )


def road_distances_by_stop(
    join_fc: str, stops_fc: str, roads_fc: str, fullname: str
) -> dict[str, list[tuple[str, float]]]:
    """Map each stop ID to the name and distance of every road joined to it.

    Args:
        join_fc: Output of :func:`within_distance_join_fc`, with the stop
            points as target and the roads as join features.
        stops_fc: The stop points used as the join target.
        roads_fc: The roads used as the join features.
        fullname: The field containing the full roadway name.

    Returns:
        A dictionary mapping each ``stop_id`` to ``(road name, distance)``
        pairs, one per joined road feature. Distances are planar, in the
        layers' shared linear units. Stops with no joined road are absent.
    """
    pairs = []
    with arcpy.da.SearchCursor(join_fc, ["TARGET_FID", "JOIN_FID"]) as cur:
        for target_fid, join_fid in cur:
            if join_fid is not None and join_fid >= 0:
                pairs.append((target_fid, join_fid))
    stop_fids = {target_fid for target_fid, _ in pairs}
    road_fids = {join_fid for _, join_fid in pairs}

    stops = {}
    with arcpy.da.SearchCursor(stops_fc, ["OID@", "SHAPE@", "stop_id"]) as cur:
        for oid, shape, stop_id in cur:
            if oid in stop_fids and shape is not None:
                stops[oid] = (shape, str(stop_id))
    roads = {}
    with arcpy.da.SearchCursor(roads_fc, ["OID@", "SHAPE@", fullname]) as cur:
        for oid, shape, name in cur:
            if oid in road_fids and shape is not None:
                roads[oid] = (shape, name)

    nearby: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for target_fid, join_fid in pairs:
        if target_fid in stops and join_fid in roads:
            point, stop_id = stops[target_fid]
            line, name = roads[join_fid]
            nearby[stop_id].append((name, point.distanceTo(line)))
    return dict(nearby)


def detect_street_type_mismatches(
    stops_df: pd.DataFrame,
    nearby_roads: dict[str, list[tuple[str, float]]],
    candidate_distance: float,
    ambiguity_distance: float,
    unit: str,
) -> pd.DataFrame:
    """Flag unique nearby type conflicts using two inclusive distance limits.

    Distances use the layers' common projected units. A candidate must lie
    within candidate_distance. All same-base road features within the larger
    ambiguity_distance must have one recognized type, different from the
    stop's type. A missing type on a same-base road also suppresses a finding.

    Names come from FULLNAME. Base matching is exact after punctuation/case
    normalization, with directional words preserved. Multiple segments or
    equivalent type spellings count as one variant. Unknown types and missing
    stop types are skipped. This check is independent of fuzzy similarity.

    Args:
        stops_df: DataFrame of GTFS stops with stop_id and stop_name.
        nearby_roads: Output of :func:`road_distances_by_stop`: stop_id ->
            ``(road name, distance)`` for roads within ambiguity_distance.
        candidate_distance: Largest distance at which a road can be proposed.
        ambiguity_distance: Distance within which competing types are sought.
        unit: Name of the distance unit, reported in the output.

    Returns:
        A DataFrame with one row per flagged street in a stop name. Has the
        same columns, with no rows, when nothing is found.

    Raises:
        ValueError: Unless 0 < candidate_distance <= ambiguity_distance and
            both are finite.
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

    street_types = build_street_type_lookup(STREET_TYPE_ALIASES)
    findings = []
    for rec in stops_df.itertuples(index=False):
        sid, sname = str(rec.stop_id), str(rec.stop_name)
        nearby = []
        for name, distance in nearby_roads.get(sid, []):
            if distance <= ambiguity_distance:
                base, street_type = parse_street_type(name, street_types)
                nearby.append((base, street_type, str(name), distance))

        # An empty modifier set preserves types while reusing the existing
        # intersection-name splitting rules. Compare each named street alone.
        for street in split_stop_name(sname, set()):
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
                    "stop_id": sid,
                    "stop_name": sname,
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
            field mapping, which can come from prompts rather than the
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
        "STOP VS ROADNAME CHECKER (ARCPY) RUN LOG",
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
    """Main script execution function.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if GTFS_FOLDER == r"path\to\your\GTFS" or OUTPUT_DIR == r"path\to\output":
        logging.warning(
            "GTFS_FOLDER and/or OUTPUT_DIR are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2
    # workspace
    WORK_GDB = create_work_gdb(OUTPUT_DIR)

    # GTFS stops
    logging.info("Loading GTFS stops …")
    stops_df = load_gtfs_stops(GTFS_FOLDER)
    stops_raw = fgdb_path(WORK_GDB, "stops_raw")
    make_stops_fc(stops_df, stops_raw, STOPS_CRS)

    # Project stops
    stops_proj = fgdb_path(WORK_GDB, "stops_proj")
    logging.info("Projecting stops → %s …", TARGET_CRS)
    safe_project_or_copy(stops_raw, stops_proj, TARGET_CRS)

    # Project roads
    roads_proj = fgdb_path(WORK_GDB, "roads_proj")
    logging.info("Projecting roads …")
    safe_project_or_copy(ROADWAYS_PATH, roads_proj, TARGET_CRS)

    # Roadway schema
    logging.info("Mapping roadway fields …")
    col_map = map_road_fields(roads_proj)
    # Without a street-type field, strip no modifiers: falling back to FULLNAME
    # would treat whole road names as modifiers and blank them out.
    type_field = col_map.get("RW_TYPE_US")
    mods = modifiers_from_roads(roads_proj, type_field) if type_field else set()
    logging.info("Found %d modifiers.", len(mods))

    # For the run logs: the field mapping can come from prompts, which the
    # CONFIGURATION block does not record.
    outputs: list[str] = []
    summary = [
        f"Stops loaded: {len(stops_df)}",
        "Roadway field mapping: "
        + ", ".join(f"{expected} -> {actual}" for expected, actual in col_map.items()),
        f"Work geodatabase: {WORK_GDB}",
    ]

    # Street-type check, on the projected stop points. A disabled check
    # leaves any earlier street-type report untouched.
    if not CHECK_STREET_TYPES:
        summary.append("Street-type check: disabled")
    else:
        sr = arcpy.SpatialReference(TARGET_CRS)
        candidate_distance = distance_in_sr_units(
            STREET_TYPE_CANDIDATE_DISTANCE, BUFFER_DISTANCE_UNIT, sr.metersPerUnit
        )
        ambiguity_distance = distance_in_sr_units(
            STREET_TYPE_AMBIGUITY_DISTANCE, BUFFER_DISTANCE_UNIT, sr.metersPerUnit
        )
        near_fc = fgdb_path(WORK_GDB, "stops_roads_near")
        logging.info(
            "Checking street types (%s/%s %s) …",
            STREET_TYPE_CANDIDATE_DISTANCE,
            STREET_TYPE_AMBIGUITY_DISTANCE,
            BUFFER_DISTANCE_UNIT,
        )
        within_distance_join_fc(
            stops_proj, roads_proj, near_fc, STREET_TYPE_AMBIGUITY_DISTANCE, BUFFER_DISTANCE_UNIT
        )
        nearby = road_distances_by_stop(near_fc, stops_proj, roads_proj, col_map["FULLNAME"])
        type_df = detect_street_type_mismatches(
            stops_df, nearby, candidate_distance, ambiguity_distance, sr.linearUnitName
        )
        type_csv = os.path.join(OUTPUT_DIR, STREET_TYPE_OUTPUT_CSV)
        type_df.to_csv(type_csv, index=False)
        logging.info("Wrote %d street-type mismatches → %s", len(type_df), type_csv)
        outputs.append(type_csv)
        summary.append(f"Street-type mismatches: {len(type_df)}")

    # Buffer stops
    stops_buf = fgdb_path(WORK_GDB, "stops_buf")
    logging.info("Buffering stops (%s %s) …", BUFFER_DISTANCE, BUFFER_DISTANCE_UNIT)
    buffer_fc(stops_proj, stops_buf, BUFFER_DISTANCE, BUFFER_DISTANCE_UNIT)

    # Spatial join
    join_fc = fgdb_path(WORK_GDB, "stops_roads_join")
    logging.info("SpatialJoin buffers ↔ roads …")
    spatial_join_fc(stops_buf, roads_proj, join_fc)

    # Build lookup dictionary
    stop2rd = stop_to_candidate_roads(join_fc, col_map["FULLNAME"], mods)

    # Detect typos
    logging.info("Running difflib matching …")
    typos = detect_typos(stops_df, stop2rd, mods, SIMILARITY_THRESHOLD)

    # Output. Always write, so a clean run replaces stale findings from an
    # earlier run with a header-only CSV.
    out_csv = os.path.join(OUTPUT_DIR, OUTPUT_CSV)
    typos.to_csv(out_csv, index=False)
    if typos.empty:
        logging.info("No potential typos found; wrote header-only CSV → %s", out_csv)
    else:
        logging.info("Wrote %d rows → %s", len(typos), out_csv)
    outputs.append(out_csv)
    summary.append(f"Potential typos: {len(typos)}")

    # Sidecar run log next to each CSV written — required by default so
    # outputs are always traceable.
    summary += ["Outputs written:", *(f"  {path}" for path in outputs)]
    for path in outputs:
        if not write_run_log(Path(path), summary) and REQUIRE_RUN_LOG:
            logging.error(
                "Run log could not be written. Set REQUIRE_RUN_LOG = False to "
                "suppress this error when a sidecar file is genuinely impossible."
            )
            return 1

    logging.info("All done. Workspace retained at %s for inspection.", WORK_GDB)
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        logging.exception("Processing failed")
        sys.exit(1)
