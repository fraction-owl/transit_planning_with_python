"""Merge Census CSVs, merge TIGER shapefiles, join to output (end-to-end open-source pipeline).

GeoPandas equivalent of the ArcPy pipeline.  Runs three stages in one process,
passing DataFrames between stages in memory — no intermediate disk writes are
required, though they can be enabled via configuration.

Workflow
--------
1) CSV stage (pandas):
        Discover and merge Census + LODES CSVs into a single block-level
        attribute table, optionally filtered by county FIPS.
2) TIGER stage (GeoPandas):
        Discover and merge TIGER/Line tabblock shapefiles into a single
        GeoDataFrame, with the same optional FIPS filter applied.
3) Join stage (GeoPandas):
        Merge attributes onto block geometry on the 15-digit block FIPS
        identifier, split every tract count across its blocks by block
        population (TIGER POP20) or households (block-level H9; TIGER
        HOUSING20, which includes vacant units, as a warned fallback),
        optionally patch in supplemental job sites missing from LODES (see
        ``SUPPLEMENTAL_JOBS_PATH``), and write the final output.

Configuration
-------------
At minimum, set INPUT_CSV_DIR, INPUT_SHP_DIR, and OUTPUT_DIR. Set
INTERMEDIATE_COMBINED_CSV_NAME or INTERMEDIATE_MERGED_SHP_NAME to an empty string or None to
skip writing those intermediate artifacts; the pipeline will still run in memory.

Outputs
-------
All paths below default into ``OUTPUT_DIR``:

- ``va_md_dc_blocks_plus_data.shp`` (``FINAL_JOINED_FEATURES_NAME``): final
  block geometry with the joined attributes (Stage 3).
- ``joined_blocks.csv`` (``INTERMEDIATE_COMBINED_CSV_NAME``): optional Stage 1
  tract-level attribute table; set the name to ""/None to skip.
- ``va_md_dc_blocks_fips_merge.shp`` (``INTERMEDIATE_MERGED_SHP_NAME``):
  optional Stage 2 merged, FIPS-filtered block geometry; set the name to
  ""/None to skip.
- With supplemental sites, a matching ``_runlog.txt`` records the effective
  mode, source file and changes in block job totals.

Notes:
    * All TIGER input layers must share the same CRS.
    * Shapefile outputs truncate column names to 10 chars; use a GeoPackage
      (``.gpkg``) to preserve full names.
    * Zipped TIGER archives are read transparently via the ``zip://`` VFS prefix.

Helpful links
-------------
    Demographic data: https://data.census.gov/table
    Jobs data:        https://lehd.ces.census.gov/data/
    Geographic data:  https://www.census.gov/cgi-bin/geo/shapefiles/index.php
    County FIPS codes: https://transition.fcc.gov/oet/info/maps/census/fips/fips.txt

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass the matching CLI flags:
``--input-csv-dir``, ``--input-shp-dir``, ``--output``, ``--fips``, ``--fips-file``, ...) and
run from a shell or a Jupyter notebook.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import logging
import os
import re
import sys
import zipfile
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Callable,
    Final,
    Hashable,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
)

import geopandas as gpd
import numpy as np
import pandas as pd
from geopandas import GeoDataFrame
from pandas import DataFrame

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# ---- Stage 1: CSV inputs ----------------------------------------------------
#: Root folder holding every Census download (plain CSV, *.csv.gz*, or ZIPs).
#: Sub-directories are searched automatically.
INPUT_CSV_DIR: str | Path = r"Path\To\Your\Census_Table_Data_Files"  # <<< EDIT ME

# ---- Stage 2: TIGER inputs --------------------------------------------------
#: Root folder containing one or more TIGER/Line shapefiles. Sub-directories
#: are searched automatically; zipped archives are read transparently.
INPUT_SHP_DIR: str | Path = r"Path\To\Your\TIGER_Shapefiles"  # <<< EDIT ME

#: Glob pattern matched against TIGER shapefile (and matching .zip) basenames.
#: Typical: "tl_*_*_tabblock20.shp" for blocks, "tl_*_*_bg.shp" for block groups.
TIGER_INPUT_GLOB: str = "tl_*_*_tabblock20.shp"

# ---- Shared: optional FIPS filter ------------------------------------------
#: 5-digit county FIPS codes. Applied in both Stage 1 and Stage 2.
#: Leave empty ([]) to export everything.
FIPS_TO_FILTER: List[str] = [
    # "11001",
    # "24031",
    # "24033",
    # "51683",
    # "51685",
    # "51059",
    # "51013",
    # "51510",
    # "51600",
    # "51610",
    # "51107",
    # "51153",
]

#: Optional text file of county FIPS codes, one per line, used instead of
#: FIPS_TO_FILTER when set. See planning_settings_example/county_fips.txt;
#: run_planning_tools.py --init writes an editable copy to planning_settings/.
FIPS_FILE: str | Path | None = None  # e.g. r"C:\Data\county_fips.txt"

# ---- Outputs ----------------------------------------------------------------
#: Folder all three outputs below are written into.
OUTPUT_DIR: str | Path = r"Path\To\Your\Output_Folder"  # <<< EDIT ME

#: Intermediate combined CSV filename from Stage 1. Set to "" or None to skip writing.
INTERMEDIATE_COMBINED_CSV_NAME: str | None = "joined_blocks.csv"
INTERMEDIATE_COMBINED_CSV: str | None = (
    None
    if not INTERMEDIATE_COMBINED_CSV_NAME
    else str(Path(OUTPUT_DIR) / INTERMEDIATE_COMBINED_CSV_NAME)
)

#: Intermediate merged geometry filename from Stage 2 (Shapefile *.shp or
#: GeoPackage *.gpkg). Set to "" or None to skip writing.
INTERMEDIATE_MERGED_SHP_NAME: str | None = "va_md_dc_blocks_fips_merge.shp"
INTERMEDIATE_MERGED_SHP: str | None = (
    None
    if not INTERMEDIATE_MERGED_SHP_NAME
    else str(Path(OUTPUT_DIR) / INTERMEDIATE_MERGED_SHP_NAME)
)

#: Final joined geometry + attributes filename (Stage 3 output).
FINAL_JOINED_FEATURES_NAME: str = "va_md_dc_blocks_plus_data.shp"
FINAL_JOINED_FEATURES: str = str(Path(OUTPUT_DIR) / FINAL_JOINED_FEATURES_NAME)

# ---- Supplemental job sites (optional) ---------------------------------------
# One row per site with positive jobs, optional name and source_note.
# CSV: lon (X), lat (Y) in WGS 84 decimal degrees. GeoJSON or .shp/.zip:
# points or polygons with a defined CRS. Points must be inside one block.
# Polygon shares use equal-area intersections (EPSG:6933). Include all counties
# the site crosses. Use GeoPackage output to retain fractional job estimates.
# Supply wage_class (low/mid/high/unknown) OR low_wage, mid_wage, high_wage
# counts. Any unclassified balance goes to unk_wage.
# "add" is for jobs missing from LODES. Check for overlap with existing jobs.
# "override" replaces ALL jobs and wage bands in every affected block with
# the combined site estimates. Include other employers in those totals.
SUPPLEMENTAL_JOBS_PATH: str | Path | None = None
SUPPLEMENTAL_JOBS_MODE: str = "add"  # "add" | "override"
SUPPLEMENTAL_JOBS_CSV: str | Path | None = None  # Legacy fallback for existing notebooks.
REQUIRE_RUN_LOG: bool = True  # Record the supplemental job adjustments when enabled.

# ---- Join settings ----------------------------------------------------------
LEFT_KEY: Final[str] = "GEOID20"  # 15-digit block ID in geometry
RIGHT_KEY: Final[str] = "GEO_ID"  # 24-char Census ID in CSV (last 15 chars used)
DERIVATION_SRC: Final[str] = "GEO_ID_blk"  # fallback CSV column post-merge
FORCE_FLOAT: Final[bool] = True  # cast nullable Int64 → float64 for shapefile safety
MAX_FIELD_LEN: Final[int] = 10  # DBF column-name limit

# ---- CSV topic signatures ---------------------------------------------------
#: File-name token signatures used to bucket CSV/GZ/ZIP inputs by topic.
#: ALL tokens listed for a topic must appear in the file name (case-insensitive), each
#: as a whole code: "B19001" matches "ACSDT5Y2024.B19001-Data.csv" but not the race
#: iteration "B19001A", and "P1" does not match "P12". Pin a vintage by adding its
#: product code, e.g. ("ACSDT5Y2024", "B19001"). Files that disagree on the same
#: geography (two vintages, say) abort the run rather than one being silently kept.
#: Tract tables may be downloaded at the block-group or block level instead; those rows
#: are summed to their tract, with a warning when a download leaves out populated block
#: groups of a tract it covers. A tract covered at two levels of the same table (a tract
#: file plus a block-group file) aborts the run. S0801 must be tract-level.
TOPIC_SIGNATURES: dict[str, Sequence[str] | str] = {
    "POP_FILES": ("P1",),
    "HH_FILES": ("H9",),
    "JOBS_FILES": ("_S000_JT00_",),  # LODES WAC
    "INCOME_FILES": ("B19001",),
    "ETHNICITY_FILES": ("P9",),
    "LANGUAGE_FILES": ("C16001",),
    "VEHICLE_FILES": ("B08201",),
    "AGE_FILES": ("B01001",),
    "COMMUTE_FILES": ("S0801",),
}

# ---- Tract -> block disaggregation ------------------------------------------
#: Income, ethnicity, language, vehicle and age tables arrive at the tract level, so
#: after the block<->tract join every block in a tract carries that tract's totals
#: verbatim. For an *additive count* that over-counts — each block claims the whole
#: tract figure — so each configured count is split across the tract's blocks in
#: proportion to a block-level weight (population for person counts, households for
#: household counts): ``tract_total * block_weight / sum(block_weight over the tract)``.
#: The parts then sum back to the tract total, and a partial-area service-area clip
#: downstream keeps a proportional slice. Each entry maps the derived tract column to
#: ``(weight_column, output_column)``; output names stay <=10 chars so the Shapefile
#: writer does not truncate them. ``perc_*`` ratio columns are intentionally excluded —
#: percentages are not additive and must never be area-weighted.
TRACT_COUNT_DISAGG: dict[str, tuple[str, str]] = {
    "low_income": ("total_hh", "low_income"),  # households under the low-income bands
    "minority": ("total_pop", "minority"),  # non-white-alone residents
    "all_nwell": ("total_pop", "lep"),  # limited-English-proficiency residents
    "all_lo_veh_hh": ("total_hh", "lo_veh_hh"),  # households with 0-1 vehicles
    "all_lo_veh_hh_mod": ("total_hh", "lo_veh_mod"),  # low-vehicle, excl. 1-person/1-vehicle
    "all_youth": ("total_pop", "youth"),  # residents age 15-21
    "all_elderly": ("total_pop", "elderly"),  # residents age 65+
    # Commuting (ACS S0801) worker counts, reconstructed from percentages in
    # _derive_commute. Weighted by population (blocks carry no worker count); the
    # percentages/mean themselves are intentionally absent here — never area-weighted.
    "commute_workers": ("total_pop", "cmt_wrkrs"),  # workers 16+
    "commute_transit": ("total_pop", "cmt_trnst"),  # commute by public transit
    "commute_drove": ("total_pop", "cmt_drove"),  # drove alone
    "commute_carpool": ("total_pop", "cmt_carpl"),  # carpooled
    "commute_wfh": ("total_pop", "cmt_wfh"),  # worked from home
    "commute_person_min": ("total_pop", "cmt_pmin"),  # commuter-minutes (excl. WFH)
    "commute_timed": ("total_pop", "cmt_timed"),  # their commuters (mean = cmt_pmin / this)
}

#: Every other tract count (income bands, race groups, per-language LEP, vehicle
#: detail, age bands) is split the same way, in place, so no block row carries a
#: whole-tract figure that could be summed as a block count. Counts from the
#: household-universe tables listed here are weighted by households; all others by
#: population.
HOUSEHOLD_UNIVERSE_COUNTS: frozenset[str] = frozenset(
    {
        # B19001 household income
        "sub_10k",
        "10k_15k",
        "15k_20k",
        "20k_25k",
        "25k_30k",
        "30k_35k",
        "35k_40k",
        "40k_45k",
        "45k_50k",
        "50k_60k",
        "60k_75k",
        "75k_100k",
        "100k_125k",
        "125k_150k",
        "150k_200k",
        "low_income",
        # B08201 household size by vehicles available
        "all_hhs",
        "veh_0_all_hh",
        "veh_1_all_hh",
        "veh_0_hh_1",
        "veh_1_hh_1",
        "veh_0_hh_2",
        "veh_1_hh_2",
        "veh_0_hh_3",
        "veh_1_hh_3",
        "veh_2_hh_3",
        "veh_0_hh_4p",
        "veh_1_hh_4p",
        "veh_2_hh_4p",
        "all_lo_veh_hh",
        "all_lo_veh_hh_mod",
    }
)

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# ---- Sentinel defaults — detect un-edited placeholder paths ----------------
_DEFAULT_INPUT_CSV_DIR: str = r"Path\To\Your\Census_Table_Data_Files"
_DEFAULT_INPUT_SHP_DIR: str = r"Path\To\Your\TIGER_Shapefiles"
_DEFAULT_OUTPUT_DIR: str = r"Path\To\Your\Output_Folder"
_DEFAULT_INTERMEDIATE_COMBINED_CSV: str = str(Path(_DEFAULT_OUTPUT_DIR) / "joined_blocks.csv")
_DEFAULT_INTERMEDIATE_MERGED_SHP: str = str(
    Path(_DEFAULT_OUTPUT_DIR) / "va_md_dc_blocks_fips_merge.shp"
)
_DEFAULT_FINAL_JOINED_FEATURES: str = str(
    Path(_DEFAULT_OUTPUT_DIR) / "va_md_dc_blocks_plus_data.shp"
)

# === END CONFIG ===


class _Unset:
    """Sentinel type for _check_placeholders args whose valid values include None/""."""


#: Sentinel instance: "argument not supplied, fall back to the module constant".
_UNSET: Final[_Unset] = _Unset()

# =============================================================================
# STAGE 1: CSV DISCOVERY & MERGE  (pandas)
# =============================================================================

GEO_ID_COL: Final[str] = "GEO_ID"
_UNFRIENDLY_COL_RE = re.compile(r"^[A-Z]{2,}\d{3,}.*")
#: Temporary per-row record of the input file, used to name files in duplicate errors.
_SOURCE_COL: Final[str] = "_source_file"
#: Census summary level of a tract: the first three characters of its ``GEO_ID``.
_TRACT_LEVEL: Final[str] = "140"
#: Summary levels nested inside a tract, which a tract table can also be downloaded at.
_SUB_TRACT_LEVELS: Final[dict[str, str]] = {"150": "block group", "100": "block"}
#: FIPS digits after ``US`` in a block-group (12) or block (15) ``GEO_ID``.
_SUB_TRACT_DIGITS: Final[dict[str, int]] = {"150": 12, "100": 15}


def _token_match(name: str, tokens: Sequence[str] | str) -> bool:
    """Return True if *all* tokens occur in *name* as whole codes (case-insensitive).

    A token that starts or ends with a letter or digit must sit against a
    non-alphanumeric boundary there, so a table code matches only itself:
    ``B19001`` does not match the race-iteration table ``B19001A``, and ``P1`` does
    not match ``P12`` or ``DP1``. Tokens that begin and end with a separator (the
    LODES ``_S000_JT00_``) still match anywhere.
    """
    if isinstance(tokens, str):
        tokens = (tokens,)
    low = name.lower()
    for tok in tokens:
        tok_low = tok.lower()
        pattern = re.escape(tok_low)
        if tok_low[:1].isalnum():
            pattern = r"(?<![a-z0-9])" + pattern
        if tok_low[-1:].isalnum():
            pattern += r"(?![a-z0-9])"
        if re.search(pattern, low) is None:
            return False
    return True


def _zip_data_members(zip_path: str | Path) -> dict[str, list[tuple[str, int]]]:
    """Map each '*-Data.csv' member's base name to its (member name, size) entries.

    Reads only the ZIP central directory (no extraction). Returns an empty map
    when the archive cannot be read, so a corrupt ZIP never suppresses a loose CSV.
    """
    members: dict[str, list[tuple[str, int]]] = {}
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if info.filename.lower().endswith("-data.csv"):
                    base = Path(info.filename).name.lower()
                    members.setdefault(base, []).append((info.filename, info.file_size))
    except (zipfile.BadZipFile, OSError):
        return {}
    return members


def _sha256(stream: Any) -> str:
    """Return the SHA-256 hex digest of a binary stream, read in 1 MiB chunks."""
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _same_as_zip_member(loose: Path, zip_path: str, member: str) -> bool:
    """Return True if *loose* has exactly the bytes of *member* inside *zip_path*."""
    try:
        with zipfile.ZipFile(zip_path) as zf, zf.open(member) as packed, loose.open("rb") as fh:
            return _sha256(packed) == _sha256(fh)
    except (zipfile.BadZipFile, OSError):
        return False


def _dedupe_extracted_zip_members(paths: Sequence[str]) -> list[str]:
    """Drop loose '*-Data.csv' files that duplicate a '-Data.csv' member of a ZIP.

    ``_read_csv_any`` reads a Census ZIP's '-Data.csv' member directly, so when
    the same archive has also been unzipped in place — as a person or a calling
    script may do — the scanned root
    holds both the ``*.zip`` and the extracted ``*-Data.csv``. Bucketing both
    would concatenate the identical table twice (duplicate GEO_ID rows). A loose
    CSV is treated as redundant only when its base name matches a member of a ZIP
    in the same bucket AND its bytes are identical to that member (size first,
    then a content hash), so the ZIP is kept and the extracted copy dropped.
    Anything else — another geography, a re-saved or edited copy — is kept, and a
    real conflict is then caught by the duplicate check in ``_load_and_concat``.
    """
    members: dict[str, list[tuple[str, str, int]]] = {}
    for p in paths:
        if p.lower().endswith(".zip"):
            for base, entries in _zip_data_members(p).items():
                members.setdefault(base, []).extend((p, name, size) for name, size in entries)
    if not members:
        return list(paths)

    kept: list[str] = []
    for p in paths:
        base = Path(p).name.lower()
        if base.endswith("-data.csv") and base in members:
            try:
                size = Path(p).stat().st_size
            except OSError:
                size = -1
            if any(
                member_size == size and _same_as_zip_member(Path(p), zip_path, member)
                for zip_path, member, member_size in members[base]
            ):
                logging.info(
                    "Skipping '%s'; byte-identical to a ZIP member already in this bucket.",
                    p,
                )
                continue
        kept.append(p)
    return kept


def discover_census_files(
    root_dir: str | Path,
    signatures: Mapping[str, Sequence[str] | str] = TOPIC_SIGNATURES,
) -> dict[str, list[str]]:
    """Recursively locate Census data files and bucket them by topic.

    Accepts plain CSV, CSV.GZ, or ZIP archives. ZIPs are returned as the
    ZIP path itself; content is handled later by ``_read_csv_any``. A loose
    ``*-Data.csv`` that merely duplicates a ZIP member already in the same
    bucket (e.g. an in-place unzip) is dropped, so the table is read once.
    File order is sorted for determinism.
    """
    buckets: dict[str, list[str]] = {k: [] for k in signatures}
    root = Path(root_dir).expanduser().resolve()

    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if not path.name.lower().endswith(("-data.csv", ".csv.gz", ".zip")):
            continue
        for var, sig in signatures.items():
            if _token_match(path.name, sig):
                buckets[var].append(str(path))
                break

    for var, lst in buckets.items():
        buckets[var] = sorted(_dedupe_extracted_zip_members(lst))
    return buckets


def _read_csv_any(path: str | Path, **read_kwargs: Any) -> pd.DataFrame:
    """Read a CSV/CSV.GZ directly, or the first '-Data.csv' member in a ZIP."""
    p = Path(path)
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as zf:
            members = [m for m in zf.namelist() if m.lower().endswith("-data.csv")]
            if not members:
                raise FileNotFoundError(f"No '*-Data.csv' inside {p}")
            with zf.open(members[0]) as fh, io.TextIOWrapper(fh, encoding="utf-8") as txt:
                return pd.read_csv(txt, **read_kwargs)
    return pd.read_csv(p, **read_kwargs)


def _fill_numeric_only(df: pd.DataFrame, value: int | float = 0) -> pd.DataFrame:
    """Replace only numeric NaNs with *value*; leave object columns untouched."""
    numeric_cols = df.select_dtypes(include="number").columns
    df[numeric_cols] = df[numeric_cols].fillna(value)
    return df


def _clean_name_cols(df: pd.DataFrame) -> None:
    """Sanitize NAME-like columns in place (remove CR/LF/TAB)."""
    for col in df.filter(regex=r"^NAME").columns:
        df[col] = df[col].astype(str).str.replace(r"[\r\n\t]+", " ", regex=True).str.strip()


def _dedupe_topic_rows(df: pd.DataFrame, key: Hashable) -> pd.DataFrame:
    """Collapse rows that repeat *key* with identical data; reject conflicting repeats.

    A topic bucket can gather more than one input file for the same geography — a
    copy of the same download, or a second ACS vintage of the table. Concatenated,
    those files repeat every ``GEO_ID``, and because the later GEO_ID merges and the
    one-to-many block<->tract join both fan out on the key, each repeat becomes a
    *multiplicative* row explosion.

    Rows that repeat a key with the same data (``NAME`` labels aside) are collapsed
    to one. A key that repeats with *different* data is an ambiguous input — keeping
    either row would silently pick a vintage — so it raises, naming the files. The
    temporary ``_SOURCE_COL`` added by ``_load_and_concat`` is kept so that
    ``_roll_up_to_tracts`` can name files too; ``_load_and_concat`` drops it.

    Raises:
        ValueError: If any key repeats with conflicting values.
    """
    if key not in df.columns:
        return df
    data_cols = [c for c in df.columns if c != _SOURCE_COL and not str(c).startswith("NAME")]
    unique = df.drop_duplicates(subset=data_cols)
    conflicts = unique[unique.duplicated(subset=[key], keep=False)]
    if not conflicts.empty:
        keys = conflicts[key].astype(str).unique().tolist()
        files = (
            sorted(conflicts[_SOURCE_COL].astype(str).unique())
            if _SOURCE_COL in conflicts.columns
            else []
        )
        raise ValueError(
            f"{len(keys)} geography key(s) in '{key}' carry conflicting values across input "
            f"rows (e.g. {', '.join(keys[:3])}); files involved: {files}. Keep one table and "
            "vintage per topic: remove the extra file, or pin the vintage in TOPIC_SIGNATURES "
            "(e.g. ('ACSDT5Y2024', 'B19001'))."
        )
    dropped = len(df) - len(unique)
    if dropped:
        logging.info(
            "Collapsed %d duplicate row(s) on '%s' carrying identical data (same geography "
            "supplied more than once).",
            dropped,
            key,
        )
    return unique.reset_index(drop=True)


def _roll_up_to_tracts(df: pd.DataFrame, how: Literal["sum", "reject"]) -> pd.DataFrame:
    """Sum the block-group and block rows of a tract table up to their tract.

    A ``GEO_ID`` starts with its Census summary level: ``140`` for a tract
    (``1400000US`` + 11 digits), ``150`` for a block group (12 digits), ``100`` for a
    block (15 digits). The tract builders key every topic on the 11-digit tract, so
    block-group and block rows are summed to their tract here, before the
    ``_derive_*`` step computes totals and percentages from the counts. Rows at any
    other level pass through unchanged (they match no tract).

    Each level carries the whole tract's count, so a tract covered at two levels (a
    tract download and a block-group download of the same table) would be counted
    twice; that raises, naming the files. Different tracts may come at different
    levels. With ``how="reject"`` (for S0801, whose values are percentages and a
    mean, which cannot be summed) any row below the tract level raises instead.

    Args:
        df: One topic's concatenated rows, still carrying ``_SOURCE_COL``.
        how: ``"sum"`` to roll block-group and block rows up, ``"reject"`` to refuse them.

    Returns:
        ``df`` with its block-group and block rows replaced by one row per tract
        (``GEO_ID`` = ``1400000US`` + tract, ``NAME`` empty).

    Raises:
        ValueError: If a tract is covered at more than one level, or if ``how`` is
            ``"reject"`` and any row lies below the tract level.
    """
    if df.empty or GEO_ID_COL not in df.columns:
        return df
    geo = df[GEO_ID_COL].astype(str)
    level = geo.str[:3]
    below = level.isin(list(_SUB_TRACT_LEVELS))
    if not below.any():
        return df

    def _files(mask: pd.Series) -> list[str]:
        if _SOURCE_COL not in df.columns:
            return []
        return sorted(df.loc[mask, _SOURCE_COL].astype(str).unique())

    if how == "reject":
        raise ValueError(
            f"{int(below.sum())} row(s) below the tract level in {_files(below)}. This "
            "table holds percentages and means, which cannot be summed up to a tract; "
            "download it at the tract level."
        )

    tract = geo.str[9:20].rename("_tract")
    nested = below | level.eq(_TRACT_LEVEL)
    levels_per_tract = level[nested].groupby(tract[nested]).nunique()
    mixed = levels_per_tract.index[levels_per_tract > 1].tolist()
    if mixed:
        clash = nested & tract.isin(mixed)
        names = {_TRACT_LEVEL: "tract", **_SUB_TRACT_LEVELS}
        found = sorted({names[code] for code in level[clash]})
        raise ValueError(
            f"{len(mixed)} tract(s) (e.g. {', '.join(mixed[:3])}) are covered at more than "
            f"one geography level ({', '.join(found)}); files involved: {_files(clash)}. "
            "Each level holds the whole tract's count, so using both would count it twice. "
            "Keep one geography level per table: remove the extra file."
        )

    value_cols = [
        c
        for c in df.columns
        if c not in (GEO_ID_COL, _SOURCE_COL) and not str(c).startswith("NAME")
    ]
    counts = df.loc[below, value_cols].apply(pd.to_numeric, errors="coerce")
    summed = counts.groupby(tract[below]).sum()
    summed.insert(0, GEO_ID_COL, "1400000US" + summed.index.to_series())
    logging.info(
        "Summed %d block-group/block row(s) in %s to %d tract(s).",
        int(below.sum()),
        _files(below),
        len(summed),
    )
    return pd.concat([df.loc[~below], summed.reset_index(drop=True)], ignore_index=True)


def _warn_partial_tract_coverage(
    tract_files: Mapping[str, Sequence[str]], block_pop: pd.Series
) -> None:
    """Warn when a block-group or block download leaves out populated parts of a tract.

    ``_roll_up_to_tracts`` sums a block-group (or block) download to every tract it
    touches. If the download skipped some of a tract's block groups (one selected by
    place, say), that tract's total is too low and nothing fails. This compares, tract
    by tract, the block groups (or blocks) each table supplied with the ones in the
    block layer that have residents, and logs a warning naming the tracts, the missing
    parts and the files. Block groups without residents (such as water-only block
    groups) are not expected. Tracts a download does not touch at all are not checked.

    Args:
        tract_files: The tract-table files read, by topic (e.g. ``{"INCOME_FILES": [...]}``).
        block_pop: Residents per block, indexed by 15-digit block FIPS, from the block
            layer the tract counts are split across.
    """
    pop = pd.to_numeric(pd.Series(block_pop), errors="coerce").fillna(0.0)
    pop.index = pop.index.astype(str)
    pop = pop[pop > 0]
    if pop.empty:
        return
    for topic, files in tract_files.items():
        supplied: dict[str, set[str]] = {code: set() for code in _SUB_TRACT_DIGITS}
        sources: dict[str, set[str]] = {code: set() for code in _SUB_TRACT_DIGITS}
        for path in files:
            geo = _read_csv_any(path, usecols=lambda c: c == GEO_ID_COL, dtype=str)
            if GEO_ID_COL not in geo.columns:
                continue
            ids = geo[GEO_ID_COL].dropna().astype(str)
            for code in _SUB_TRACT_DIGITS:
                parts = ids[ids.str[:3] == code].str[9:]
                if not parts.empty:
                    supplied[code].update(parts)
                    sources[code].add(str(path))
        for code, digits in _SUB_TRACT_DIGITS.items():
            if not supplied[code]:
                continue
            touched = {part[:11] for part in supplied[code]}
            expected = pop.groupby(pop.index.str[:digits]).sum()
            expected = expected[expected.index.str[:11].isin(touched)]
            missing = expected[~expected.index.isin(supplied[code])]
            if missing.empty:
                continue
            name = _SUB_TRACT_LEVELS[code]
            tracts = sorted({part[:11] for part in missing.index})
            logging.warning(
                "%s: %d tract(s) (e.g. %s) were summed from %s rows, but %d of their %ss with "
                "residents in the block layer (e.g. %s; %d residents in all) are missing from "
                "%s. Those tracts' totals are too low: download every %s of each tract, or "
                "download the table at the tract level.",
                topic,
                len(tracts),
                ", ".join(tracts[:3]),
                name,
                len(missing),
                name,
                ", ".join(missing.index[:3]),
                int(missing.sum()),
                sorted(sources[code]),
                name,
            )


def _load_and_concat(
    files: Sequence[str],
    *,
    skiprows: int | Sequence[int] | Callable[[int], bool] | None = None,
    dtype: Mapping[Hashable, str | np.dtype[Any]] | None = None,
    usecols: Sequence[Hashable] | None = None,
    rename: Mapping[str, str] | None = None,
    compression: Literal["infer", "gzip", "bz2", "zip", "xz", "zstd"] | None = None,
    dedupe_key: Hashable | None = GEO_ID_COL,
    tract_rollup: Literal["sum", "reject"] | None = None,
) -> pd.DataFrame:
    """Read multiple Census CSV / CSV-GZ / ZIP files and concatenate the results.

    Embedded control characters in NAME columns are stripped immediately to
    guarantee that every logical record remains on a single physical line
    when the final DataFrame is exported.

    Column renaming occurs *before* column pruning via ``usecols`` (unless
    ``usecols`` is explicitly supplied).

    When ``dedupe_key`` is set (default ``GEO_ID``) and present in the combined
    frame, rows repeating that key with identical data are collapsed and rows
    repeating it with conflicting data raise ``ValueError`` (see
    ``_dedupe_topic_rows``), so a topic that gathered several files for the same
    geography cannot fan out through the downstream merges or silently pick a
    vintage. Pass ``dedupe_key=None`` to disable.

    For tract tables, ``tract_rollup="sum"`` then sums block-group and block rows
    to their tract, raising if a tract is covered at two geography levels, and
    ``"reject"`` refuses them (see ``_roll_up_to_tracts``). ``None`` (the default,
    for block tables) skips this step.
    """
    frames: list[pd.DataFrame] = []
    for path in files:
        read_kwargs: dict[str, Any] = {}
        if compression is not None:
            read_kwargs["compression"] = compression
        if skiprows is not None:
            read_kwargs["skiprows"] = skiprows
        if dtype is not None:
            read_kwargs["dtype"] = dtype
        if usecols is not None:
            read_kwargs["usecols"] = usecols

        df = _read_csv_any(path, **read_kwargs)
        _clean_name_cols(df)

        if rename:
            df = df.rename(columns=rename)
            if usecols is None:
                keep = {GEO_ID_COL, "NAME", *rename.values()}
                df = df.loc[:, df.columns.intersection(keep)]

        df[_SOURCE_COL] = str(path)
        frames.append(df)

    if not frames:
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True)
    if dedupe_key is not None:
        combined = _dedupe_topic_rows(combined, dedupe_key)
    if tract_rollup is not None:
        combined = _roll_up_to_tracts(combined, tract_rollup)
    return combined.drop(columns=_SOURCE_COL, errors="ignore")


def _merge_on_geo_id(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
    """Outer-merge two frames on GEO_ID (one row per key each), dropping duplicate columns."""
    if left.empty:
        return right.copy()
    if right.empty:
        return left.copy()
    dup = (set(left.columns) & set(right.columns)) - {GEO_ID_COL}
    return left.merge(right.drop(columns=dup), on=GEO_ID_COL, how="outer", validate="1:1")


def _drop_unfriendly_cols(df: pd.DataFrame) -> pd.DataFrame:
    """Remove any column that still looks like a raw Census code."""
    to_drop = [c for c in df.columns if _UNFRIENDLY_COL_RE.match(c)]
    return df.drop(columns=to_drop, errors="ignore")


# ----- Block-level build -----------------------------------------------------


@dataclass(slots=True)
class _BlockInputs:
    pop_files: list[str]
    hh_files: list[str]
    jobs_files: list[str]


def _build_block_df(inp: _BlockInputs) -> pd.DataFrame:
    """Return a block-level DataFrame with population, households, and jobs."""
    pop = _load_and_concat(
        inp.pop_files,
        skiprows=[1],
        rename={"P1_001N": "total_pop"},
        usecols=[GEO_ID_COL, "NAME", "P1_001N"],
    )
    hh = _load_and_concat(
        inp.hh_files,
        skiprows=[1],
        rename={"H9_001N": "total_hh"},
        usecols=[GEO_ID_COL, "H9_001N"],
        dtype={"H9_001N": "Int64"},
    )
    jobs = _load_and_concat(
        inp.jobs_files,
        rename={
            "C000": "tot_empl",
            "CE01": "low_wage",
            "CE02": "mid_wage",
            "CE03": "high_wage",
        },
        usecols=["w_geocode", "C000", "CE01", "CE02", "CE03"],
        # LODES is keyed on the block geocode, not GEO_ID; dedupe on it so several
        # WAC vintages do not repeat a block and fan out in the merge below.
        dedupe_key="w_geocode",
    )
    if not jobs.empty:
        # w_geocode reads as an integer, which drops the leading 0 of state FIPS 01-09.
        jobs[GEO_ID_COL] = "1000000US" + jobs["w_geocode"].astype(str).str.zfill(15)
        jobs = jobs.drop(columns="w_geocode")

    df = _merge_on_geo_id(pop, hh)
    df = _merge_on_geo_id(df, jobs)
    df["tract_id_synth"] = df[GEO_ID_COL].str[9:20]
    df["block_id_synth"] = df[GEO_ID_COL].str[9:24]

    _fill_numeric_only(df)
    return df


# ----- Tract-level derivations -----------------------------------------------


def _derive_income(df: pd.DataFrame) -> pd.DataFrame:
    bands = [
        "sub_10k",
        "10k_15k",
        "15k_20k",
        "20k_25k",
        "25k_30k",
        "30k_35k",
        "35k_40k",
        "40k_45k",
        "45k_50k",
        "50k_60k",
    ]
    df["low_income"] = df[bands].sum(axis=1)
    df["perc_low_income"] = df["low_income"] / df["total_hh"]
    return df.drop(columns="total_hh")


def _derive_ethnicity(df: pd.DataFrame) -> pd.DataFrame:
    # Minority population, Title VI/EJ convention: total minus Not-Hispanic White
    # alone. This necessarily includes Hispanic/Latino residents of any race (a
    # separate P9 branch from the race-alone rows, so no double-count) — summing
    # only the non-white race-alone categories would silently drop them.
    df["minority"] = df["total_pop"] - df["white"]
    df["perc_minority"] = df["minority"] / df["total_pop"]
    return df.drop(columns="total_pop")


def _derive_language(df: pd.DataFrame) -> pd.DataFrame:
    lep_cols = [c for c in df.columns if c.endswith("_engnwell")]
    df[lep_cols] = df[lep_cols].apply(pd.to_numeric, errors="coerce").fillna(0)
    df["all_nwell"] = df[lep_cols].sum(axis=1)
    df["perc_lep"] = (df["all_nwell"] / df["total_lang_pop"]).fillna(0).round(3)
    return df


def _derive_vehicle(df: pd.DataFrame) -> pd.DataFrame:
    # Low-vehicle households from Census table B08201 (Household Size by
    # Vehicles Available). Two definitions are emitted side by side so each
    # consumer can choose the one it wants; neither is suppressed.
    #
    # Standard ("all_lo_veh_hh" / "perc_lo_veh"): every household with 0 or 1
    # vehicle. This is the common transit-equity convention (e.g. FTA Title VI
    # analyses) -- transparent and comparable across agencies -- but it flags a
    # 1-person/1-vehicle household as low-vehicle even though it is fully mobile.
    #
    # Modified ("all_lo_veh_hh_mod" / "perc_lo_veh_mod"): the standard count
    # minus 1-person households that already own a vehicle. The implied model is
    # "a household needs 1 vehicle when it has 1 person and 2 vehicles
    # otherwise" -- i.e. assume at most ~2 drivers (2 adults) per household and
    # treat any additional members as non-drivers (children). This keeps a 3- or
    # 4-person household with 2 vehicles from being counted as constrained.
    # Caveat: it undercounts deficiency in multi-adult households
    # (multigenerational, adult children, shared housing), which skew toward
    # transit-dependent populations. Measuring vehicles against *workers*
    # (ACS B08203 / B08141) would capture the commute constraint directly.
    df["all_lo_veh_hh"] = df[["veh_0_all_hh", "veh_1_all_hh"]].sum(axis=1)
    df["all_lo_veh_hh_mod"] = df["all_lo_veh_hh"] - df["veh_1_hh_1"]
    df["perc_lo_veh"] = (df["all_lo_veh_hh"] / df["all_hhs"]).fillna(0).round(3)
    df["perc_0_veh"] = (df["veh_0_all_hh"] / df["all_hhs"]).fillna(0).round(3)
    df["perc_1_veh"] = (df["veh_1_all_hh"] / df["all_hhs"]).fillna(0).round(3)
    df["perc_veh_1_hh_1"] = (df["veh_1_hh_1"] / df["all_hhs"]).fillna(0).round(3)
    df["perc_lo_veh_mod"] = (df["all_lo_veh_hh_mod"] / df["all_hhs"]).fillna(0).round(3)
    return df


def _derive_age(df: pd.DataFrame) -> pd.DataFrame:
    youth = ["m_15_17", "f_15_17", "m_18_19", "f_18_19", "m_20", "f_20", "m_21", "f_21"]
    elderly = [
        "m_65_66",
        "f_65_66",
        "m_67_69",
        "f_67_69",
        "m_70_74",
        "f_70_74",
        "m_75_79",
        "f_75_79",
        "m_80_84",
        "f_80_84",
        "m_a_85",
        "f_a_85",
    ]
    df["all_youth"] = df[[c for c in youth if c in df]].sum(axis=1)
    df["all_elderly"] = df[[c for c in elderly if c in df]].sum(axis=1)
    if "total_pop" in df.columns:
        df["perc_youth"] = (df["all_youth"] / df["total_pop"]).round(3)
        df["perc_elderly"] = (df["all_elderly"] / df["total_pop"]).round(3)
        df = df.drop(columns="total_pop")
    return df


def _derive_commute(df: pd.DataFrame) -> pd.DataFrame:
    """Derive commuting measures from ACS S0801 (Commuting Characteristics).

    S0801's means-of-transportation rows are *percentages* of workers 16+ (and
    travel time is a mean in minutes), so they can ride along verbatim per tract
    but must never be area-weighted. The additive worker *counts* derived here
    (``workers * pct / 100``) plus person-minutes are what TRACT_COUNT_DISAGG
    splits down to blocks.

    The mean travel time (S0801_C01_046E) is over workers who did NOT work from
    home, so person-minutes are ``(workers - wfh) * mean``. Their denominator,
    ``commute_timed``, holds those same commuters, but only where the tract
    publishes both the mean and the work-from-home share: a suppressed value drops
    the tract from numerator and denominator alike instead of counting as zero
    minutes. A catchment mean travel time is then
    ``sum(commute_person_min) / sum(commute_timed)``.
    """
    perc_cols = ["perc_drove_alone", "perc_carpool", "perc_transit", "perc_wfh"]
    for col in ["commute_workers", "mean_travel_time", *perc_cols]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    workers = df["commute_workers"].fillna(0)
    df["commute_transit"] = workers * df["perc_transit"] / 100.0
    df["commute_drove"] = workers * df["perc_drove_alone"] / 100.0
    df["commute_carpool"] = workers * df["perc_carpool"] / 100.0
    df["commute_wfh"] = workers * df["perc_wfh"] / 100.0
    commuters = (workers - df["commute_wfh"]).clip(lower=0)
    timed = commuters.notna() & df["mean_travel_time"].notna()
    df["commute_timed"] = commuters.where(timed, 0.0)
    df["commute_person_min"] = (commuters * df["mean_travel_time"]).where(timed, 0.0)
    # ``mean_travel_time`` is a non-additive mean: drop it from this block-bound path
    # (build_tract_attributes sums count columns) — it is recoverable downstream as
    # commute_person_min / commute_timed. The flat uscensus_table_build keeps it.
    df = df.drop(columns="mean_travel_time")
    return df


@dataclass(slots=True)
class _TractInputs:
    income_files: list[str]
    ethnicity_files: list[str]
    language_files: list[str]
    vehicle_files: list[str]
    age_files: list[str]
    commute_files: list[str]


def _build_tract_df(inp: _TractInputs) -> pd.DataFrame:
    """Return a tract-level DataFrame of optional socio-economic measures."""
    dfs: list[pd.DataFrame] = []

    if inp.income_files:
        income = _load_and_concat(
            inp.income_files,
            skiprows=[1],
            tract_rollup="sum",
            rename={
                "B19001_001E": "total_hh",
                "B19001_002E": "sub_10k",
                "B19001_003E": "10k_15k",
                "B19001_004E": "15k_20k",
                "B19001_005E": "20k_25k",
                "B19001_006E": "25k_30k",
                "B19001_007E": "30k_35k",
                "B19001_008E": "35k_40k",
                "B19001_009E": "40k_45k",
                "B19001_010E": "45k_50k",
                "B19001_011E": "50k_60k",
                # Retain all finite bands for agency-specific thresholds. The
                # existing low_income field still counts households below $60k.
                "B19001_012E": "60k_75k",
                "B19001_013E": "75k_100k",
                "B19001_014E": "100k_125k",
                "B19001_015E": "125k_150k",
                "B19001_016E": "150k_200k",
            },
        )
        dfs.append(_derive_income(income))

    if inp.ethnicity_files:
        ethnicity = _load_and_concat(
            inp.ethnicity_files,
            skiprows=[1],
            tract_rollup="sum",
            rename={
                "P9_001N": "total_pop",
                "P9_002N": "all_hisp",
                "P9_005N": "white",
                "P9_006N": "black",
                "P9_007N": "native",
                "P9_008N": "asian",
                "P9_009N": "pac_isl",
                "P9_010N": "other",
                "P9_011N": "multi",
            },
        )
        dfs.append(_derive_ethnicity(ethnicity))

    if inp.language_files:
        language = _load_and_concat(
            inp.language_files,
            skiprows=[1],
            tract_rollup="sum",
            rename={
                "C16001_001E": "total_lang_pop",
                "C16001_005E": "spanish_engnwell",
                "C16001_008E": "frenchetc_engnwell",
                "C16001_011E": "germanetc_engnwell",
                "C16001_014E": "slavicetc_engnwell",
                "C16001_017E": "indoeuroetc_engnwell",
                "C16001_020E": "korean_engnwell",
                "C16001_023E": "chineseetc_engnwell",
                "C16001_026E": "vietnamese_engnwell",
                "C16001_029E": "tagalog_engnwell",
                "C16001_032E": "asiapacetc_engnwell",
                "C16001_035E": "arabic_engnwell",
                "C16001_038E": "otheretc_engnwell",
            },
        )
        dfs.append(_derive_language(language))

    if inp.vehicle_files:
        vehicle = _load_and_concat(
            inp.vehicle_files,
            skiprows=[1],
            tract_rollup="sum",
            rename={
                "B08201_001E": "all_hhs",
                "B08201_002E": "veh_0_all_hh",
                "B08201_003E": "veh_1_all_hh",
                "B08201_008E": "veh_0_hh_1",
                "B08201_009E": "veh_1_hh_1",
                "B08201_014E": "veh_0_hh_2",
                "B08201_015E": "veh_1_hh_2",
                "B08201_020E": "veh_0_hh_3",
                "B08201_021E": "veh_1_hh_3",
                "B08201_022E": "veh_2_hh_3",
                "B08201_026E": "veh_0_hh_4p",
                "B08201_027E": "veh_1_hh_4p",
                "B08201_028E": "veh_2_hh_4p",
            },
        )
        dfs.append(_derive_vehicle(vehicle))

    if inp.age_files:
        age = _load_and_concat(
            inp.age_files,
            skiprows=[1],
            tract_rollup="sum",
            rename={
                "B01001_001E": "total_pop",
                "B01001_006E": "m_15_17",
                "B01001_007E": "m_18_19",
                "B01001_008E": "m_20",
                "B01001_009E": "m_21",
                "B01001_020E": "m_65_66",
                "B01001_021E": "m_67_69",
                "B01001_022E": "m_70_74",
                "B01001_023E": "m_75_79",
                "B01001_024E": "m_80_84",
                "B01001_025E": "m_a_85",
                "B01001_030E": "f_15_17",
                "B01001_031E": "f_18_19",
                "B01001_032E": "f_20",
                "B01001_033E": "f_21",
                "B01001_044E": "f_65_66",
                "B01001_045E": "f_67_69",
                "B01001_046E": "f_70_74",
                "B01001_047E": "f_75_79",
                "B01001_048E": "f_80_84",
                "B01001_049E": "f_a_85",
            },
        )
        dfs.append(_derive_age(age))

    if inp.commute_files:
        commute = _load_and_concat(
            inp.commute_files,
            skiprows=[1],
            tract_rollup="reject",
            rename={
                "S0801_C01_001E": "commute_workers",
                "S0801_C01_003E": "perc_drove_alone",
                "S0801_C01_004E": "perc_carpool",
                "S0801_C01_009E": "perc_transit",
                "S0801_C01_013E": "perc_wfh",
                "S0801_C01_046E": "mean_travel_time",
            },
        )
        dfs.append(_derive_commute(commute))

    if not dfs:
        return pd.DataFrame()

    merged = dfs[0]
    for optional in dfs[1:]:
        merged = _merge_on_geo_id(merged, optional)

    _fill_numeric_only(merged)
    merged["tract_id_clean"] = merged[GEO_ID_COL].str[9:]
    return merged


# ----- CSV-stage FIPS helpers ------------------------------------------------


def load_fips_file(path: str | Path) -> list[str]:
    """Read 5-digit county FIPS codes from a text file, one code per line.

    The code is the first word on its line. Anything after it on the same line,
    such as the county name in a line copied from the FCC list at
    https://transition.fcc.gov/oet/info/maps/census/fips/fips.txt, is ignored,
    as are blank lines and anything after ``#``. A code listed twice is kept
    once, in first-seen order.

    Canonical implementation: ``utils/census_helpers.py``.

    Args:
        path: The text file.

    Returns:
        The codes as 5-character strings, in file order.

    Raises:
        ValueError: If the file cannot be read, a line does not start with a
            5-digit code, or the file lists no codes.
    """
    file_path = Path(path).expanduser()
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Could not read the FIPS file '{file_path}': {exc}") from exc
    codes: list[str] = []
    seen: set[str] = set()
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        words = raw.split("#", 1)[0].split()
        if not words:
            continue
        code = words[0]
        if len(code) != 5 or not (code.isascii() and code.isdigit()):
            problems.append(f"line {number}: expected a 5-digit county FIPS code, got {code!r}")
        elif code not in seen:
            seen.add(code)
            codes.append(code)
    if problems:
        raise ValueError(f"Could not read the FIPS file '{file_path}':\n  " + "\n  ".join(problems))
    if not codes:
        raise ValueError(
            f"The FIPS file '{file_path}' lists no codes. Add one 5-digit county code "
            "per line (or uncomment the ones you want), or unset the FIPS file setting "
            "to use the inline FIPS list instead."
        )
    return codes


def resolve_fips_filter(
    inline_codes: Sequence[str] | None, fips_file: str | Path | None
) -> list[str]:
    """Pick the county FIPS codes to filter on: the FIPS file if set, else the inline list.

    Canonical implementation: ``utils/census_helpers.py``.

    Args:
        inline_codes: The inline FIPS list from the CONFIGURATION block. Empty or
            ``None`` keeps every county.
        fips_file: Path to a text file read by ``load_fips_file``, or ``None`` /
            ``""`` to use *inline_codes*.

    Returns:
        The codes to keep; an empty list keeps every county.

    Raises:
        ValueError: If *fips_file* is set and cannot be used (see ``load_fips_file``).
    """
    if fips_file is None or not str(fips_file).strip():
        return list(inline_codes or [])
    codes = load_fips_file(fips_file)
    if inline_codes:
        logging.warning(
            "Both the inline FIPS list and a FIPS file are set; using the FIPS file '%s' "
            "and ignoring the inline list.",
            fips_file,
        )
    logging.info("Loaded %d county FIPS code(s) from '%s'.", len(codes), fips_file)
    return codes


def _ensure_fips_column_df(
    df: pd.DataFrame,
    *,
    dst: str = "FIPS",
    geo_candidates: tuple[str, ...] = ("GEO_ID", "GEO_ID_blk", "GEO_ID_trt"),
    start: int = 9,
    end: int = 14,
) -> None:
    """Create a 5-digit county FIPS column in place from the first GEO_ID."""
    if dst in df.columns:
        return
    source = next((c for c in geo_candidates if c in df.columns), None)
    if source is None:
        raise KeyError(f"No GEO_ID column found among {geo_candidates}")
    df[dst] = df[source].astype(str).str[start:end]


def _apply_fips_filter_df(
    df: pd.DataFrame,
    *,
    fips: Iterable[str] | None = None,
    dst_col: str = "FIPS",
) -> pd.DataFrame:
    """Return a copy filtered to *fips* (or unchanged if *fips* is empty/None)."""
    if not fips:
        return df
    _ensure_fips_column_df(df, dst=dst_col)
    wanted = {str(code).zfill(5) for code in fips}
    return df[df[dst_col].isin(wanted)].copy()


# ----- Tract -> block disaggregation -----------------------------------------


def disaggregate_tract_counts_to_blocks(
    df: pd.DataFrame,
    *,
    tract_key: str = "tract_id_synth",
    field_weights: Mapping[str, tuple[str, str]] = TRACT_COUNT_DISAGG,
    other_counts: Iterable[str] = (),
) -> pd.DataFrame:
    """Split each tract-level count across its blocks in proportion to a block weight.

    After the block<->tract merge, every block in a tract carries that tract's totals
    verbatim. For an additive count (households below an income threshold, minority
    residents, ...) that copy-down over-counts: each block claims the whole tract
    figure. This rewrites each count to the block's share —
    ``tract_total * block_weight / sum(block_weight over the tract)`` — so the parts sum
    back to the tract total and a partial-area clip downstream keeps a proportional
    slice. Tracts whose weight sums to zero receive zero. A warning reports
    the affected tracts and unallocated totals by field for each weight.

    Configured counts (*field_weights*) are written under their output column (the
    source column is dropped when the name changes). Each of *other_counts* is split
    in place, by households when it is in ``HOUSEHOLD_UNIVERSE_COUNTS`` and by
    population otherwise. When the frame has no household column, household counts
    are split by population instead, with a warning. ``perc_*`` ratio columns are
    never touched.

    Args:
        df: The merged block+tract frame, keyed per block, with ``tract_key`` present.
        tract_key: Column grouping blocks by their tract (block GEO_ID's tract slice).
        field_weights: ``{source_count: (weight_column, output_column)}``.
        other_counts: Further tract count columns to split in place.

    Returns:
        ``df`` with each available count column disaggregated (and renamed) in place.
    """
    if tract_key not in df.columns:
        return df
    specs = [(src, weight, out) for src, (weight, out) in field_weights.items()]
    specs += [
        (col, "total_hh" if col in HOUSEHOLD_UNIVERSE_COUNTS else "total_pop", col)
        for col in other_counts
        if col not in field_weights
    ]
    fallback_cols: list[str] = []
    affected_tracts: dict[str, set[str]] = {}
    dropped_totals: dict[str, dict[str, float]] = {}
    for src, weight, out in specs:
        if src not in df.columns:
            continue
        if weight not in df.columns and weight == "total_hh" and "total_pop" in df.columns:
            fallback_cols.append(src)
            weight = "total_pop"
        if weight not in df.columns:
            logging.warning(
                "Cannot split tract count '%s' to blocks: no '%s' weight column; it is left "
                "as a whole-tract figure on every block.",
                src,
                weight,
            )
            continue
        values = pd.to_numeric(df[src], errors="coerce").fillna(0.0)
        weights = pd.to_numeric(df[weight], errors="coerce").fillna(0.0)
        tract_weight = weights.groupby(df[tract_key]).transform("sum")
        lost = (tract_weight == 0) & (values != 0)
        if lost.any():
            # The merge repeated each tract total once per block. Count it only once.
            by_tract = values[lost].groupby(df.loc[lost, tract_key]).first()
            affected_tracts.setdefault(weight, set()).update(by_tract.index.astype(str))
            dropped_totals.setdefault(weight, {})[out] = float(by_tract.sum())
        share = np.where(tract_weight > 0, weights / tract_weight, 0.0)
        df[out] = values * share
        if out != src:
            df = df.drop(columns=src)
    for weight, totals in dropped_totals.items():
        tracts = sorted(affected_tracts[weight])
        logging.warning(
            "Zero block weight (%s) in %d tract(s) [%s]. Unallocated totals by field: %s.",
            weight,
            len(tracts),
            ", ".join(tracts),
            ", ".join(f"{name}={value:.12g}" for name, value in totals.items()),
        )
    if fallback_cols:
        logging.warning(
            "No block household counts (H9) were supplied, so household counts %s were "
            "split across blocks by population instead of households.",
            fallback_cols,
        )
    return df


# ----- Stage 1 public entry point --------------------------------------------


def build_joined_table(
    *,
    pop_files: list[str],
    hh_files: list[str],
    jobs_files: list[str],
    income_files: list[str] | None = None,
    ethnicity_files: list[str] | None = None,
    language_files: list[str] | None = None,
    vehicle_files: list[str] | None = None,
    age_files: list[str] | None = None,
    commute_files: list[str] | None = None,
    county_fips_filter: Iterable[str] | None = None,
    _clean_columns: bool = True,
) -> pd.DataFrame:
    """Return a fully joined block + tract DataFrame with optional FIPS filter.

    Legacy path that assumes *block-level* P1/H9 census tables. ``run()`` now builds the
    block layer with ``build_tract_attributes`` + ``build_block_jobs`` +
    ``build_block_households`` + ``attach_demographics_to_blocks``, which takes block
    population from the TIGER blocks' POP20 and so works with tract-level Census
    downloads. Kept for callers that genuinely have block-level P1/H9 tables. Every tract
    count is split across its blocks by P1 population or H9 households.
    """
    block_df = _build_block_df(_BlockInputs(pop_files, hh_files, jobs_files))
    tract_df = _build_tract_df(
        _TractInputs(
            income_files or [],
            ethnicity_files or [],
            language_files or [],
            vehicle_files or [],
            age_files or [],
            commute_files or [],
        )
    )

    # Filter each frame to the requested counties BEFORE the block<->tract join. Both
    # carry a county FIPS inside their GEO_ID, so each filters on its own key; the
    # temporary column is dropped so it cannot collide under the merge suffixes. This
    # is output-equivalent to filtering after the merge but keeps the one-to-many join
    # (and the disaggregation below) off every out-of-area block in a full-state input.
    if county_fips_filter:
        block_df = _apply_fips_filter_df(block_df, fips=county_fips_filter).drop(
            columns="FIPS", errors="ignore"
        )
        if not tract_df.empty:
            tract_df = _apply_fips_filter_df(tract_df, fips=county_fips_filter).drop(
                columns="FIPS", errors="ignore"
            )

    combined = (
        block_df
        if tract_df.empty
        else block_df.merge(
            tract_df,
            left_on="tract_id_synth",
            right_on="tract_id_clean",
            how="outer",
            suffixes=("_blk", "_trt"),
            validate="m:1",
        )
    )

    if _clean_columns:
        combined = _drop_unfriendly_cols(combined)

    # Re-attach the single 'FIPS' column (the per-frame ones were dropped above). With
    # both inputs already filtered this is a cheap no-op filter, but it keeps one 'FIPS'
    # on the output and drops any tract row the outer merge left unmatched to a block.
    combined = _apply_fips_filter_df(combined, fips=county_fips_filter)
    _fill_numeric_only(combined)
    if {"block_id_synth", "total_pop"} <= set(combined.columns):
        _warn_partial_tract_coverage(
            {
                "INCOME_FILES": income_files or [],
                "ETHNICITY_FILES": ethnicity_files or [],
                "LANGUAGE_FILES": language_files or [],
                "VEHICLE_FILES": vehicle_files or [],
                "AGE_FILES": age_files or [],
            },
            combined.set_index("block_id_synth")["total_pop"],
        )
    combined = disaggregate_tract_counts_to_blocks(
        combined, other_counts=_tract_count_columns(tract_df)
    )
    return combined


def _tract_count_columns(tract_df: pd.DataFrame) -> list[str]:
    """Return the additive count columns of a tract table (numeric, not ``perc_*`` or ids)."""
    ids = {GEO_ID_COL, "tract_id_clean", "tract_fips", "FIPS"}
    return [
        str(c)
        for c in tract_df.columns
        if c not in ids
        and not str(c).startswith("perc_")
        and pd.api.types.is_numeric_dtype(tract_df[c])
    ]


def build_tract_attributes(
    *,
    income_files: list[str] | None = None,
    ethnicity_files: list[str] | None = None,
    language_files: list[str] | None = None,
    vehicle_files: list[str] | None = None,
    age_files: list[str] | None = None,
    commute_files: list[str] | None = None,
    county_fips_filter: Iterable[str] | None = None,
    _clean_columns: bool = True,
) -> pd.DataFrame:
    """Build a tract-keyed table of additive demographic counts.

    The income / ethnicity / language / vehicle / age / commute tables are tract-level.
    A block-group or block download of one is summed to its tract while it is read
    (``_roll_up_to_tracts``), and a tract covered at two levels of the same table
    raises rather than being counted twice. This returns one row per 11-digit tract
    (``tract_fips``) with the additive count columns. Block-level population and
    households are NOT sourced here: ``attach_demographics_to_blocks`` takes population
    from the TIGER blocks' POP20 and households from the block-level H9 table
    (``build_block_households``), falling back to TIGER HOUSING20, so no block-level P1
    table is required. Percent
    (``perc_*``) ratio columns are dropped — they are not additive and would be
    meaningless once summed.
    """
    tract_df = _build_tract_df(
        _TractInputs(
            income_files or [],
            ethnicity_files or [],
            language_files or [],
            vehicle_files or [],
            age_files or [],
            commute_files or [],
        )
    )
    if tract_df.empty:
        return tract_df
    if _clean_columns:
        tract_df = _drop_unfriendly_cols(tract_df)
    tract_df = _apply_fips_filter_df(tract_df, fips=county_fips_filter)
    tract_df["tract_fips"] = tract_df["tract_id_clean"].astype(str)
    count_cols = [
        str(c)
        for c in tract_df.columns
        if c != "tract_fips"
        and not str(c).startswith("perc_")
        and pd.api.types.is_numeric_dtype(tract_df[c])
    ]
    return tract_df[["tract_fips", *count_cols]].sort_values("tract_fips", ignore_index=True)


def build_block_jobs(
    jobs_files: list[str],
    *,
    county_fips_filter: Iterable[str] | None = None,
) -> pd.DataFrame:
    """Build a block-keyed LEHD WAC jobs table, keyed on the 15-digit ``block_fips``.

    LEHD WAC is natively block-level (``w_geocode``), so it stays at the block level and
    joins straight onto the TIGER blocks — no disaggregation needed. Several WAC vintages
    are collapsed to one row per block.
    """
    jobs = _load_and_concat(
        jobs_files,
        rename={"C000": "tot_empl", "CE01": "low_wage", "CE02": "mid_wage", "CE03": "high_wage"},
        usecols=["w_geocode", "C000", "CE01", "CE02", "CE03"],
        dedupe_key="w_geocode",
    )
    if jobs.empty:
        return jobs
    jobs["block_fips"] = jobs["w_geocode"].astype(str).str.zfill(15)
    jobs = jobs.drop(columns="w_geocode")
    if county_fips_filter:
        wanted = {str(code).zfill(5) for code in county_fips_filter}
        jobs = jobs[jobs["block_fips"].str[:5].isin(wanted)].copy()
    _fill_numeric_only(jobs)
    return jobs


def build_block_households(
    hh_files: list[str],
    *,
    county_fips_filter: Iterable[str] | None = None,
) -> pd.DataFrame:
    """Build a block-keyed household table from block-level H9 downloads.

    ``H9_001N`` (2020 DHC table H9, universe: occupied housing units) is the number of
    households in each block — unlike TIGER ``HOUSING20``, which counts every housing
    unit, vacant ones included. Only block rows (``GEO_ID`` prefix ``1000000US``) are
    kept, so a tract-level H9 download yields an empty table and the caller falls back
    to ``HOUSING20``.

    Returns:
        ``block_fips`` (15-digit) and ``households`` columns; empty when no block-level
        H9 rows were supplied.
    """
    hh = _load_and_concat(
        hh_files, skiprows=[1], rename={"H9_001N": "households"}, usecols=[GEO_ID_COL, "H9_001N"]
    )
    if hh.empty:
        return pd.DataFrame(columns=["block_fips", "households"])
    blocks = hh[hh[GEO_ID_COL].astype(str).str.startswith("1000000US")].copy()
    if blocks.empty:
        logging.warning(
            "H9 file(s) %s hold no block-level rows (GEO_ID 1000000US...); households "
            "cannot be taken from them.",
            hh_files,
        )
        return pd.DataFrame(columns=["block_fips", "households"])
    blocks["block_fips"] = blocks[GEO_ID_COL].astype(str).str[-15:]
    blocks["households"] = pd.to_numeric(blocks["households"], errors="coerce")
    if county_fips_filter:
        wanted = {str(code).zfill(5) for code in county_fips_filter}
        blocks = blocks[blocks["block_fips"].str[:5].isin(wanted)]
    return blocks[["block_fips", "households"]].reset_index(drop=True)


# =============================================================================
# STAGE 2: TIGER DISCOVERY & MERGE  (GeoPandas)
# =============================================================================


def discover_tiger_datasets(
    root_dir: str | Path,
    pattern: str = "tl_*_*_*.shp",
    *,
    prefer: str = "shp",  # "shp" → use plain files when both exist, "zip" → reverse
) -> List[str]:
    """Return absolute paths to TIGER shapefiles, plain or zipped.

    Search is recursive. ``pattern`` is applied to both *.shp* and *.zip*
    names. Zipped archives are returned with the ``zip://`` VFS prefix so
    GeoPandas can open them directly.
    """
    root = Path(root_dir).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"{root} is not a valid directory")

    shp_paths = list(root.rglob(pattern))
    zip_glob = re.sub(r"\.shp$", ".zip", pattern, flags=re.IGNORECASE)
    zip_paths = list(root.rglob(zip_glob))

    chosen: "OrderedDict[str, Path]" = OrderedDict()
    for p in sorted(shp_paths + zip_paths):
        stem = p.stem
        ext = p.suffix.lower()
        if stem in chosen:
            keep_zip = prefer == "zip"
            if keep_zip and ext == ".zip":
                chosen[stem] = p
            elif not keep_zip and ext == ".shp":
                chosen[stem] = p
        else:
            chosen[stem] = p

    if not chosen:
        raise FileNotFoundError(f"No datasets matching '{pattern}' were found under {root}")

    logging.info(
        "Discovered %d TIGER dataset(s) (%d plain, %d zipped)",
        len(chosen),
        sum(p.suffix == ".shp" for p in chosen.values()),
        sum(p.suffix == ".zip" for p in chosen.values()),
    )

    return sorted(f"zip://{p}" if p.suffix.lower() == ".zip" else str(p) for p in chosen.values())


def _read_shapefile(path: str) -> GeoDataFrame:
    """Read a single shapefile as a GeoDataFrame and normalize ID columns."""
    logging.info("Reading %s", path)
    gdf = gpd.read_file(path)
    for col in ("STATEFP20", "STATEFP", "COUNTYFP20", "COUNTYFP"):
        if col in gdf.columns:
            gdf[col] = gdf[col].astype(str).str.zfill(2 if "STATE" in col else 3)
    return gdf


def merge_shapefiles(shp_paths: Sequence[str], *, fips_values: Sequence[str] = ()) -> GeoDataFrame:
    """Keep only selected rows from each file before concatenating compatible layers."""
    logging.info("Selected county FIPS: %s", ", ".join(fips_values) or "all supplied counties")
    gdfs: list[GeoDataFrame] = []
    for path in shp_paths:
        layer = _read_shapefile(path)
        if fips_values:
            ensure_fips_column(layer)
            layer = layer.loc[layer["FIPS"].isin(fips_values)].copy()
            logging.info("%s: retained %d blocks before merge", path, len(layer))
            if layer.empty:
                continue
        gdfs.append(layer)
    if not gdfs:
        raise ValueError("No TIGER blocks matched the selected county FIPS codes.")

    crs_set = {str(gdf.crs) for gdf in gdfs}
    if len(crs_set) != 1:
        raise RuntimeError(
            "CRS mismatch between input layers: %s. Re-project first." % ", ".join(crs_set)
        )

    merged = gpd.GeoDataFrame(
        pd.concat(gdfs, ignore_index=True),
        crs=gdfs[0].crs,
        geometry="geometry",
    )
    logging.info("Merged %d input files → %d features", len(shp_paths), len(merged))
    return merged


def ensure_fips_column(
    gdf: GeoDataFrame,
    *,
    fips_col: str = "FIPS",
    state_candidates: tuple[str, ...] = ("STATEFP20", "STATEFP"),
    county_candidates: tuple[str, ...] = ("COUNTYFP20", "COUNTYFP"),
) -> GeoDataFrame:
    """Add a 5-digit county FIPS column to *gdf* if it does not already exist."""
    if fips_col in gdf.columns:
        logging.info("Field %s already present — skipping creation", fips_col)
        return gdf

    state_field = next((c for c in state_candidates if c in gdf.columns), None)
    county_field = next((c for c in county_candidates if c in gdf.columns), None)
    if state_field is None or county_field is None:
        raise KeyError(
            "Required columns not found. Expected one of %s and one of %s."
            % (state_candidates, county_candidates)
        )

    gdf[fips_col] = gdf[state_field].astype(str).str.zfill(2) + gdf[county_field].astype(
        str
    ).str.zfill(3)
    logging.info("Populated new column %s", fips_col)
    return gdf


def filter_by_fips(
    gdf: GeoDataFrame,
    fips_values: Sequence[str],
    *,
    fips_col: str = "FIPS",
) -> GeoDataFrame:
    """Return a view of *gdf* containing only requested FIPS codes."""
    if not fips_values:
        logging.info("FIPS filter empty — exporting full dataset")
        return gdf

    mask = gdf[fips_col].isin(fips_values)
    selected = gdf.loc[mask].copy()
    if selected.empty:
        logging.warning("No features matched the FIPS list — output will be empty")
    else:
        logging.info("Selected %d of %d features", len(selected), len(gdf))
    return selected


# =============================================================================
# STAGE 3: JOIN ATTRIBUTES → GEOMETRY  (GeoPandas)
# =============================================================================


def normalize_attribute_keys(
    df: DataFrame,
    *,
    key: str = RIGHT_KEY,
    derivation_src: str = DERIVATION_SRC,
) -> DataFrame:
    """Ensure *df* has a 15-digit join key column suitable for block geometry.

    The Census 24-char ``GEO_ID`` (e.g. ``1000000US110010001011000``) is
    normalized to its rightmost 15 chars to match TIGER ``GEOID20``.
    """
    if key in df.columns:
        df[key] = df[key].astype(str).str[-15:]
    elif derivation_src in df.columns:
        df[key] = df[derivation_src].astype(str).str[-15:]
    else:
        raise KeyError(f"Neither '{key}' nor '{derivation_src}' found in attribute frame.")
    return df


def join_blocks_to_attributes(
    blocks: GeoDataFrame,
    attrs: DataFrame,
    *,
    left_key: str = LEFT_KEY,
    right_key: str = RIGHT_KEY,
    how: Literal["left", "right", "outer", "inner", "cross"] = "left",
) -> GeoDataFrame:
    """Merge *attrs* onto *blocks* on the specified keys.

    Raises:
        ValueError: If duplicates in either key violate a 1:1 expectation.
    """
    blocks = blocks.copy()
    blocks[left_key] = blocks[left_key].astype(str)

    logging.info("Merging geometry (%d) with table (%d) …", len(blocks), len(attrs))
    merged: GeoDataFrame = blocks.merge(
        attrs,
        left_on=left_key,
        right_on=right_key,
        how=how,
        validate="1:1",
    )
    logging.info("Merged result → %d rows, %d columns", *merged.shape)

    if FORCE_FLOAT:
        _cast_int64_to_float(merged)

    return merged


def attach_demographics_to_blocks(
    blocks: GeoDataFrame,
    tract_attrs: DataFrame,
    block_jobs: DataFrame | None = None,
    *,
    block_households: DataFrame | None = None,
    block_key: str = LEFT_KEY,
    pop_col: str = "POP20",
    hh_col: str = "HOUSING20",
    field_weights: Mapping[str, tuple[str, str]] = TRACT_COUNT_DISAGG,
) -> GeoDataFrame:
    """Attach tract demographics to every block and split them down by block weight.

    The TIGER block layer is the spine. Each block is matched to its tract
    (``GEOID20[:11]``) and receives that tract's additive counts, which are then
    apportioned to the block in proportion to its share of the tract's population
    (person counts) or households (household counts). ``total_pop`` is TIGER ``POP20``.
    ``total_hh`` is the block's households (occupied units) from *block_households*
    (block-level H9); blocks it does not cover — or every block, when no H9 table was
    supplied — fall back to TIGER ``HOUSING20`` with a warning. ``HOUSING20`` counts all
    housing units, vacant ones included, so it overstates households wherever units are
    vacant. LEHD jobs, natively block-level, are joined on the block id.

    Args:
        blocks: TIGER block geometry, carrying ``block_key`` plus ``pop_col``/``hh_col``.
        tract_attrs: One row per ``tract_fips`` with the additive count columns.
        block_jobs: Optional block-keyed LEHD jobs (``block_fips`` + job columns).
        block_households: Optional block-keyed households (``block_fips`` +
            ``households``), from :func:`build_block_households`.
        block_key: 15-digit block id column on ``blocks`` (``GEOID20``).
        pop_col: Block population column (``POP20``) used as ``total_pop`` and person weight.
        hh_col: Block housing-unit column (``HOUSING20``), the household fallback.
        field_weights: ``{count: (weight_column, output_column)}`` for the split.

    Returns:
        ``blocks`` with ``total_pop``/``total_hh``, the disaggregated counts, and jobs.
    """
    merged = blocks.copy()
    merged[block_key] = merged[block_key].astype(str)
    merged["tract_fips"] = merged[block_key].str[:11]

    logging.info(
        "Attaching demographics: %d block(s), %d tract row(s), %d job row(s).",
        len(merged),
        0 if tract_attrs is None else len(tract_attrs),
        0 if block_jobs is None else len(block_jobs),
    )

    tract_counts: list[str] = []
    if tract_attrs is not None and not tract_attrs.empty:
        merged = merged.merge(tract_attrs, on="tract_fips", how="left", validate="m:1")
        tract_counts = [str(c) for c in tract_attrs.columns if c != "tract_fips"]

    # Block population and households double as the weights that split each tract
    # count back down to its blocks.
    def _block_column(src_col: str, out_col: str) -> pd.Series:
        if src_col in merged.columns:
            return pd.to_numeric(merged[src_col], errors="coerce").fillna(0.0)
        logging.warning("TIGER blocks lack '%s'; '%s' falls back to 0.", src_col, out_col)
        return pd.Series(0.0, index=merged.index)

    merged["total_pop"] = _block_column(pop_col, "total_pop")
    housing_units = _block_column(hh_col, "total_hh")
    if block_households is not None and not block_households.empty:
        households = merged[block_key].map(block_households.set_index("block_fips")["households"])
        uncovered = int(households.isna().sum())
        if uncovered:
            logging.warning(
                "%d of %d block(s) have no H9 household count; their total_hh falls back to "
                "TIGER %s, which counts ALL housing units, vacant ones included.",
                uncovered,
                len(merged),
                hh_col,
            )
        merged["total_hh"] = households.fillna(housing_units)
        merged["hh_source"] = np.where(households.isna(), "HOUSING20", "H9")
    else:
        logging.warning(
            "No block-level H9 table was supplied, so total_hh is TIGER %s: ALL housing "
            "units, vacant ones included. It overstates households wherever units are "
            "vacant, and household counts are split across blocks by housing units. Add the "
            "block-level 2020 DHC H9 download to use households (occupied units).",
            hh_col,
        )
        merged["total_hh"] = housing_units
        merged["hh_source"] = "HOUSING20"

    if block_jobs is not None and not block_jobs.empty:
        merged = merged.merge(
            block_jobs, left_on=block_key, right_on="block_fips", how="left", validate="m:1"
        ).drop(columns="block_fips", errors="ignore")

    _fill_numeric_only(merged)
    merged = disaggregate_tract_counts_to_blocks(
        merged, tract_key="tract_fips", field_weights=field_weights, other_counts=tract_counts
    )
    if FORCE_FLOAT:
        _cast_int64_to_float(merged)
    return merged


# =============================================================================
# SUPPLEMENTAL JOB SITES (optional LODES patch)
# =============================================================================


# Canonical version lives in utils/shapefile_helpers.py.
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


SUPPLEMENTAL_WAGE_COLS: Final[dict[str, str]] = {
    "low": "low_wage",
    "mid": "mid_wage",
    "high": "high_wage",
    "unknown": "unk_wage",
}
_WAGE_BANDS = ("low_wage", "mid_wage", "high_wage")


def load_supplemental_jobs(path: str | Path) -> GeoDataFrame:
    """Read one employment estimate per site and validate it before allocating jobs."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        sites = pd.read_csv(path)
    elif suffix in {".shp", ".zip"}:
        sites = load_shapefile(str(path))
    elif suffix in {".geojson", ".json"}:
        sites = gpd.read_file(path)
    else:
        raise ValueError(f"Use CSV, shapefile (.shp or .zip) or GeoJSON for '{path}'.")

    sites.columns = [str(c).strip().lower() for c in sites.columns]
    if not sites.columns.is_unique:
        raise ValueError(f"Remove duplicate field names from '{path}'.")
    required = ("jobs", "lon", "lat") if suffix == ".csv" else ("jobs",)
    missing = [c for c in required if c not in sites.columns]
    if missing:
        raise ValueError(f"Supplemental jobs '{path}' is missing column(s): {missing}")
    if sites.empty:
        raise ValueError(f"No job sites in '{path}'. Supply sites or clear the setting.")
    has_name = "name" in sites
    if not has_name:
        sites["name"] = [f"record {i + 1}" for i in range(len(sites))]
    for col in required:
        sites[col] = pd.to_numeric(sites[col], errors="coerce")
    bad = ~np.isfinite(sites["jobs"]) | (sites["jobs"] <= 0)
    if bad.any():
        raise ValueError(
            f"Fix invalid or non-positive jobs in '{path}' for {sites.loc[bad, 'name'].tolist()}."
        )
    if suffix == ".csv":
        bad = ~sites["lon"].between(-180, 180) | ~sites["lat"].between(-90, 90)
        if bad.any():
            raise ValueError(
                f"Check WGS 84 lon/lat in '{path}' for {sites.loc[bad, 'name'].tolist()}."
            )
        sites = gpd.GeoDataFrame(
            sites, geometry=gpd.points_from_xy(sites["lon"], sites["lat"]), crs="EPSG:4326"
        )
    if not isinstance(sites, GeoDataFrame) or sites.crs is None:
        raise ValueError(f"Define the site CRS for '{path}' (include the .prj file).")
    geom = sites.geometry
    bad = (
        ~geom.geom_type.isin(["Point", "Polygon", "MultiPolygon"]) | geom.is_empty | ~geom.is_valid
    )
    if bad.any():
        raise ValueError(
            f"Supply valid points or polygons in '{path}' for {sites.loc[bad, 'name'].tolist()}."
        )

    keys = ["name", "geometry"] if has_name else ["geometry"]
    repeated = sites.duplicated(keys, keep=False)
    if repeated.any():
        raise ValueError(
            f"Repeated sites in '{path}': {sites.loc[repeated, 'name'].tolist()}. "
            "Use one estimate per site or distinguish co-located employers by name."
        )
    if "wage_class" not in sites:
        sites["wage_class"] = "unknown"
    sites["wage_class"] = sites["wage_class"].fillna("unknown").astype(str).str.strip().str.lower()
    bad = ~sites["wage_class"].isin(SUPPLEMENTAL_WAGE_COLS)
    if bad.any():
        raise ValueError(
            f"Invalid wage_class in '{path}' for {sites.loc[bad, 'name'].tolist()}. "
            f"Use one of {sorted(SUPPLEMENTAL_WAGE_COLS)}."
        )
    bands = [col for col in _WAGE_BANDS if col in sites]
    for col in bands:
        values = pd.to_numeric(sites[col], errors="coerce")
        bad = sites[col].notna() & (~np.isfinite(values) | (values < 0))
        if bad.any():
            raise ValueError(
                f"Fix invalid {col} in '{path}' for {sites.loc[bad, 'name'].tolist()}."
            )
        sites[col] = values
    if bands:
        bad = (sites[bands].sum(axis=1) > sites["jobs"]) | (
            sites[bands].notna().any(axis=1) & sites["wage_class"].ne("unknown")
        )
        if bad.any():
            raise ValueError(
                f"Check wage bands in '{path}' for {sites.loc[bad, 'name'].tolist()}. "
                "Their sum cannot exceed jobs. Use either bands or a wage_class."
            )
    logging.info("Loaded %d sites with %g jobs from '%s'.", len(sites), sites["jobs"].sum(), path)
    return sites


def _site_weights(blocks: GeoDataFrame, geometry: Any, name: str) -> pd.Series:
    """Return block weights for a single site, rejecting gaps and ambiguous coverage."""
    candidates = blocks.sindex.query(geometry, predicate="intersects")
    if not len(candidates):
        raise ValueError(
            f"Site '{name}' falls outside every block polygon. Check CRS and county FIPS."
        )
    if geometry.geom_type == "Point":
        if len(candidates) != 1 or not geometry.within(blocks.geometry.iloc[candidates[0]]):
            raise ValueError(
                f"Move point '{name}' inside one block. Check boundaries and overlaps."
            )
        return pd.Series([1.0], index=candidates)

    # Clip in the original block CRS so reprojecting long edges does not introduce gaps.
    pieces = blocks.geometry.iloc[candidates].intersection(geometry)
    pieces = pieces[pieces.geom_type.isin(["Polygon", "MultiPolygon", "GeometryCollection"])]
    # Check coverage in native coordinates. Only the proportions use physical area.
    covered = pieces.union_all()
    if geometry.difference(covered).area > geometry.area * 1e-8:
        raise ValueError(f"Site '{name}' extends outside the selected blocks. Check county FIPS.")
    areas = pieces.to_crs("EPSG:6933").area
    # A reprojection can turn a shared edge into a numerical sliver. Never
    # replace a neighboring block's entire workforce on that basis.
    areas = areas[areas > areas.sum() * 1e-10]
    if areas.empty or not np.isfinite(areas.sum()):
        raise ValueError(f"Check the geometry and CRS of site '{name}'. No usable area.")
    if sum(piece.area for piece in pieces) - covered.area > geometry.area * 1e-8:
        raise ValueError(f"Overlapping blocks at site '{name}'. Remove duplicate coverage.")
    return areas / areas.sum()


def apply_supplemental_jobs(
    joined: GeoDataFrame, sites: pd.DataFrame, *, mode: str = "add"
) -> GeoDataFrame:
    """Combine all supplied sites per block before adding to or replacing its LODES counts."""
    if mode not in {"add", "override"}:
        raise ValueError("Use 'add' or 'override' for SUPPLEMENTAL_JOBS_MODE.")
    if sites.empty:
        return joined
    if joined.crs is None:
        raise ValueError("Define the TIGER block CRS before assigning supplemental jobs.")
    if not isinstance(sites, GeoDataFrame):
        # Existing callers may pass an in-memory lon/lat table.
        sites = gpd.GeoDataFrame(
            sites, geometry=gpd.points_from_xy(sites["lon"], sites["lat"]), crs="EPSG:4326"
        )
    sites = sites.to_crs(joined.crs)
    blocks = joined.reset_index(drop=True)
    columns = ["tot_empl", *SUPPLEMENTAL_WAGE_COLS.values()]
    for col in columns:
        if col not in blocks:
            blocks[col] = 0.0
        else:
            blocks[col] = pd.to_numeric(blocks[col], errors="raise").fillna(0).astype(float)

    contributions = []
    for site in sites.to_dict("records"):
        weights = _site_weights(blocks, site["geometry"], str(site["name"]))
        counts = {"tot_empl": float(site["jobs"])}
        for col in _WAGE_BANDS:
            value = site.get(col)
            counts[col] = float(value) if pd.notna(value) else 0.0
        balance = counts["tot_empl"] - sum(counts[c] for c in _WAGE_BANDS)
        counts["unk_wage"] = 0.0
        counts[SUPPLEMENTAL_WAGE_COLS[site.get("wage_class", "unknown")]] += balance
        contributions.append(pd.DataFrame({col: weights * n for col, n in counts.items()}))
        logging.info(
            "Site '%s' assigns %g jobs to %d block(s).", site["name"], site["jobs"], len(weights)
        )

    totals = pd.concat(contributions).groupby(level=0).sum()
    existing = blocks.loc[totals.index, columns]
    if existing["tot_empl"].gt(0).any():
        logging.warning(
            "Affected blocks already contain %g jobs. Mode '%s'. Check for double counting "
            "in add mode or unrelated employers in override mode.",
            existing["tot_empl"].sum(),
            mode,
        )
    blocks.loc[totals.index, columns] = existing + totals if mode == "add" else totals
    blocks.index = joined.index
    return blocks


# Canonical version lives in utils/run_log.py.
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


def _write_jobs_log(
    output: Path, sites_path: Path, mode: str, before: pd.Series, blocks: GeoDataFrame
) -> None:
    """Record the selected site file and the before and after totals for changed blocks."""
    source = Path(__file__).resolve() if "__file__" in globals() else None
    config = extract_config_block(source) if source else "(interactive session)"
    changes = pd.DataFrame(
        {LEFT_KEY: blocks[LEFT_KEY], "before": before, "after": blocks["tot_empl"]}
    )
    changes = changes[changes["before"] != changes["after"]]
    output.with_name(f"{output.stem}_runlog.txt").write_text(
        f"Run timestamp: {datetime.now().isoformat(timespec='seconds')}\n"
        f"Source script: {source or '<interactive>'}\n"
        f"Supplemental jobs: {sites_path}\nMode: {mode}\n"
        f"Changed job totals (before output rounding)\n{changes.to_csv(index=False)}"
        f"\nCONFIGURATION (verbatim from source)\n{config}\n",
        encoding="utf-8",
    )


# =============================================================================
# SHARED OUTPUT HELPERS
# =============================================================================


def _cast_int64_to_float(gdf: GeoDataFrame) -> None:
    """Convert nullable Int64 columns to float64 in place for shapefile safety.

    Shapefile drivers cannot store pandas' nullable integer extension type.
    """
    int_cols: list[str] = [
        str(col) for col, dtype in gdf.dtypes.items() if pd.api.types.is_integer_dtype(dtype)
    ]
    if int_cols:
        logging.debug("Casting %d Int64 column(s) → float64: %s", len(int_cols), int_cols)
        gdf[int_cols] = gdf[int_cols].astype("float64")


def _truncate_field_names(gdf: GeoDataFrame, max_len: int = MAX_FIELD_LEN) -> GeoDataFrame:
    """Truncate attribute names to fit the Shapefile 10-char DBF limit.

    When a truncated name collides with one already used, a numeric suffix
    is appended to make it unique. Returns the (possibly renamed) GeoDataFrame.
    """
    renames: dict[str, str] = {}
    seen: set[str] = set()
    geom_name = gdf.geometry.name

    for col in list(gdf.columns):
        if col == geom_name:
            continue
        new = col[:max_len]
        counter = 1
        while new in seen:
            new = f"{col[: max_len - len(str(counter))]}{counter}"
            counter += 1
        if new != col:
            renames[col] = new
        seen.add(new)

    if renames:
        logging.warning(
            "Truncated %d column name(s) to %d chars: %s",
            len(renames),
            max_len,
            renames,
        )
        gdf = gdf.rename(columns=renames)
    return gdf


def _shp_schema(gdf: GeoDataFrame) -> dict:
    """Build a fiona write schema capping float fields to 1 decimal place.

    Fiona defaults to float:24.15 for float64, producing 15 trailing zeros for
    integer-valued fields and excessive precision for estimates. Using float:24.1
    limits all float columns to 1 decimal place in the DBF output.
    """
    geom_type = gdf.geom_type.mode().iloc[0] if not gdf.empty else "Unknown"
    props: dict[str, str] = {}
    for col, dtype in gdf.drop(columns=gdf.geometry.name).dtypes.items():
        col_str = str(col)
        if pd.api.types.is_float_dtype(dtype):
            props[col_str] = "float:24.1"
        elif pd.api.types.is_integer_dtype(dtype):
            props[col_str] = "int:18"
        elif pd.api.types.is_bool_dtype(dtype):
            props[col_str] = "int:1"
        else:
            # An object column that is entirely NaN (e.g. a tract attribute that
            # matched no block in a left join) yields a NaN max length -- and in
            # pandas 3.x ``astype(str)`` keeps NaN rather than writing "nan", so this
            # is common. Fall back to width 1 instead of ``int(NaN)``, which raises.
            width = 1
            if not gdf.empty:
                str_len = gdf[col].astype(str).str.len().max()
                if pd.notna(str_len):
                    width = int(str_len)
            props[col_str] = f"str:{max(width, 1)}"
    return {"geometry": geom_type, "properties": props}


def write_geo(gdf: GeoDataFrame, out_path: str) -> None:
    """Write *gdf* to disk, creating parent dirs if needed.

    Shapefile outputs have field names truncated to 10 chars and the implicit
    pandas index suppressed; other drivers are inferred from the extension.
    Float columns in shapefiles are written with 1 decimal place when fiona is
    available (see ``_write_shapefile``).
    """
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    logging.info("Writing %d features → %s", len(gdf), path.resolve())
    if out_path.lower().endswith(".shp"):
        gdf = _truncate_field_names(gdf)
        _write_shapefile(gdf, out_path)
    else:
        gdf.to_file(out_path, index=False)


def _write_shapefile(gdf: GeoDataFrame, out_path: str) -> None:
    """Write *gdf* as an ESRI Shapefile, preferring fiona's float-precision schema.

    The fiona engine accepts a per-field ``schema`` (``_shp_schema``) that caps float
    columns to one decimal place in the DBF. fiona is awkward to install on newer
    Python versions (it needs a matching GDAL build and often lacks wheels), so when it
    is not importable we fall back to GeoPandas' default engine (pyogrio). The fallback
    drops only the cosmetic 1-decimal cap — geometry and attribute values are identical,
    and pyogrio is what GeoPandas already uses to read the inputs here.
    """
    try:
        import fiona  # noqa: F401  (presence check only)
    except ImportError:
        logging.info(
            "fiona is not installed; writing the Shapefile with GeoPandas' default "
            "engine (pyogrio), without the cosmetic 1-decimal float cap."
        )
        gdf.to_file(Path(out_path), driver="ESRI Shapefile", index=False)
        return
    gdf.to_file(
        out_path, driver="ESRI Shapefile", schema=_shp_schema(gdf), engine="fiona", index=False
    )


def write_csv(df: DataFrame, out_path: str) -> None:
    """Write *df* to disk as CSV, creating parent dirs if needed."""
    p = Path(out_path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(p, index=False)
    logging.info("CSV written → %s (rows=%d, cols=%d)", p, *df.shape)


# =============================================================================
# MAIN
# =============================================================================


def _is_blank(p: str | None) -> bool:
    """Treat None and empty/whitespace-only strings as 'skip this output'."""
    return p is None or not str(p).strip()


def _skip_placeholder_output(path: str | None, placeholder: str, flag: str) -> str | None:
    """Treat an optional output left at its template placeholder as 'skip'.

    The two intermediate artifacts are optional, so leaving their path un-edited
    must not abort the whole run -- only the required input/output paths do that.
    This is the case when a caller passes
    ``--input-csv-dir``/``--input-shp-dir``/``--output`` but not the
    intermediates, so they fall back to the placeholder constants.

    Args:
        path: The configured (or defaulted) intermediate output path.
        placeholder: The template placeholder value for this output.
        flag: The CLI flag name, used only in the warning message.

    Returns:
        ``""`` (skip this artifact) when ``path`` is still the placeholder,
        otherwise ``path`` unchanged.
    """
    if path is not None and str(path) == placeholder:
        logging.warning(
            "%s left at its placeholder; skipping that optional artifact. "
            "Pass a real path to write it, or '' to silence this warning.",
            flag,
        )
        return ""
    return path


def _check_placeholders(
    input_csv_dir: str | Path | None = None,
    input_shp_dir: str | Path | None = None,
    final_joined_features: str | None = None,
    intermediate_combined_csv: str | None | _Unset = _UNSET,
    intermediate_merged_shp: str | None | _Unset = _UNSET,
) -> bool:
    """Warn about un-edited placeholder paths. Return True if any are still set.

    Unset args fall back to the module-level CONFIGURATION constants at call
    time, so a plain ``_check_placeholders()`` (and monkeypatching those
    constants) behaves as before, while ``run()`` can pass resolved CLI values.
    The two intermediate paths use a sentinel because ``None``/``""`` are valid
    explicit values (they mean "skip writing that artifact").
    """
    input_csv_dir = INPUT_CSV_DIR if input_csv_dir is None else input_csv_dir
    input_shp_dir = INPUT_SHP_DIR if input_shp_dir is None else input_shp_dir
    final_joined_features = (
        FINAL_JOINED_FEATURES if final_joined_features is None else final_joined_features
    )
    if intermediate_combined_csv is _UNSET:
        intermediate_combined_csv = INTERMEDIATE_COMBINED_CSV
    if intermediate_merged_shp is _UNSET:
        intermediate_merged_shp = INTERMEDIATE_MERGED_SHP

    found = False
    if str(input_csv_dir) == _DEFAULT_INPUT_CSV_DIR:
        logging.warning(
            "INPUT_CSV_DIR is still the placeholder value — update it or pass "
            "--input-csv-dir before running."
        )
        found = True
    if str(input_shp_dir) == _DEFAULT_INPUT_SHP_DIR:
        logging.warning(
            "INPUT_SHP_DIR is still the placeholder value — update it or pass "
            "--input-shp-dir before running."
        )
        found = True
    if final_joined_features == _DEFAULT_FINAL_JOINED_FEATURES:
        logging.warning(
            "FINAL_JOINED_FEATURES is still the placeholder value — update it or pass "
            "--output before running."
        )
        found = True
    # The two intermediate paths are optional — only flag them if non-empty AND still the default
    if (
        not _is_blank(intermediate_combined_csv)
        and intermediate_combined_csv == _DEFAULT_INTERMEDIATE_COMBINED_CSV
    ):
        logging.warning(
            "INTERMEDIATE_COMBINED_CSV is still the placeholder value — "
            "update it, or set it to '' to skip writing it."
        )
        found = True
    if (
        not _is_blank(intermediate_merged_shp)
        and intermediate_merged_shp == _DEFAULT_INTERMEDIATE_MERGED_SHP
    ):
        logging.warning(
            "INTERMEDIATE_MERGED_SHP is still the placeholder value — "
            "update it, or set it to '' to skip writing it."
        )
        found = True
    return found


def run(
    input_csv_dir: str | Path | None = None,
    input_shp_dir: str | Path | None = None,
    final_joined_features: str | None = None,
    tiger_input_glob: str | None = None,
    fips_to_filter: Sequence[str] | None = None,
    intermediate_combined_csv: str | None = None,
    intermediate_merged_shp: str | None = None,
    supplemental_jobs_csv: str | Path | None = None,
    fips_file: str | Path | None = None,
    supplemental_jobs_mode: str | None = None,
) -> int:
    """Run the full three-stage pipeline.

    Unset args fall back to the CONFIGURATION block at the top of this file, so
    ``m.INPUT_CSV_DIR = ...; m.run()`` works after a plain import. Pass an empty
    string for an intermediate path to skip writing that artifact, and for
    *fips_file* to use *fips_to_filter* when ``FIPS_FILE`` is set.
    The existing *supplemental_jobs_csv* argument also accepts a shapefile,
    zipped shapefile or GeoJSON. A configured site file must exist.

    Returns:
        Return 0 on success, 2 for configuration errors or 1 for a site
        processing error. Other pipeline failures raise ``SystemExit(1)``.
    """
    input_csv_dir = INPUT_CSV_DIR if input_csv_dir is None else input_csv_dir
    input_shp_dir = INPUT_SHP_DIR if input_shp_dir is None else input_shp_dir
    final_joined_features = (
        FINAL_JOINED_FEATURES if final_joined_features is None else final_joined_features
    )
    tiger_input_glob = TIGER_INPUT_GLOB if tiger_input_glob is None else tiger_input_glob
    fips_to_filter = list(FIPS_TO_FILTER if fips_to_filter is None else fips_to_filter)
    fips_file = FIPS_FILE if fips_file is None else fips_file
    intermediate_combined_csv = (
        INTERMEDIATE_COMBINED_CSV
        if intermediate_combined_csv is None
        else intermediate_combined_csv
    )
    intermediate_merged_shp = (
        INTERMEDIATE_MERGED_SHP if intermediate_merged_shp is None else intermediate_merged_shp
    )
    supplemental_jobs_csv = (
        (SUPPLEMENTAL_JOBS_PATH or SUPPLEMENTAL_JOBS_CSV)
        if supplemental_jobs_csv is None
        else supplemental_jobs_csv
    )

    # Optional intermediates left at their placeholder mean "don't write them",
    # not "abort": coerce to blank so a run wired with only --output proceeds
    # instead of bailing with "No processing".
    intermediate_combined_csv = _skip_placeholder_output(
        intermediate_combined_csv, _DEFAULT_INTERMEDIATE_COMBINED_CSV, "--intermediate-csv"
    )
    intermediate_merged_shp = _skip_placeholder_output(
        intermediate_merged_shp, _DEFAULT_INTERMEDIATE_MERGED_SHP, "--intermediate-shp"
    )

    if _check_placeholders(
        input_csv_dir,
        input_shp_dir,
        final_joined_features,
        intermediate_combined_csv,
        intermediate_merged_shp,
    ):
        logging.info("No processing performed. Update the configuration paths and re-run.")
        return 2

    try:
        fips_to_filter = resolve_fips_filter(fips_to_filter, fips_file)
    except ValueError as exc:
        logging.error("%s", exc)
        return 2

    supp_path = None
    mode = SUPPLEMENTAL_JOBS_MODE if supplemental_jobs_mode is None else supplemental_jobs_mode
    if supplemental_jobs_csv is not None and not _is_blank(str(supplemental_jobs_csv)):
        supp_path = Path(supplemental_jobs_csv)
        if not supp_path.is_file():
            logging.error("Check the supplemental jobs path or clear it to disable: %s", supp_path)
            return 2
        outputs = (final_joined_features, intermediate_combined_csv, intermediate_merged_shp)
        if any(path and Path(path).resolve() == supp_path.resolve() for path in outputs):
            logging.error("Choose an output separate from the supplemental input: %s", supp_path)
            return 2
        try:
            sites = load_supplemental_jobs(supp_path)
        except (ValueError, OSError) as exc:
            logging.error("Cannot read supplemental jobs from '%s': %s", supp_path, exc)
            return 1

    try:
        # -------- Stage 1: CSV merge --------
        logging.info("Stage 1/3: discovering & merging Census CSVs under %s", input_csv_dir)
        discovered = discover_census_files(input_csv_dir)
        if discovered["POP_FILES"]:
            logging.info(
                "Block population is taken from the TIGER blocks' POP20; the P1 table(s) "
                "found are not required and are ignored."
            )
        block_households = build_block_households(
            discovered["HH_FILES"], county_fips_filter=fips_to_filter
        )
        tract_attrs = build_tract_attributes(
            income_files=discovered["INCOME_FILES"],
            ethnicity_files=discovered["ETHNICITY_FILES"],
            language_files=discovered["LANGUAGE_FILES"],
            vehicle_files=discovered["VEHICLE_FILES"],
            age_files=discovered["AGE_FILES"],
            commute_files=discovered["COMMUTE_FILES"],
            county_fips_filter=fips_to_filter,
        )
        block_jobs = build_block_jobs(discovered["JOBS_FILES"], county_fips_filter=fips_to_filter)
        logging.info(
            "Stage 1 produced %d tract attribute row(s) and %d block-job row(s).",
            len(tract_attrs),
            len(block_jobs),
        )

        if not _is_blank(intermediate_combined_csv):
            write_csv(tract_attrs, intermediate_combined_csv)

        # -------- Stage 2: TIGER merge + FIPS filter --------
        logging.info("Stage 2/3: discovering & merging TIGER shapefiles under %s", input_shp_dir)
        shp_paths = discover_tiger_datasets(input_shp_dir, tiger_input_glob, prefer="shp")
        blocks_gdf = merge_shapefiles(shp_paths, fips_values=fips_to_filter)
        ensure_fips_column(blocks_gdf)

        if not _is_blank(intermediate_merged_shp):
            write_geo(blocks_gdf, intermediate_merged_shp)

        # -------- Stage 3: attach demographics onto geometry --------
        logging.info("Stage 3/3: attaching demographics onto block geometry")
        if "POP20" in blocks_gdf.columns:
            _warn_partial_tract_coverage(
                {
                    topic: discovered[topic]
                    for topic in (
                        "INCOME_FILES",
                        "ETHNICITY_FILES",
                        "LANGUAGE_FILES",
                        "VEHICLE_FILES",
                        "AGE_FILES",
                    )
                },
                blocks_gdf.set_index(LEFT_KEY)["POP20"],
            )
        joined = attach_demographics_to_blocks(
            blocks_gdf, tract_attrs, block_jobs, block_households=block_households
        )

        if supp_path is not None:
            before = (
                joined["tot_empl"].fillna(0)
                if "tot_empl" in joined
                else pd.Series(0.0, index=joined.index)
            )
            try:
                joined = apply_supplemental_jobs(joined, sites, mode=mode)
            except (ValueError, OSError) as exc:
                logging.error("Cannot apply supplemental jobs from '%s': %s", supp_path, exc)
                return 1

        write_geo(joined, final_joined_features)
        if supp_path is not None:
            try:
                _write_jobs_log(Path(final_joined_features), supp_path, mode, before, joined)
            except (ValueError, OSError) as exc:
                logging.error("Cannot write supplemental jobs run log: %s", exc)
                if REQUIRE_RUN_LOG:
                    return 1

        logging.info("Pipeline completed successfully.")
    except Exception:  # noqa: BLE001
        logging.exception("Pipeline failed")
        sys.exit(1)
    return 0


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
            "Merge Census CSVs and TIGER shapefiles and join them into a single "
            "block-level layer. Defaults come from the CONFIGURATION block at the "
            "top of this file; the CSV topic signatures and join keys stay in the "
            "config block."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--input-csv-dir", default=INPUT_CSV_DIR, help="Root folder of Census CSV downloads."
    )
    parser.add_argument(
        "--input-shp-dir", default=INPUT_SHP_DIR, help="Root folder of TIGER/Line shapefiles."
    )
    parser.add_argument(
        "--tiger-glob",
        default=TIGER_INPUT_GLOB,
        help="Glob matched against TIGER shapefile basenames.",
    )
    parser.add_argument(
        "--fips",
        nargs="*",
        default=FIPS_TO_FILTER,
        metavar="FIPS",
        help="5-digit county FIPS codes to keep (empty = all).",
    )
    parser.add_argument(
        "--fips-file",
        default=FIPS_FILE,
        help=(
            "Text file of county FIPS codes, one per line, used instead of --fips "
            "(see planning_settings_example/county_fips.txt)."
        ),
    )
    parser.add_argument(
        "--output",
        default=FINAL_JOINED_FEATURES,
        help="Final joined geometry + attributes output path.",
    )
    parser.add_argument(
        "--intermediate-csv",
        default=INTERMEDIATE_COMBINED_CSV,
        help="Stage 1 combined CSV path (empty string to skip).",
    )
    parser.add_argument(
        "--intermediate-shp",
        default=INTERMEDIATE_MERGED_SHP,
        help="Stage 2 merged geometry path (empty string to skip).",
    )
    parser.add_argument(
        "--supplemental-jobs",
        default=SUPPLEMENTAL_JOBS_PATH or SUPPLEMENTAL_JOBS_CSV,
        help="CSV (lon, lat), GeoJSON or shapefile (.shp/.zip) of sites with jobs.",
    )
    parser.add_argument(
        "--supplemental-jobs-mode",
        choices=("add", "override"),
        default=SUPPLEMENTAL_JOBS_MODE,
        help="Add missing jobs or replace all jobs and wage bands in affected blocks.",
    )
    parser.add_argument(
        "--log-level",
        default=logging.getLevelName(LOG_LEVEL),
        help="DEBUG / INFO / WARNING / ERROR.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point. Defaults fall back to the CONFIGURATION block.

    Parsing is strict (an unknown flag aborts); inside a Jupyter/IPython kernel
    ``notebook_safe_argv`` swaps the kernel's injected argv for an empty list
    so the CONFIGURATION block stays in charge.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders or the FIPS file cannot
        be used.
    """
    args = parse_args(notebook_safe_argv(argv))
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), LOG_LEVEL),
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return run(
        input_csv_dir=args.input_csv_dir,
        input_shp_dir=args.input_shp_dir,
        final_joined_features=args.output,
        tiger_input_glob=args.tiger_glob,
        fips_to_filter=args.fips,
        intermediate_combined_csv=args.intermediate_csv,
        intermediate_merged_shp=args.intermediate_shp,
        supplemental_jobs_csv=args.supplemental_jobs,
        supplemental_jobs_mode=args.supplemental_jobs_mode,
        fips_file=args.fips_file,
    )


if __name__ == "__main__":
    raise SystemExit(main())
