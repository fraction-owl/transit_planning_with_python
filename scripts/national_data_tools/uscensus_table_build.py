"""Join Census block- and tract-level data into a unified DataFrame.

This module discovers, reads, and merges demographic and employment datasets
from the U.S. Census and LODES, based on GEO_ID alignment. Output includes
population, household counts, job totals, income brackets, ethnicity, language
proficiency, vehicle availability, age group, and commuting (journey-to-work)
statistics.

Supports input as CSV, GZ, or ZIP files (containing '-Data.csv'), and can filter
by county FIPS codes, listed inline (COUNTY_FIPS_FILTER) or in a text file
(COUNTY_FIPS_FILE; see planning_settings_example/county_fips.txt). Output may be
saved as a flat CSV. Tract counts are split across each tract's blocks by block
population (P1) or households (H9), the same count allocation
uscensus_tiger_join_gpd uses, so every count column can be summed over blocks;
tract percentages ride along unchanged.

Outputs:
    - joined_blocks.csv (OUTPUT_CSV_NAME, written into OUTPUT_DIR): the joined
      block + tract attribute table, one row per block. Set OUTPUT_DIR to None
      to skip writing and use build_joined_table in memory instead.

Helpful links:
    https://data.census.gov/table
    https://lehd.ces.census.gov/data/
    County FIPS codes: https://transition.fcc.gov/oet/info/maps/census/fips/fips.txt

Typical usage:
    Update ROOT_DATA_DIR and OUTPUT_DIR in the CONFIGURATION section and run
    from a shell or a Jupyter notebook.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Final, Hashable, Iterable, Literal, Mapping, Sequence

import numpy as np
import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

#: Folder that holds every Census download (plain CSV, *.csv.gz*, or ZIPs).
#: Sub-directories are searched automatically.
ROOT_DATA_DIR: str | Path = r"Path\To\Your\Census_Table_Data_Files"  # <<< EDIT ME

#: Optional output folder for the joined CSV (set OUTPUT_DIR to None to skip writing).
OUTPUT_DIR: str | Path | None = r"Path\To\Your\Output_Folder"  # <<< EDIT ME
OUTPUT_CSV_NAME: str = "joined_blocks.csv"
CSV_OUTPUT_PATH: str | None = (
    None if OUTPUT_DIR is None else str(Path(OUTPUT_DIR) / OUTPUT_CSV_NAME)
)

#: Optional county FIPS filter (5-digit codes, e.g. ["11001", "51059"])
COUNTY_FIPS_FILTER: list[str] = [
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
#: COUNTY_FIPS_FILTER when set. See planning_settings_example/county_fips.txt;
#: run_planning_tools.py --init writes an editable copy to planning_settings/.
COUNTY_FIPS_FILE: str | Path | None = None  # e.g. r"C:\Data\county_fips.txt"

# -----------------------------------------------------------------------------
# Signatures that map a file name to a *topic* variable.
# ALL tokens listed for a topic must appear in the file name (case-insensitive), each
# as a whole code: "B19001" matches "ACSDT5Y2024.B19001-Data.csv" but not the race
# iteration "B19001A", and "P1" does not match "P12". Pin a vintage by adding its
# product code, e.g. ("ACSDT5Y2024", "B19001"). Files that disagree on the same
# geography (two vintages, say) abort the run rather than one being silently kept.
# Tract tables may be downloaded at the block-group or block level instead; those rows
# are summed to their tract, with a warning when a download leaves out populated block
# groups of a tract it covers. A tract covered at two levels of the same table (a tract
# file plus a block-group file) aborts the run. S0801 must be tract-level.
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

# Tract tables (income, ethnicity, language, vehicles, age, commuting) are split across
# their blocks rather than repeated on each one: household-universe counts listed here
# by block households (H9), everything else by block population (P1).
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

# Sentinel values — detect un-edited placeholder paths
_DEFAULT_ROOT_DATA_DIR: str = r"Path\To\Your\Census_Table_Data_Files"
_DEFAULT_OUTPUT_DIR: str = r"Path\To\Your\Output_Folder"

# === END CONFIG ===

# =============================================================================
# FUNCTIONS
# =============================================================================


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
    the same archive has also been unzipped in place — which the feature-prep
    orchestrator does by default, and a human may do manually — the scanned root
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
    """Recursively locate Census “data” files and bucket them by topic.

    * Accepts plain **CSV**, **CSV.GZ**, or **ZIP** archives.
    * ZIPs are returned as the ZIP path itself – content is handled later.
    * A loose ``*-Data.csv`` that merely duplicates a ZIP member already in the
      same bucket (e.g. an in-place unzip) is dropped, so the table is read once.
    * File order is sorted for determinism.

    Returns:
    -------
    dict[str, list[str]]
        Keys mirror *signatures* and align with downstream variable names.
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
    """Read a CSV/CSV.GZ directly *or* the first “-Data.csv” member in a ZIP."""
    p = Path(path)
    suf = p.suffix.lower()

    if suf == ".zip":
        with zipfile.ZipFile(p) as zf:
            members = [m for m in zf.namelist() if m.lower().endswith("-data.csv")]
            if not members:
                raise FileNotFoundError(f"No '*-Data.csv' inside {p}")
            with zf.open(members[0]) as fh, io.TextIOWrapper(fh, encoding="utf-8") as txt:
                return pd.read_csv(txt, **read_kwargs)

    return pd.read_csv(p, **read_kwargs)


# -----------------------------------------------------------------------------
# DATA-PROCESSING CONSTANTS & REGEXES
# -----------------------------------------------------------------------------

GEO_ID_COL = "GEO_ID"
_UNFRIENDLY_COL_RE = re.compile(r"^[A-Z]{2,}\d{3,}.*")
#: Temporary per-row record of the input file, used to name files in duplicate errors.
_SOURCE_COL: Final[str] = "_source_file"
#: Census summary level of a tract: the first three characters of its ``GEO_ID``.
_TRACT_LEVEL: Final[str] = "140"
#: Summary levels nested inside a tract, which a tract table can also be downloaded at.
_SUB_TRACT_LEVELS: Final[dict[str, str]] = {"150": "block group", "100": "block"}
#: FIPS digits after ``US`` in a block-group (12) or block (15) ``GEO_ID``.
_SUB_TRACT_DIGITS: Final[dict[str, int]] = {"150": 12, "100": 15}


def _fill_numeric_only(df: pd.DataFrame, value: int | float = 0) -> pd.DataFrame:
    """Replace *only* numeric NaNs with *value*; leave object columns untouched."""
    numeric_cols = df.select_dtypes(include="number").columns
    df[numeric_cols] = df[numeric_cols].fillna(value)
    return df


def _clean_name_cols(df: pd.DataFrame) -> None:
    """Sanitise NAME‑like columns in place (remove CR/LF/TAB)."""
    for col in df.filter(regex=r"^NAME").columns:
        df[col] = (
            df[col]  # Series
            .astype(str)  # ensure string dtype
            .str.replace(r"[\r\n\t]+", " ", regex=True)  # collapse control chars
            .str.strip()  # trim leading/trailing spaces
        )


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
    """Read multiple Census CSV / CSV‑GZ / ZIP files and concatenate the results.

    Embedded control characters in *NAME* columns are stripped immediately to
    guarantee that every logical record remains on a single physical line when
    the final DataFrame is exported.

    Parameters
    ----------
    files :
        Paths to source files.
    skiprows, dtype, usecols, rename, compression :
        Passed straight through to :func:`pandas.read_csv`; see pandas docs.
    dedupe_key :
        Key checked for repeats (default ``GEO_ID``): rows repeating it with
        identical data are collapsed, conflicting repeats raise ``ValueError``
        (see ``_dedupe_topic_rows``). ``None`` disables the check.
    tract_rollup :
        For tract tables: ``"sum"`` sums block-group and block rows to their tract,
        raising if a tract is covered at two geography levels; ``"reject"`` refuses
        them (see ``_roll_up_to_tracts``). ``None`` (the default, for block tables)
        skips this step.

    Returns:
    -------
    pd.DataFrame
        Concatenated frame (empty if *files* is empty).

    Notes:
    -----
    * ZIP archives are handled transparently via ``_read_csv_any``.
    * Column renaming occurs **before** we prune columns via *usecols*
      (unless *usecols* is explicitly supplied).
    """
    frames: list[pd.DataFrame] = []

    for path in files:
        # Let pandas decide the right decompression unless the caller
        # explicitly overrides it.
        read_kwargs: dict[str, Any] = {}
        if compression is not None:
            read_kwargs["compression"] = compression
        if skiprows is not None:
            read_kwargs["skiprows"] = skiprows
        if dtype is not None:
            read_kwargs["dtype"] = dtype
        if usecols is not None:
            read_kwargs["usecols"] = usecols

        # --- read, then sanitise ---
        df = _read_csv_any(path, **read_kwargs)
        _clean_name_cols(df)

        # --- optional column renaming & pruning ---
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


# -----------------------------------------------------------------------------
# BLOCK-LEVEL BUILD
# -----------------------------------------------------------------------------
@dataclass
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
        # LODES is keyed on the block geocode, not GEO_ID; check repeats there.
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


# -----------------------------------------------------------------------------
# TRACT-LEVEL BUILD & DERIVATIONS
# -----------------------------------------------------------------------------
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
    df["perc_low_income"] = (df["low_income"] / df["total_hh"]).fillna(0)
    df = df.drop(columns="total_hh")
    return df


def _derive_ethnicity(df: pd.DataFrame) -> pd.DataFrame:
    # Minority population, Title VI/EJ convention: total minus Not-Hispanic White
    # alone. This necessarily includes Hispanic/Latino residents of any race (a
    # separate P9 branch from the race-alone rows, so no double-count) — summing
    # only the non-white race-alone categories would silently drop them.
    df["minority"] = df["total_pop"] - df["white"]
    df["perc_minority"] = (df["minority"] / df["total_pop"]).fillna(0)
    df = df.drop(columns="total_pop")
    return df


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
    youth = [
        "m_15_17",
        "f_15_17",
        "m_18_19",
        "f_18_19",
        "m_20",
        "f_20",
        "m_21",
        "f_21",
    ]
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
        df["perc_youth"] = (df["all_youth"] / df["total_pop"]).fillna(0).round(3)
        df["perc_elderly"] = (df["all_elderly"] / df["total_pop"]).fillna(0).round(3)
        df = df.drop(columns="total_pop")
    return df


def _derive_commute(df: pd.DataFrame) -> pd.DataFrame:
    """Derive commuting measures from ACS S0801 (Commuting Characteristics).

    Unlike the count-based detailed tables, S0801's means-of-transportation rows
    arrive as *percentages* of workers 16+ (and travel time as a mean in minutes).
    We keep those percentages for readability, and also materialize the matching
    additive worker *counts* (``workers * pct / 100``) plus person-minutes. Only
    those counts are legal to area-weight in the tract->block disaggregation and the
    service-area clip downstream — percentages and means are never additive.

    The mean travel time (S0801_C01_046E) is over workers who did NOT work from
    home, so person-minutes are ``(workers - wfh) * mean``. Their denominator,
    ``commute_timed``, holds those same commuters, but only where the tract
    publishes both the mean and the work-from-home share: a suppressed value drops
    the tract from numerator and denominator alike instead of counting as zero
    minutes. A catchment mean travel time is recoverable later as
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
    return df


@dataclass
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


# -----------------------------------------------------------------------------
# FIPS HELPERS
# -----------------------------------------------------------------------------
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


def _ensure_fips_column(
    df: pd.DataFrame,
    *,
    dst: str = "FIPS",
    geo_candidates: tuple[str, ...] = ("GEO_ID", "GEO_ID_blk", "GEO_ID_trt"),
    start: int = 9,
    end: int = 14,
) -> None:
    """Create a 5-digit county FIPS column *in-place* from the first GEO_ID."""
    if dst in df.columns:
        return
    source = next((c for c in geo_candidates if c in df.columns), None)
    if source is None:
        raise KeyError(f"No GEO_ID column found among {geo_candidates}")
    df[dst] = df[source].astype(str).str[start:end]


def _apply_fips_filter(
    df: pd.DataFrame,
    *,
    fips: Iterable[str] | None = None,
    dst_col: str = "FIPS",
) -> pd.DataFrame:
    """Return a copy filtered to *fips* (or unchanged if *fips* is empty/None)."""
    if not fips:
        return df
    _ensure_fips_column(df, dst=dst_col)
    wanted = {str(code).zfill(5) for code in fips}
    return df[df[dst_col].isin(wanted)].copy()


def _tract_count_columns(tract_df: pd.DataFrame) -> list[str]:
    """Return the additive count columns of a tract table (numeric, not ``perc_*`` or ids).

    ``mean_travel_time`` is a mean, not a count, so it is left out too;
    ``build_joined_table`` re-derives it per block after the split.
    """
    excluded = {GEO_ID_COL, "tract_id_clean", "FIPS", "mean_travel_time"}
    return [
        str(c)
        for c in tract_df.columns
        if c not in excluded
        and not str(c).startswith("perc_")
        and pd.api.types.is_numeric_dtype(tract_df[c])
    ]


def allocate_tract_counts_to_blocks(
    df: pd.DataFrame,
    count_cols: Iterable[str],
    *,
    tract_key: str = "tract_id_synth",
) -> pd.DataFrame:
    """Split each tract count across the tract's blocks in proportion to a block weight.

    After the block<->tract merge every block carries its tract's totals verbatim, so
    summing a count over blocks multiplies it by the number of blocks. Each count is
    rewritten in place to ``tract_total * block_weight / sum(block_weight over the
    tract)`` — the count allocation uscensus_tiger_join_gpd uses — so the parts sum
    back to the tract total. Household-universe counts (``HOUSEHOLD_UNIVERSE_COUNTS``)
    are weighted by block households (``total_hh``, from H9) and all others by block
    population (``total_pop``, from P1); without H9, household counts are weighted by
    population instead, with a warning. Tracts whose weights sum to zero get zero.

    Args:
        df: The merged block+tract frame, one row per block.
        count_cols: Tract count columns to split (never ``perc_*`` ratios).
        tract_key: Column grouping blocks by their tract.

    Returns:
        ``df`` with each available count column split in place.
    """
    if tract_key not in df.columns:
        return df
    fallback_cols: list[str] = []
    for col in count_cols:
        if col not in df.columns:
            continue
        weight = "total_hh" if col in HOUSEHOLD_UNIVERSE_COUNTS else "total_pop"
        if weight not in df.columns and weight == "total_hh" and "total_pop" in df.columns:
            fallback_cols.append(col)
            weight = "total_pop"
        if weight not in df.columns:
            logging.warning(
                "Cannot split tract count '%s' to blocks: no '%s' weight column; it is left "
                "as a whole-tract figure on every block.",
                col,
                weight,
            )
            continue
        values = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
        weights = pd.to_numeric(df[weight], errors="coerce").fillna(0.0)
        tract_weight = weights.groupby(df[tract_key]).transform("sum")
        df[col] = values * np.where(tract_weight > 0, weights / tract_weight, 0.0)
    if fallback_cols:
        logging.warning(
            "No block household counts (H9) were supplied, so household counts %s were "
            "split across blocks by population instead of households.",
            fallback_cols,
        )
    return df


# -----------------------------------------------------------------------------
# PUBLIC API
# -----------------------------------------------------------------------------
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

    Tract percentages (``perc_*``) ride along per block unchanged; tract counts are
    split across each tract's blocks by block population (P1) or households (H9), so
    every count column sums over blocks to the tract total. ``mean_travel_time`` is
    not split: each block reports ``commute_person_min / commute_timed``.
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

    combined = _apply_fips_filter(combined, fips=county_fips_filter)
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
    # Count allocation (as in uscensus_tiger_join_gpd): split every tract count across
    # the tract's blocks, so block rows can be summed without multiplying tract totals.
    combined = allocate_tract_counts_to_blocks(combined, _tract_count_columns(tract_df))
    if {"mean_travel_time", "commute_person_min", "commute_timed"} <= set(combined.columns):
        # Re-derive the mean from the split person-minutes and commuters so the row
        # agrees with them. Blocks with no timed commuters (no residents, or a
        # suppressed tract mean) get NaN rather than a 0-minute commute.
        timed = combined["commute_timed"]
        combined["mean_travel_time"] = (combined["commute_person_min"] / timed).where(timed > 0)
    return combined


__all__ = ["build_joined_table"]

# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Orchestrate discovery, join, and optional CSV export.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders or COUNTY_FIPS_FILE
        cannot be used.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    defaults_found = False
    if str(ROOT_DATA_DIR) == _DEFAULT_ROOT_DATA_DIR:
        logging.warning("ROOT_DATA_DIR is still the placeholder value — update it before running.")
        defaults_found = True
    if OUTPUT_DIR is not None and str(OUTPUT_DIR) == _DEFAULT_OUTPUT_DIR:
        logging.warning("OUTPUT_DIR is still the placeholder value — update it before running.")
        defaults_found = True
    if defaults_found:
        logging.info("No processing performed. Update the configuration paths and re-run.")
        return 2

    try:
        county_fips = resolve_fips_filter(COUNTY_FIPS_FILTER, COUNTY_FIPS_FILE)
    except ValueError as exc:
        logging.error("%s", exc)
        return 2

    try:
        logging.info("Discovering Census datasets under %s …", ROOT_DATA_DIR)
        discovered = discover_census_files(ROOT_DATA_DIR)

        df_joined = build_joined_table(
            pop_files=discovered["POP_FILES"],
            hh_files=discovered["HH_FILES"],
            jobs_files=discovered["JOBS_FILES"],
            income_files=discovered["INCOME_FILES"],
            ethnicity_files=discovered["ETHNICITY_FILES"],
            language_files=discovered["LANGUAGE_FILES"],
            vehicle_files=discovered["VEHICLE_FILES"],
            age_files=discovered["AGE_FILES"],
            commute_files=discovered["COMMUTE_FILES"],
            county_fips_filter=county_fips,
        )
        logging.info("Created DataFrame with shape %s", df_joined.shape)

        if CSV_OUTPUT_PATH:
            out_path = Path(CSV_OUTPUT_PATH).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            df_joined.to_csv(out_path, index=False)
            logging.info("CSV written to %s", out_path)

        logging.info("Script completed successfully.")
    except Exception:  # noqa: BLE001
        logging.exception("Processing failed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
