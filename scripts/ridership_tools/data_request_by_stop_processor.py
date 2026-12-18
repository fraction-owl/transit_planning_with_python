"""Process stop-level ridership data from an Excel file.

Reads an input Excel file (RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX),
optionally filters by route or stop ID, aggregates boardings and alightings by
stop and time period, and saves the results to a new Excel file. Aggregated data
can optionally be rounded or categorized into bins. Stop-ID filtering accepts
either an inline ``STOP_IDS`` list or an external plain-text file of IDs via
``STOP_IDS_FILE``, whichever is more convenient. Route names and stop IDs are
read and matched as text (leading zeros kept); aggregation is keyed by
STOP_ID, and rows with a blank STOP_ID or ROUTE_NAME stop the run.

When a GTFS feed is supplied (GTFS_PATH), aggregation sheets are enriched with
LATITUDE/LONGITUDE columns and an additional ``Stops Clean`` sheet is produced
with the ridership stop ID, GTFS Stop Code, Stop Name, Latitude, Longitude,
Boardings, Alightings, and Total.
A ``Summary`` sheet is also written that compares the post-filter selection
against the full input dataset (stop counts and total ridership, with percents).

When ``EXPORT_ROUTE_LEVEL_ANALYSIS`` is True, an additional ``Route Analysis``
sheet is produced that shows, for every stop on each kept route, the share of
that route's total boardings, alightings, and combined ridership contributed
by the stop. When ``STOP_IDS`` is set, the sheet is scoped to routes that
actually serve at least one filtered stop — but within each of those routes,
all stops are included so the filtered stop(s) can be compared against their
siblings. Route denominators are always computed from data filtered by
``ROUTES``/``ROUTES_EXCLUDE`` only — ``STOP_IDS`` does not shrink them —
and stops kept by the ``STOP_IDS`` filter are flagged in an ``In Filter`` column.

A sidecar ``_runlog.txt`` is written alongside the output workbook, capturing
the CONFIGURATION block of this script verbatim (the text between the
``# === BEGIN CONFIG ===`` and ``# === END CONFIG ===`` markers) along with a
timestamp, source-script path, and the resolved value of every setting at run
time: a drift-proof record of the settings behind each output. The workbook
is saved only together with its log. Treat the run log as a required
deliverable — set ``REQUIRE_RUN_LOG = False`` only when writing to a location
where a sidecar file is genuinely impossible. When ``STOP_IDS_FILE`` is used,
the CONFIG block only records its path — the file's contents can change after
the fact — so the run log additionally pins the file's SHA-256 hash and the
full resolved STOP_IDS list actually used for that run.

The script is designed for analysts and data scientists who need a quick and
repeatable tool for ad-hoc stop ridership data requests, and it is suitable
for use in environments like ArcGIS Pro or Jupyter Notebooks.

Outputs
-------
- ``<input stem>_processed.xlsx`` (stem + ``OUTPUT_FILE_SUFFIX`` +
  ``OUTPUT_FILE_EXTENSION``, written to ``OUTPUT_DIR`` or next to the input) --
  a workbook with ``Summary``, ``Original``, and ``All Time Periods`` sheets,
  one sheet per entry in ``TIME_PERIODS``, plus optional ``Stops Clean`` (GTFS
  enrichment) and ``Route Analysis`` sheets.
- ``<output stem>_runlog.txt`` -- sidecar run log capturing the verbatim
  CONFIGURATION block (and the STOP_IDS_FILE hash/IDs when that option is used).

Typical usage
-------------
Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
Pro's Python window, or a Jupyter notebook.
"""

from __future__ import annotations

import ast
import hashlib
import logging
import os
import sys
import tempfile
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Dict, List, Sequence, Tuple

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

# Sentinel markers used by extract_config_block / write_run_log to identify
# the configuration block within this file's source. Each string must appear
# exactly once in this file as a stand-alone comment line (other than these
# constant definitions themselves). Edit with care.
CONFIG_BEGIN_MARKER: str = "# === BEGIN CONFIG ==="
CONFIG_END_MARKER: str = "# === END CONFIG ==="

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

INPUT_FILE_PATH: Path = Path(r"Path\To\Your\RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX")
OUTPUT_FILE_SUFFIX: str = "_processed"
OUTPUT_FILE_EXTENSION: str = ".xlsx"
# If OUTPUT_DIR is None ⇒ use same directory as INPUT_FILE_PATH
OUTPUT_DIR: Path | None = Path(r"Path\To\Output\Folder")  # e.g. r"C:\Data\Outputs"

# ROUTES = keep-only list   |  ROUTES_EXCLUDE = toss-out list
ROUTES: List[str] = []  # keep these (empty → keep all)
ROUTES_EXCLUDE: List[str] = []  # drop these (empty → drop none)

# If True → aggregate across all selected routes at the same stop (adds a "ROUTES" column).
# If False → keep routes separate in aggregations (adds/retains a "ROUTE_NAME" column).
AGGREGATE_ROUTES_TOGETHER: bool = True

# Optional STOP_IDS filter list. IDs are matched as text, so 1001 and "1001"
# are the same stop; quote IDs that have leading zeros, e.g. "0042".
STOP_IDS: List[int | str] = []  # keep these (empty → keep all)

# Optional STOP_IDS text file. When set (not None), stop IDs are read from this
# file instead of the inline STOP_IDS list above — some users find a plain text
# list easier than editing Python. The file lists numeric stop IDs separated by
# newlines, commas, or spaces (leading zeros are kept); blank lines and lines
# starting with "#" are ignored, and non-numeric tokens (e.g. a stray header)
# are skipped with a warning. If both STOP_IDS_FILE and STOP_IDS are set,
# STOP_IDS_FILE wins.
STOP_IDS_FILE: Path | None = None  # e.g. Path(r"C:\Data\stop_ids.txt")

# Optional TIME_PERIOD aggregation list
TIME_PERIODS: List[str] = [
    #    "AM EARLY",
    "AM PEAK",
    #    "MIDDAY",
    "PM PEAK",
    #    "PM LATE",
    #    "PM NITE",
]  # empty ⇒ skip time-period breakdown

# If True → round ridership columns in "Original" sheet and (if bins are off)
# round aggregated totals.  If False → leave raw numeric precision.
APPLY_ROUNDING: bool = True

# If True → convert aggregated totals to textual bins; numeric rounding is
# suppressed.  If False → leave numeric (subject to APPLY_ROUNDING).
AGGREGATE_BIN_RANGES: bool = False

# If True → emit a "Route Analysis" sheet that shows each stop's share of its
# route's total boardings, alightings, and combined ridership. Route totals
# are computed from data filtered by ROUTES / ROUTES_EXCLUDE only — STOP_IDS
# does not shrink the denominator — so the sheet is useful for comparing a
# stop-filtered selection against the rest of the route.
EXPORT_ROUTE_LEVEL_ANALYSIS: bool = False

# Optional GTFS enrichment.
# GTFS_PATH may point to a stops.txt file, a GTFS .zip archive, or an
# unzipped GTFS directory. If None, GTFS enrichment is skipped.
GTFS_PATH: Path | None = None  # e.g. Path(r"C:\Data\gtfs.zip")
GTFS_JOIN_KEY: str = "stop_id"  # "stop_id" or "stop_code" — which GTFS field
# the ridership STOP_ID column should match

REQUIRED_COLUMNS: Sequence[str] = (
    "TIME_PERIOD",
    "ROUTE_NAME",
    "STOP",
    "STOP_ID",
    "BOARD_ALL",
    "ALIGHT_ALL",
)
COLUMNS_TO_RETAIN: Sequence[str] = (
    "ROUTE_NAME",
    "STOP",
    "STOP_ID",
    "BOARD_ALL",
    "ALIGHT_ALL",
)

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write aborts the script so the analyst is never
# left with an output workbook that lacks a matching configuration record.
# Set to False only when writing to a location where a sidecar file cannot
# be created (e.g. a read-only share).
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

# =============================================================================
# FUNCTIONS
# =============================================================================

# Text columns read as strings, so Excel's type guessing cannot turn stop 1001
# into 1001.0 (when the column has a blank) or drop the zeros from "0042".
ID_COLUMNS: Tuple[str, ...] = ("TIME_PERIOD", "ROUTE_NAME", "STOP", "STOP_ID")


class DataRequestError(Exception):
    """An expected, fixable failure (bad input, unwritable output); main() returns 1."""


def normalize_id(value: Any) -> str | None:
    """Return *value* as a stripped identifier string, or None when it is blank.

    Integral floats lose their ``.0`` (``1001.0`` → ``"1001"``) so a number
    that pandas widened to float still matches GTFS; strings, including any
    leading zeros, are kept as typed apart from surrounding whitespace.

    Args:
        value: A cell value or a CONFIGURATION entry (str, int, float, or NA).

    Returns:
        The identifier text, or None for None, NaN, or an empty string.
    """
    if value is None or pd.isna(value):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text: str = str(value).strip()
    return text or None


def normalize_id_list(values: Sequence[Any] | None) -> List[str]:
    """Normalize CONFIGURATION identifiers, dropping blanks and duplicates in order."""
    out: List[str] = []
    for value in values or []:
        text = normalize_id(value)
        if text is not None and text not in out:
            out.append(text)
    return out


def normalize_identifiers(data_frame: pd.DataFrame) -> pd.DataFrame:
    """Return a copy with every :data:`ID_COLUMNS` column normalized.

    Applied right after reading, before any filtering, so configuration
    values and data compare as the same text. ``TIME_PERIOD`` is also
    upper-cased. Blank cells become missing values rather than ``"nan"``.
    """
    out: pd.DataFrame = data_frame.copy()
    for col in ID_COLUMNS:
        if col in out.columns:
            out[col] = out[col].map(normalize_id).astype(object)
    if "TIME_PERIOD" in out.columns:
        out["TIME_PERIOD"] = out["TIME_PERIOD"].map(
            lambda v: v.upper() if isinstance(v, str) else v
        )
    return out


def validate_identifiers(data_frame: pd.DataFrame) -> None:
    """Reject rows without a STOP_ID or ROUTE_NAME and report stop-name conflicts.

    pandas silently drops rows whose grouping key is missing, so a blank ID
    would remove ridership from every total without a trace. Stop names are
    not identifiers: a blank or inconsistent name is only reported, and
    :func:`canonical_stop_names` picks one name per STOP_ID for the output.

    Args:
        data_frame: Ridership rows after :func:`normalize_identifiers`.

    Raises:
        DataRequestError: If any row is missing STOP_ID or ROUTE_NAME.
    """
    missing: pd.Series = data_frame["STOP_ID"].isna() | data_frame["ROUTE_NAME"].isna()
    if missing.any():
        bad: pd.DataFrame = data_frame[missing]
        # Spreadsheet row = 0-based index + 2 (one header row, 1-based rows).
        rows: List[str] = [str(i + 2) for i in bad.index[:20]]
        more: str = f" (and {len(bad) - 20} more)" if len(bad) > 20 else ""
        raise DataRequestError(
            f"{len(bad)} input row(s) have a blank STOP_ID or ROUTE_NAME and cannot be "
            f"assigned to a stop or route (BOARD_ALL {bad['BOARD_ALL'].sum():,.1f}, "
            f"ALIGHT_ALL {bad['ALIGHT_ALL'].sum():,.1f}). Spreadsheet rows: "
            f"{', '.join(rows)}{more}. Fill in or delete these rows, then rerun."
        )

    names_per_stop: pd.Series = data_frame.groupby("STOP_ID")["STOP"].nunique()
    conflicting: List[str] = names_per_stop[names_per_stop > 1].index.tolist()
    if conflicting:
        logging.warning(
            "%d STOP_ID(s) appear under more than one STOP name; each is reported "
            "once, under its most frequent name: %s",
            len(conflicting),
            conflicting[:20],
        )


def canonical_stop_names(data_frame: pd.DataFrame) -> pd.Series:
    """Return one STOP name per STOP_ID: the most frequent, ties to the first seen.

    Args:
        data_frame: Rows with ``STOP_ID`` and ``STOP`` columns.

    Returns:
        A Series indexed by STOP_ID. Stops whose name is always blank are absent.
    """
    named: pd.DataFrame = data_frame.loc[data_frame["STOP"].notna(), ["STOP_ID", "STOP"]]
    counts: pd.DataFrame = (
        named.groupby(["STOP_ID", "STOP"], sort=False).size().reset_index(name="_n")
    )
    # mergesort is stable, so equal counts keep first-appearance order.
    counts = counts.sort_values("_n", ascending=False, kind="mergesort")
    return counts.drop_duplicates("STOP_ID").set_index("STOP_ID")["STOP"]


def _join_unique_routes(x: Any) -> str:
    """Join unique route names."""
    return ", ".join(sorted(pd.Series(x).dropna().unique()))


def bin_ridership_value(value: float) -> str:
    """Convert a numeric ridership value into a categorical range.

    Args:
        value: The boarding/alighting count for a stop.

    Returns:
        A string bucket—``"0-4.9"``, ``"5-24.9"``, ``"25-49.9"``, or ``"50 or more"``.
    """
    if value < 5:
        return "0-4.9"
    if value < 25:
        return "5-24.9"
    if value < 50:
        return "25-49.9"
    return "50 or more"


def aggregate_by_stop(
    data_subset: pd.DataFrame,
    *,
    aggregate_routes_together: bool,
    stop_names: pd.Series | None = None,
) -> pd.DataFrame:
    """Aggregate boardings/alightings by stop, with optional cross-route rollup.

    When ``aggregate_routes_together`` is True, rows for different routes serving the
    same stop are summed together and a ``ROUTES`` column lists the unique routes.
    When False, routes are *not* combined; the output is keyed by ``ROUTE_NAME``
    and ``STOP_ID``. In that case, ``ROUTE_NAME`` is a regular column.

    Rows are grouped by ID only. The ``STOP`` name is looked up afterwards, so
    a blank name or two spellings of one stop cannot drop or split its ridership.

    Args:
        data_subset: DataFrame already filtered to rows of interest.
        aggregate_routes_together: If True, aggregate across routes at a stop.
        stop_names: STOP_ID → name lookup from :func:`canonical_stop_names`;
            built from ``data_subset`` when None. Pass one built from the full
            selection so every sheet names a stop the same way.

    Returns:
        Aggregated DataFrame with ``BOARD_ALL_TOTAL`` and ``ALIGHT_ALL_TOTAL`` plus:
          * If together:  one row per STOP_ID and a ``ROUTES`` column.
          * If separate:  one row per (ROUTE_NAME, STOP_ID).
    """
    cols_needed: List[str] = [
        "STOP",
        "STOP_ID",
        "BOARD_ALL",
        "ALIGHT_ALL",
        "ROUTE_NAME",
    ]
    subset: pd.DataFrame = data_subset[cols_needed].copy()
    subset["ROUTE_NAME"] = subset["ROUTE_NAME"].map(normalize_id)
    if stop_names is None:
        stop_names = canonical_stop_names(subset)

    # dropna=False: a row with a missing key stays visible instead of vanishing.
    if aggregate_routes_together:
        grouping_cols: List[str] = ["STOP_ID"]
        aggregated: pd.DataFrame = (
            subset.groupby(grouping_cols, as_index=False, dropna=False)
            .agg(
                {
                    "BOARD_ALL": "sum",
                    "ALIGHT_ALL": "sum",
                    "ROUTE_NAME": _join_unique_routes,
                }
            )
            .rename(
                columns={
                    "BOARD_ALL": "BOARD_ALL_TOTAL",
                    "ALIGHT_ALL": "ALIGHT_ALL_TOTAL",
                    "ROUTE_NAME": "ROUTES",
                }
            )
        )
    else:
        # Keep routes separate in the aggregates.
        grouping_cols = ["ROUTE_NAME", "STOP_ID"]
        aggregated = (
            subset.groupby(grouping_cols, as_index=False, dropna=False)
            .agg({"BOARD_ALL": "sum", "ALIGHT_ALL": "sum"})
            .rename(columns={"BOARD_ALL": "BOARD_ALL_TOTAL", "ALIGHT_ALL": "ALIGHT_ALL_TOTAL"})
        )

    aggregated.insert(grouping_cols.index("STOP_ID"), "STOP", aggregated["STOP_ID"].map(stop_names))
    return aggregated


def log_missing_stop_ids(
    requested_ids: Sequence[int | str], present_ids: pd.Series | Sequence[int | str]
) -> None:
    """Warn when any requested *STOP_ID* is absent from *present_ids*.

    Both sides are compared as normalized text (see :func:`normalize_id`).

    Args:
        requested_ids: The ``STOP_IDS`` list provided in CONFIGURATION.
        present_ids:  A 1-D iterable (e.g. ``DataFrame['STOP_ID']``) of IDs that
            survived the filter chain.
    """
    if not requested_ids:  # nothing requested ⇒ nothing to warn about
        return

    present: set[str | None] = {normalize_id(x) for x in present_ids}
    missing: List[str] = [x for x in normalize_id_list(requested_ids) if x not in present]

    if missing:
        logging.warning(
            "The following requested STOP_IDs were not found in the processed "
            "dataset and therefore will not appear in the output: %s",
            missing,
        )
    else:
        logging.info("All requested STOP_IDs are present in the processed data.")


def build_selection_summary(
    full_data: pd.DataFrame,
    filtered_data: pd.DataFrame,
) -> pd.DataFrame:
    """Compute and log selection-vs-system totals.

    Compares the post-filter ``filtered_data`` against the full input
    ``full_data`` and reports unique stop counts and total boardings /
    alightings, both as raw values and as percentages of the system total.

    Args:
        full_data: The unfiltered DataFrame loaded from the input workbook.
        filtered_data: The DataFrame after route/stop/exclude filters
            have been applied.

    Returns:
        A DataFrame with one row per metric (Stops, Boardings, Alightings,
        Total Ridership) and columns ``Selected``, ``Total``, ``Percent``,
        suitable for writing to its own worksheet.
    """

    def _safe_pct(numerator: float, denominator: float) -> float:
        return (numerator / denominator * 100.0) if denominator else 0.0

    selected_stops: int = int(filtered_data["STOP_ID"].nunique())
    total_stops: int = int(full_data["STOP_ID"].nunique())
    pct_stops: float = _safe_pct(selected_stops, total_stops)

    selected_board: float = float(filtered_data["BOARD_ALL"].sum())
    total_board: float = float(full_data["BOARD_ALL"].sum())
    pct_board: float = _safe_pct(selected_board, total_board)

    selected_alight: float = float(filtered_data["ALIGHT_ALL"].sum())
    total_alight: float = float(full_data["ALIGHT_ALL"].sum())
    pct_alight: float = _safe_pct(selected_alight, total_alight)

    selected_ridership: float = selected_board + selected_alight
    total_ridership: float = total_board + total_alight
    pct_ridership: float = _safe_pct(selected_ridership, total_ridership)

    logging.info("=" * 72)
    logging.info("SELECTION SUMMARY (filtered vs. full dataset)")
    logging.info("=" * 72)
    logging.info(
        "Stops selected:        %s of %s  (%.2f%%)",
        f"{selected_stops:,}",
        f"{total_stops:,}",
        pct_stops,
    )
    logging.info(
        "Boardings selected:    %s of %s  (%.2f%%)",
        f"{selected_board:,.1f}",
        f"{total_board:,.1f}",
        pct_board,
    )
    logging.info(
        "Alightings selected:   %s of %s  (%.2f%%)",
        f"{selected_alight:,.1f}",
        f"{total_alight:,.1f}",
        pct_alight,
    )
    logging.info(
        "Total ridership:       %s of %s  (%.2f%%)",
        f"{selected_ridership:,.1f}",
        f"{total_ridership:,.1f}",
        pct_ridership,
    )
    logging.info("=" * 72)

    return pd.DataFrame(
        [
            {
                "Metric": "Stops (unique STOP_ID)",
                "Selected": selected_stops,
                "Total": total_stops,
                "Percent": round(pct_stops, 2),
            },
            {
                "Metric": "Boardings (BOARD_ALL sum)",
                "Selected": round(selected_board, 1),
                "Total": round(total_board, 1),
                "Percent": round(pct_board, 2),
            },
            {
                "Metric": "Alightings (ALIGHT_ALL sum)",
                "Selected": round(selected_alight, 1),
                "Total": round(total_alight, 1),
                "Percent": round(pct_alight, 2),
            },
            {
                "Metric": "Total Ridership (Board + Alight)",
                "Selected": round(selected_ridership, 1),
                "Total": round(total_ridership, 1),
                "Percent": round(pct_ridership, 2),
            },
        ]
    )


def read_excel_file(input_file: Path) -> pd.DataFrame:
    """Load an Excel workbook into a DataFrame.

    The :data:`ID_COLUMNS` are read as text (pass the result through
    :func:`normalize_identifiers` before filtering).

    Args:
        input_file: Absolute or relative path to the workbook.

    Returns:
        The first sheet of *input_file* as a ``pandas.DataFrame``.

    Raises:
        DataRequestError: If the file does not exist or cannot be parsed.
    """
    try:
        return pd.read_excel(input_file, dtype={col: str for col in ID_COLUMNS})
    except FileNotFoundError as exc:
        raise DataRequestError(f"The file '{input_file}' does not exist.") from exc
    # pandas re-raises most Excel errors as ValueError; PermissionError (an
    # OSError) usually means the workbook is open in Excel.
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        raise DataRequestError(f"Error reading the Excel file '{input_file}': {exc}") from exc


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


def load_gtfs_stops(gtfs_path: Path) -> pd.DataFrame:
    """Load and normalize the GTFS stops table.

    Accepts a path to a ``stops.txt`` file, a GTFS ``.zip`` archive
    containing one (at its root or inside one wrapper folder), or an unzipped
    GTFS directory.

    Args:
        gtfs_path: Path to stops.txt, a GTFS .zip, or a GTFS directory.

    Returns:
        DataFrame with columns ``stop_id``, ``stop_code``, ``stop_name``
        (all stripped strings) and ``stop_lat``, ``stop_lon`` (floats).
        ``stop_code`` is filled with empty strings when absent from the feed.

    Raises:
        DataRequestError: If the file cannot be located, opened, or is missing
            required GTFS columns.
    """
    try:
        if gtfs_path.is_dir() or (gtfs_path.is_file() and gtfs_path.suffix.lower() == ".zip"):
            with open_gtfs_file(gtfs_path, "stops.txt") as f:
                stops: pd.DataFrame = pd.read_csv(f, dtype=str)
        elif gtfs_path.is_file():
            stops = pd.read_csv(gtfs_path, dtype=str)
        else:
            raise DataRequestError(f"GTFS path '{gtfs_path}' does not exist.")
    except (FileNotFoundError, KeyError, OSError, ValueError, zipfile.BadZipFile) as exc:
        raise DataRequestError(f"Error reading GTFS stops: {exc}") from exc

    required: set[str] = {"stop_id", "stop_name", "stop_lat", "stop_lon"}
    missing: set[str] = required - set(stops.columns)
    if missing:
        raise DataRequestError(f"GTFS stops.txt missing required columns: {sorted(missing)}")

    if "stop_code" not in stops.columns:
        stops["stop_code"] = ""

    for col in ("stop_id", "stop_code", "stop_name"):
        stops[col] = stops[col].fillna("").astype(str).str.strip()
    stops["stop_lat"] = pd.to_numeric(stops["stop_lat"], errors="coerce")
    stops["stop_lon"] = pd.to_numeric(stops["stop_lon"], errors="coerce")

    return stops[["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"]]


def enrich_with_gtfs(
    df: pd.DataFrame,
    gtfs_stops: pd.DataFrame,
    join_key: str,
    *,
    stop_id_col: str = "STOP_ID",
) -> pd.DataFrame:
    """Left-join GTFS coordinates onto a DataFrame keyed by stop.

    Args:
        df: DataFrame containing a stop identifier column.
        gtfs_stops: Output of :func:`load_gtfs_stops`.
        join_key: ``"stop_id"`` or ``"stop_code"`` — which GTFS column to
            match against ``df[stop_id_col]``.
        stop_id_col: Column in ``df`` that carries the ridership stop ID.

    Returns:
        A copy of ``df`` with ``LATITUDE`` and ``LONGITUDE`` columns
        appended.  Stops with no GTFS match get NaN coordinates.

    Raises:
        ValueError: If ``join_key`` is not ``"stop_id"`` or ``"stop_code"``.
    """
    if join_key not in {"stop_id", "stop_code"}:
        raise ValueError(f"join_key must be 'stop_id' or 'stop_code', got '{join_key}'")

    out: pd.DataFrame = df.copy()
    out["_join_key"] = out[stop_id_col].map(normalize_id)

    gtfs_subset: pd.DataFrame = (
        gtfs_stops[[join_key, "stop_lat", "stop_lon"]]
        .drop_duplicates(subset=[join_key])
        .rename(columns={join_key: "_join_key", "stop_lat": "LATITUDE", "stop_lon": "LONGITUDE"})
    )

    return out.merge(gtfs_subset, on="_join_key", how="left").drop(columns=["_join_key"])


def build_clean_stops_sheet(
    filtered_data: pd.DataFrame,
    gtfs_stops: pd.DataFrame,
    join_key: str,
) -> pd.DataFrame:
    """Build a tidy per-stop summary enriched with GTFS attributes.

    Aggregates BOARD_ALL and ALIGHT_ALL across all rows of ``filtered_data``
    by STOP_ID (collapsing routes and time periods), joins authoritative
    ``stop_code``, ``stop_name``, and coordinates from GTFS, and adds a
    ``Total`` column. Rounding, when on, is applied to the sums only, so pass
    unrounded rows.

    Args:
        filtered_data: Post-filter, unrounded ridership rows. Must contain
            STOP_ID, BOARD_ALL, ALIGHT_ALL.
        gtfs_stops: Output of :func:`load_gtfs_stops`.
        join_key: ``"stop_id"`` or ``"stop_code"``.

    Returns:
        DataFrame with columns ``Ridership Stop ID`` (the input STOP_ID, so a
        stop with no GTFS match stays identifiable), ``Stop Code``,
        ``Stop Name``, ``Latitude``, ``Longitude``, ``Boardings``,
        ``Alightings``, ``Total`` — one row per unique STOP_ID.
    """
    if join_key not in {"stop_id", "stop_code"}:
        raise ValueError(f"join_key must be 'stop_id' or 'stop_code', got '{join_key}'")

    per_stop: pd.DataFrame = filtered_data.groupby("STOP_ID", as_index=False, dropna=False).agg(
        Boardings=("BOARD_ALL", "sum"), Alightings=("ALIGHT_ALL", "sum")
    )
    per_stop["_join_key"] = per_stop["STOP_ID"].map(normalize_id)

    # Build _join_key as a derived column so we don't collide when
    # join_key itself is "stop_code" (which is also kept as an output column).
    gtfs_subset: pd.DataFrame = (
        gtfs_stops.assign(_join_key=gtfs_stops[join_key])[
            ["_join_key", "stop_code", "stop_name", "stop_lat", "stop_lon"]
        ]
        .drop_duplicates(subset=["_join_key"])
        .rename(
            columns={
                "stop_code": "Stop Code",
                "stop_name": "Stop Name",
                "stop_lat": "Latitude",
                "stop_lon": "Longitude",
            }
        )
    )

    merged: pd.DataFrame = per_stop.merge(gtfs_subset, on="_join_key", how="left").drop(
        columns=["_join_key"]
    )

    unmatched_mask: pd.Series = merged["Latitude"].isna()
    if unmatched_mask.any():
        missing_ids: List[Any] = merged.loc[unmatched_mask, "STOP_ID"].tolist()
        logging.warning(
            "%d stop(s) had no GTFS match on '%s' and will lack coordinates: %s",
            unmatched_mask.sum(),
            join_key,
            missing_ids,
        )

    merged["Total"] = merged["Boardings"].fillna(0) + merged["Alightings"].fillna(0)

    if APPLY_ROUNDING:
        for col in ("Boardings", "Alightings", "Total"):
            merged[col] = merged[col].round(1)

    merged = merged.rename(columns={"STOP_ID": "Ridership Stop ID"})
    return merged[
        [
            "Ridership Stop ID",
            "Stop Code",
            "Stop Name",
            "Latitude",
            "Longitude",
            "Boardings",
            "Alightings",
            "Total",
        ]
    ]


def build_route_level_analysis(
    route_filtered_data: pd.DataFrame,
    stop_ids_filter: Sequence[int | str] | None,
    gtfs_stops: pd.DataFrame | None = None,
    gtfs_join_key: str = "stop_id",
    stop_names: pd.Series | None = None,
) -> pd.DataFrame:
    """Build a per-stop view of each stop's share of its route's ridership.

    Aggregates BOARD_ALL and ALIGHT_ALL by (ROUTE_NAME, STOP_ID) and
    divides each stop's totals by its route's totals to produce the share
    of route boardings, alightings, and combined ridership contributed by
    that stop. Routes are always kept separate — the percentages would be
    meaningless if rows for different routes were rolled up together — so
    this sheet ignores ``AGGREGATE_ROUTES_TOGETHER``.

    The input should already be filtered by ``ROUTES`` / ``ROUTES_EXCLUDE``
    but **not** by ``STOP_IDS``; otherwise the route denominator collapses
    onto the filtered stop(s).

    Args:
        route_filtered_data: Ridership rows filtered by route only.
        stop_ids_filter: The ``STOP_IDS`` config value, used to populate
            the ``In Filter`` column. Empty/None marks every row as in-filter.
        gtfs_stops: Optional output of :func:`load_gtfs_stops`. When supplied,
            ``Stop Name``, ``Latitude``, and ``Longitude`` columns are joined on.
        gtfs_join_key: ``"stop_id"`` or ``"stop_code"``; ignored when
            ``gtfs_stops`` is None.
        stop_names: STOP_ID → name lookup from :func:`canonical_stop_names`;
            built from ``route_filtered_data`` when None.

    Returns:
        DataFrame with one row per (ROUTE_NAME, STOP_ID), sorted by route
        then by descending route share. Numeric columns are rounded for
        readability when ``APPLY_ROUNDING`` is True.
    """
    # Group by IDs only; a blank or variant STOP name must not drop or split
    # a stop's ridership (or shrink the route denominator).
    if stop_names is None:
        stop_names = canonical_stop_names(route_filtered_data)
    per_stop: pd.DataFrame = route_filtered_data.groupby(
        ["ROUTE_NAME", "STOP_ID"], as_index=False, dropna=False
    ).agg(Boardings=("BOARD_ALL", "sum"), Alightings=("ALIGHT_ALL", "sum"))
    per_stop.insert(1, "STOP", per_stop["STOP_ID"].map(stop_names))
    per_stop["Total"] = per_stop["Boardings"] + per_stop["Alightings"]

    route_totals: pd.DataFrame = per_stop.groupby("ROUTE_NAME", as_index=False).agg(
        Route_Boardings=("Boardings", "sum"),
        Route_Alightings=("Alightings", "sum"),
        Route_Total=("Total", "sum"),
    )

    merged: pd.DataFrame = per_stop.merge(route_totals, on="ROUTE_NAME", how="left")

    def _pct(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
        return (numerator / denominator * 100.0).where(denominator > 0, 0.0)

    merged["% of Route Boardings"] = _pct(merged["Boardings"], merged["Route_Boardings"])
    merged["% of Route Alightings"] = _pct(merged["Alightings"], merged["Route_Alightings"])
    merged["% of Route Total"] = _pct(merged["Total"], merged["Route_Total"])

    if stop_ids_filter:
        merged["In Filter"] = (
            merged["STOP_ID"].map(normalize_id).isin(normalize_id_list(stop_ids_filter))
        )
    else:
        merged["In Filter"] = True

    merged = merged.rename(
        columns={
            "Route_Boardings": "Route Boardings",
            "Route_Alightings": "Route Alightings",
            "Route_Total": "Route Total",
        }
    )

    column_order: List[str] = [
        "ROUTE_NAME",
        "STOP",
        "STOP_ID",
        "In Filter",
        "Boardings",
        "Route Boardings",
        "% of Route Boardings",
        "Alightings",
        "Route Alightings",
        "% of Route Alightings",
        "Total",
        "Route Total",
        "% of Route Total",
    ]

    if gtfs_stops is not None:
        if gtfs_join_key not in {"stop_id", "stop_code"}:
            raise ValueError(
                f"gtfs_join_key must be 'stop_id' or 'stop_code', got '{gtfs_join_key}'"
            )
        merged["_join_key"] = merged["STOP_ID"].map(normalize_id)
        gtfs_subset: pd.DataFrame = (
            gtfs_stops.assign(_join_key=gtfs_stops[gtfs_join_key])[
                ["_join_key", "stop_name", "stop_lat", "stop_lon"]
            ]
            .drop_duplicates(subset=["_join_key"])
            .rename(
                columns={
                    "stop_name": "Stop Name",
                    "stop_lat": "Latitude",
                    "stop_lon": "Longitude",
                }
            )
        )
        merged = merged.merge(gtfs_subset, on="_join_key", how="left").drop(columns=["_join_key"])
        column_order = column_order[:3] + ["Stop Name", "Latitude", "Longitude"] + column_order[3:]

    if APPLY_ROUNDING:
        for col in (
            "Boardings",
            "Route Boardings",
            "Alightings",
            "Route Alightings",
            "Total",
            "Route Total",
        ):
            merged[col] = merged[col].round(1)
        for col in ("% of Route Boardings", "% of Route Alightings", "% of Route Total"):
            merged[col] = merged[col].round(2)

    merged = merged.sort_values(
        ["ROUTE_NAME", "% of Route Total"], ascending=[True, False]
    ).reset_index(drop=True)

    return merged[column_order]


def verify_required_columns(data_frame: pd.DataFrame, required_columns: Sequence[str]) -> None:
    """Ensure *data_frame* contains all columns listed in *required_columns*.

    Args:
        data_frame: The DataFrame to validate.
        required_columns: Names that must be present.

    Raises:
        DataRequestError: If any required column is missing.
    """
    missing_columns: List[str] = [col for col in required_columns if col not in data_frame.columns]
    if missing_columns:
        raise DataRequestError(f"Missing columns: {missing_columns}")


def load_stop_ids_from_file(stop_ids_file: Path) -> List[str]:
    """Read a plain-text list of numeric stop IDs from *stop_ids_file*.

    The file may separate IDs by newlines, commas, or whitespace. Blank lines
    and lines beginning with ``#`` are ignored. Non-numeric tokens are skipped
    with a warning rather than aborting the run, so a stray header row or note
    won't stop processing. IDs are kept as text, so leading zeros survive
    (``0042`` stays ``"0042"``). Duplicate IDs are collapsed while preserving
    the order of first appearance.

    Args:
        stop_ids_file: Path to the text file of stop IDs.

    Returns:
        A list of unique stop ID strings in first-seen order.

    Raises:
        DataRequestError: If the file cannot be read, or contains no valid
            numeric stop IDs at all.
    """
    try:
        raw_text: str = stop_ids_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise DataRequestError(f"Error reading STOP_IDS_FILE '{stop_ids_file}': {exc}") from exc

    stop_ids: List[str] = []
    bad_tokens: List[str] = []
    seen: set[str] = set()
    for raw_line in raw_text.splitlines():
        line: str = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Treat commas as whitespace so "1, 2 3" and one-per-line both work.
        for token in line.replace(",", " ").split():
            if not (token.isascii() and token.isdigit()):
                bad_tokens.append(token)
                continue
            if token not in seen:
                seen.add(token)
                stop_ids.append(token)

    if bad_tokens:
        logging.warning(
            "Ignored %d non-numeric token(s) in STOP_IDS_FILE '%s': %s",
            len(bad_tokens),
            stop_ids_file,
            bad_tokens,
        )

    if not stop_ids:
        raise DataRequestError(
            f"STOP_IDS_FILE '{stop_ids_file}' contained no valid numeric stop IDs."
        )

    logging.info("Loaded %d stop ID(s) from STOP_IDS_FILE '%s'.", len(stop_ids), stop_ids_file)
    return stop_ids


def resolve_stop_ids(stop_ids: Sequence[int | str], stop_ids_file: Path | None) -> List[str]:
    """Determine the effective STOP_IDS filter from the two config options.

    Precedence: when ``stop_ids_file`` is provided it wins and the inline
    ``stop_ids`` list is ignored (with a warning if both are set). When no
    file is given, the inline list is used, normalized with
    :func:`normalize_id_list`.

    Args:
        stop_ids: The inline ``STOP_IDS`` list from CONFIGURATION.
        stop_ids_file: The ``STOP_IDS_FILE`` path from CONFIGURATION, or None.

    Returns:
        The stop ID strings to filter on. An empty list means "keep all".
    """
    if stop_ids_file is not None:
        loaded: List[str] = load_stop_ids_from_file(stop_ids_file)
        if stop_ids:
            logging.warning(
                "Both STOP_IDS and STOP_IDS_FILE are set; using STOP_IDS_FILE "
                "and ignoring the inline STOP_IDS list."
            )
        return loaded
    return normalize_id_list(stop_ids)


def filter_data(
    data_frame: pd.DataFrame,
    routes: Sequence[str] | None = None,
    stop_ids: Sequence[int | str] | None = None,
    routes_exclude: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Apply optional filters in a deterministic order.

    Filters are applied in-place (on a copy) with this precedence:

    1. Inclusive   ``routes``        → keep-only rows where ROUTE_NAME ∈ routes
    2. Exclusive   ``routes_exclude``→ drop-only  rows where ROUTE_NAME ∈ routes_exclude
    3. Inclusive   ``stop_ids``      → keep-only rows where STOP_ID   ∈ stop_ids

    Empty/None arguments are ignored. Both the filter values and the data are
    compared as normalized text (see :func:`normalize_id`), so route ``101``
    read from Excel as a number matches ``ROUTES = ["101"]``, and
    ``" 10A "`` matches ``"10A"``.

    Args:
        data_frame: Original DataFrame.
        routes: Route names to *keep* (inclusive).
        stop_ids: Stop IDs to *keep* (inclusive).
        routes_exclude: Route names to *drop* (exclusive).

    Returns:
        A filtered DataFrame.
    """
    df: pd.DataFrame = data_frame.copy()

    if routes:
        df = df[df["ROUTE_NAME"].map(normalize_id).isin(normalize_id_list(routes))]

    if routes_exclude:
        df = df[~df["ROUTE_NAME"].map(normalize_id).isin(normalize_id_list(routes_exclude))]

    if stop_ids:
        df = df[df["STOP_ID"].map(normalize_id).isin(normalize_id_list(stop_ids))]

    return df


def write_to_excel(
    output_file: Path,
    filtered_data: pd.DataFrame,
    aggregated_peaks: Dict[str, pd.DataFrame],
    all_time_aggregated: pd.DataFrame,
    selection_summary: pd.DataFrame | None = None,
    clean_stops: pd.DataFrame | None = None,
    route_analysis: pd.DataFrame | None = None,
) -> None:
    """Write the processed data sets to *output_file* in a sensible order.

    The workbook receives, in order:
        1. ``Summary``           – selection-vs-system totals (if provided)
        2. ``Stops Clean``       – per-stop summary with GTFS attributes
                                   (if provided)
        3. ``Route Analysis``    – per-stop share of route ridership
                                   (if provided)
        4. ``Original``          – raw (but optionally rounded) rows
        5. ``All Time Periods``  – aggregation across *all* rows
        6. One sheet per entry in ``aggregated_peaks``

    Args:
        output_file: Path to the workbook to create/overwrite.
        filtered_data: DataFrame for the "Original" sheet.
        aggregated_peaks: Mapping ``TIME_PERIOD → aggregated DataFrame``.
        all_time_aggregated: Aggregation across *all* rows.
        selection_summary: Optional summary DataFrame from
            :func:`build_selection_summary`.
        clean_stops: Optional clean per-stop sheet from
            :func:`build_clean_stops_sheet`.
        route_analysis: Optional route-level analysis DataFrame from
            :func:`build_route_level_analysis`.

    Raises:
        DataRequestError: On any I/O error (permission, disk full, etc.).
    """
    try:
        with pd.ExcelWriter(output_file) as writer:
            if selection_summary is not None:
                selection_summary.to_excel(writer, sheet_name="Summary", index=False)
            if clean_stops is not None:
                clean_stops.to_excel(writer, sheet_name="Stops Clean", index=False)
            if route_analysis is not None:
                route_analysis.to_excel(writer, sheet_name="Route Analysis", index=False)
            filtered_data.to_excel(writer, sheet_name="Original", index=False)
            all_time_aggregated.to_excel(writer, sheet_name="All Time Periods", index=False)
            for period, df_agg in aggregated_peaks.items():
                df_agg.to_excel(writer, sheet_name=period, index=False)

        adjust_excel_formatting(output_file)
    except (OSError, PermissionError) as exc:
        raise DataRequestError(f"Error writing the processed Excel file: {exc}") from exc


def adjust_excel_formatting(output_file: Path) -> None:
    """Bold the header row and auto-size columns for *output_file*.

    Args:
        output_file: Path to an existing XLSX workbook.

    Raises:
        DataRequestError: If the workbook cannot be opened or saved.
    """
    try:
        workbook = load_workbook(output_file)
        for sheet_name in workbook.sheetnames:
            sheet = workbook[sheet_name]

            # Bold the header row
            for cell in sheet[1]:
                cell.font = Font(bold=True)

            # Auto-size column widths
            for col_idx, column_cells in enumerate(sheet.columns, start=1):
                max_length: int = 0
                col_letter: str = get_column_letter(col_idx)
                for cell in column_cells:
                    cell_val = str(cell.value) if cell.value is not None else ""
                    max_length = max(max_length, len(cell_val))
                sheet.column_dimensions[col_letter].width = max_length + 2

        workbook.save(output_file)
    except (OSError, PermissionError) as exc:
        raise DataRequestError(f"Error adjusting Excel formatting: {exc}") from exc


def process_aggregations(
    filtered_data: pd.DataFrame,
    stop_names: pd.Series | None = None,
) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame], pd.DataFrame]:
    """Orchestrate rounding/bucketing and aggregation for output sheets.

    This function:
      1) Standardizes ``ROUTE_NAME`` as ``str``.
      2) Builds per-period slices if ``TIME_PERIODS`` is set.
      3) Aggregates for "All Time Periods" and each time-period slice.
         The cross-route behavior is controlled by
         ``AGGREGATE_ROUTES_TOGETHER``:
           * True  → one row per STOP_ID with ``ROUTES`` listing routes.
           * False → one row per (ROUTE_NAME, STOP_ID).
      4) Optionally rounds the "Original" sheet numeric columns.
      5) Applies binning or rounding to the aggregated totals.

    ``filtered_data`` itself is not modified, so the caller can still build
    other summaries from the unrounded values.

    Args:
        filtered_data: The DataFrame *after* optional route/stop filtering.
            Must contain at least the columns listed in ``REQUIRED_COLUMNS``.
        stop_names: STOP_ID → name lookup passed to :func:`aggregate_by_stop`;
            built from ``filtered_data`` when None.

    Returns:
        A 3-tuple:
            * A copy of ``filtered_data`` for "Original" (rounded if enabled).
            * Mapping ``TIME_PERIOD → aggregated DataFrame`` (sheet-ready).
            * Aggregation across *all* rows and periods.
    """
    # ──────────────────────────────────────────────────────────────────
    # 0. Standardize ROUTE_NAME to string before any aggregation
    # ──────────────────────────────────────────────────────────────────
    filtered_data = filtered_data.copy()
    filtered_data["ROUTE_NAME"] = filtered_data["ROUTE_NAME"].map(normalize_id)
    if stop_names is None:
        stop_names = canonical_stop_names(filtered_data)

    # ──────────────────────────────────────────────────────────────────
    # 1. Build per-period subsets (if any)
    # ──────────────────────────────────────────────────────────────────
    peak_data_dict: Dict[str, pd.DataFrame] = {}
    if TIME_PERIODS:
        for period in TIME_PERIODS:
            subset = filtered_data[filtered_data["TIME_PERIOD"] == period.strip().upper()]
            # Keep only the columns needed for the "Original" per-period sheet seeds
            peak_data_dict[period] = subset[list(COLUMNS_TO_RETAIN)]

    # ──────────────────────────────────────────────────────────────────
    # 2. Aggregate (all-time + each slice); route roll-up is configurable
    # ──────────────────────────────────────────────────────────────────
    all_time_aggregated: pd.DataFrame = aggregate_by_stop(
        filtered_data,
        aggregate_routes_together=AGGREGATE_ROUTES_TOGETHER,
        stop_names=stop_names,
    )

    aggregated_peaks: Dict[str, pd.DataFrame] = {}
    if TIME_PERIODS:
        for period, data_subset in peak_data_dict.items():
            aggregated_peaks[period] = aggregate_by_stop(
                data_subset,
                aggregate_routes_together=AGGREGATE_ROUTES_TOGETHER,
                stop_names=stop_names,
            )

    # ──────────────────────────────────────────────────────────────────
    # 3. Optional rounding for "Original" sheet
    # ──────────────────────────────────────────────────────────────────
    if APPLY_ROUNDING:
        filtered_data[["BOARD_ALL", "ALIGHT_ALL"]] = filtered_data[
            ["BOARD_ALL", "ALIGHT_ALL"]
        ].round(1)

    # ──────────────────────────────────────────────────────────────────
    # 4. Format aggregated columns (bins OR decimal rounding)
    # ──────────────────────────────────────────────────────────────────
    all_aggregations: List[pd.DataFrame] = [all_time_aggregated] + list(aggregated_peaks.values())
    for df_agg in all_aggregations:
        if AGGREGATE_BIN_RANGES:
            for col in ("BOARD_ALL_TOTAL", "ALIGHT_ALL_TOTAL"):
                df_agg[col] = df_agg[col].apply(bin_ridership_value)
        elif APPLY_ROUNDING:
            df_agg[["BOARD_ALL_TOTAL", "ALIGHT_ALL_TOTAL"]] = df_agg[
                ["BOARD_ALL_TOTAL", "ALIGHT_ALL_TOTAL"]
            ].round(1)

    return filtered_data, aggregated_peaks, all_time_aggregated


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


def extract_config_block_from_text(source_text: str, source_label: str) -> str:
    r"""Return the text between the CONFIG markers in *source_text*.

    The in-memory counterpart of :func:`extract_config_block`, for a Jupyter
    cell that has no file on disk. Slices out the lines strictly *between* the
    first occurrence of :data:`CONFIG_BEGIN_MARKER` and the first subsequent
    occurrence of :data:`CONFIG_END_MARKER`. The marker lines themselves are
    excluded; whitespace and inline comments inside the block are preserved
    verbatim.

    Args:
        source_text: Raw source text to scan (a notebook cell).
        source_label: Human-readable identifier used in error messages
            (e.g. a file path or ``"<Jupyter cell>"``).

    Returns:
        The verbatim text of the configuration block, joined with ``\n``.

    Raises:
        ValueError: If either marker is missing or they appear out of order.
    """
    lines: List[str] = source_text.splitlines()

    begin_idx: int | None = None
    end_idx: int | None = None
    for i, line in enumerate(lines):
        stripped: str = line.strip()
        if begin_idx is None and stripped == CONFIG_BEGIN_MARKER:
            begin_idx = i
        elif begin_idx is not None and stripped == CONFIG_END_MARKER:
            end_idx = i
            break

    if begin_idx is None or end_idx is None:
        raise ValueError(
            f"Config markers not found in '{source_label}'. "
            f"Expected '{CONFIG_BEGIN_MARKER}' and '{CONFIG_END_MARKER}'."
        )

    return "\n".join(lines[begin_idx + 1 : end_idx])


def _notebook_path(ip: Any) -> str | None:
    """Return the notebook file path from the IPython kernel namespace, or None.

    Tries the known frontend-specific variables in order:
      * ``__vsc_ipynb_file__``  – VS Code / Pylance Jupyter extension
      * ``__session__``         – JupyterLab ≥ 4 kernel session path

    Returns None when running in an environment that doesn't expose a path
    (classic Notebook, Colab, plain IPython console, etc.).
    """
    for var in ("__vsc_ipynb_file__", "__session__"):
        val = ip.user_ns.get(var)
        if val:
            return str(val)
    return None


def _resolve_config_block() -> Tuple[str, str]:
    """Return ``(config_text, source_label)`` for the running configuration.

    Resolution order:

    1. **Jupyter / IPython kernel** – walks ``In`` history in reverse and
       takes the most-recent cell that contains both CONFIG markers.
       This handles the common case where the analyst edits and re-runs
       configuration cells; the latest version always wins.
       Label is the notebook path when detectable, otherwise ``"<Jupyter cell>"``.

    2. **Plain script / imported module** – reads ``__file__`` from the
       module's own globals with :func:`extract_config_block`.  Covers
       ``python script.py``, scheduled jobs, and ``%run script.py`` (where
       ``In`` contains no CONFIG markers). Label is the resolved file path.

    The text is what the source *says*; a value changed afterwards (e.g. in a
    later notebook cell) is captured by :func:`_resolved_settings_lines`.

    Raises:
        RuntimeError: If neither source can be located.
        ValueError: If the source lacks the CONFIG markers.
        OSError: If the script file cannot be read.
    """
    # --- 1. IPython / Jupyter kernel ---
    # IPython registers itself in sys.modules when a kernel starts; avoid a
    # direct import so ty doesn't flag an unresolved-import for a dep that is
    # intentionally optional.  get_ipython() returns None outside a live kernel.
    _ipython = sys.modules.get("IPython")
    ip = _ipython.get_ipython() if _ipython is not None else None  # type: ignore[attr-defined]

    if ip is not None:
        history: List[str] = ip.user_ns.get("In", [])
        for cell in reversed(history):
            if CONFIG_BEGIN_MARKER in cell and CONFIG_END_MARKER in cell:
                label: str = _notebook_path(ip) or "<Jupyter cell>"
                return extract_config_block_from_text(cell, label), label

    # --- 2. Plain script / imported module ---
    file_attr: str | None = globals().get("__file__")
    if file_attr is not None:
        source_path: Path = Path(file_attr).resolve()
        return extract_config_block(source_path), str(source_path)

    raise RuntimeError(
        "Cannot locate script source for the run log: __file__ is not defined "
        "and no Jupyter cell containing the config markers was found in In[]. "
        "Run the cell containing the CONFIGURATION block before writing output."
    )


def _resolved_settings_lines(config_text: str) -> List[str]:
    """Return ``NAME = repr(value)`` for each setting the CONFIG block assigns.

    Values come from this module's globals at the time of the call, so they
    are the settings the run actually used, even when one was changed after
    the CONFIGURATION source was written (in a later notebook cell, by a
    test, or by a caller that sets module attributes before ``main()``).
    """
    try:
        tree: ast.Module = ast.parse(config_text)
    except SyntaxError as exc:
        return [f"(could not parse setting names from the CONFIGURATION block: {exc})"]
    names: List[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets: List[ast.expr] = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        names += [t.id for t in targets if isinstance(t, ast.Name) and t.id not in names]
    module_globals: Dict[str, Any] = globals()
    return [
        f"{name} = {module_globals[name]!r}"
        if name in module_globals
        else f"{name} = <not defined at run time>"
        for name in names
    ]


def _hash_file_sha256(path: Path) -> str | None:
    """Return the SHA-256 hex digest of *path*'s contents, or None if unreadable."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def write_run_log(
    output_file: Path,
    *,
    log_path: Path | None = None,
    stop_ids_file: Path | None = None,
    effective_stop_ids: Sequence[int | str] | None = None,
) -> bool:
    """Write a sidecar .txt log of the configuration block for recordkeeping.

    The log is saved next to ``output_file`` with the same stem and a
    ``_runlog.txt`` suffix, unless ``log_path`` says otherwise. It captures the
    CONFIGURATION section of this script verbatim — text between
    :data:`CONFIG_BEGIN_MARKER` and :data:`CONFIG_END_MARKER` — with comments
    and whitespace preserved, followed by a RESOLVED SETTINGS section listing
    the value each setting actually had when the run happened. The source
    block alone can be stale (a notebook user may change ``ROUTES`` in a later
    cell); the resolved section cannot.

    When ``stop_ids_file`` is given, an additional section pins the file's
    SHA-256 hash and the full resolved ``STOP_IDS`` list. The CONFIG block
    only records the file's *path*; the file's contents can be edited later,
    so without this section an old run log couldn't prove which stop IDs a
    past run actually used.

    Source resolution: see :func:`_resolve_config_block`.

    The run log is a **required** deliverable for every output workbook
    produced by this script. If ``REQUIRE_RUN_LOG`` is ``True`` (the default),
    the caller should treat a ``False`` return as a fatal error and abort.

    Args:
        output_file: Path to the Excel workbook this run produced (recorded
            in the log as the output).
        log_path: Where to write the log. Defaults to the sidecar next to
            ``output_file``; :func:`run_data_request` passes a staging path so the
            log and workbook are published together.
        stop_ids_file: The ``STOP_IDS_FILE`` config value, if set.
        effective_stop_ids: The resolved STOP_IDS list actually used for this
            run (from :func:`resolve_stop_ids`).

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    if log_path is None:
        log_path = output_file.with_name(f"{output_file.stem}_runlog.txt")

    try:
        config_text, source_label = _resolve_config_block()
    except (OSError, ValueError, RuntimeError) as exc:
        logging.error("Could not extract config block for run log: %s", exc)
        return False

    lines: List[str] = [
        "=" * 72,
        "RIDERSHIP PROCESSING RUN LOG",
        "=" * 72,
        f"Run timestamp:   {datetime.now().isoformat(timespec='seconds')}",
        f"Output workbook: {output_file}",
        f"Source script:   {source_label}",
        "",
        "-" * 72,
        "CONFIGURATION (verbatim from source)",
        "-" * 72,
        config_text,
        "",
        "-" * 72,
        "RESOLVED SETTINGS (values in effect when the run happened; where these",
        "differ from the block above, these are what produced the output)",
        "-" * 72,
        *_resolved_settings_lines(config_text),
    ]
    if effective_stop_ids is not None:
        resolved_filter: List[str] = normalize_id_list(effective_stop_ids)
        lines.append(
            f"Effective STOP_IDS filter (n={len(resolved_filter)}): "
            + (", ".join(resolved_filter) if resolved_filter else "(none: all stops kept)")
        )

    if stop_ids_file is not None:
        file_hash: str | None = _hash_file_sha256(stop_ids_file)
        resolved_ids: List[int | str] = list(effective_stop_ids) if effective_stop_ids else []
        ids_repr: str = ", ".join(str(i) for i in resolved_ids) if resolved_ids else "(none)"
        lines += [
            "",
            "-" * 72,
            "STOP_IDS_FILE SNAPSHOT (the CONFIG block above only records the path;",
            "this section pins what was actually read, so later edits to the file",
            "don't retroactively change what this log proves)",
            "-" * 72,
            f"STOP_IDS_FILE:        {stop_ids_file}",
            f"STOP_IDS_FILE SHA256: {file_hash or '<unreadable at log time>'}",
            f"Resolved STOP_IDS (n={len(resolved_ids)}): {ids_repr}",
        ]

    lines.append("=" * 72)

    try:
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logging.debug("Run log written to '%s'.", log_path)
        return True
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False


def publish_outputs(staged_workbook: Path, output_file: Path, staged_log: Path | None) -> None:
    """Move a staged workbook (and its run log, if any) into place.

    The workbook is replaced first: if that fails (most often because the
    old workbook is open in Excel) nothing has changed on disk. ``os.replace``
    within one folder is atomic, so a reader never sees a half-written file.

    Args:
        staged_workbook: Finished workbook in the staging folder.
        output_file: Final workbook path; its sidecar log sits next to it.
        staged_log: Finished run log in the staging folder, or None when the
            log could not be written and ``REQUIRE_RUN_LOG`` is False. A log
            left by an earlier run is then deleted, since it would describe
            different settings.

    Raises:
        DataRequestError: If the workbook cannot be replaced, or the required
            run log cannot be (the new workbook is then removed again so it is
            never left without its log).
    """
    log_path: Path = output_file.with_name(f"{output_file.stem}_runlog.txt")
    try:
        os.replace(staged_workbook, output_file)
    except OSError as exc:
        raise DataRequestError(
            f"Could not save '{output_file}': {exc}. If the workbook is open in Excel, "
            "close it and rerun."
        ) from exc
    try:
        if staged_log is not None:
            os.replace(staged_log, log_path)
        else:
            log_path.unlink(missing_ok=True)
    except OSError as exc:
        if staged_log is not None and REQUIRE_RUN_LOG:
            output_file.unlink(missing_ok=True)
            raise DataRequestError(
                f"Could not save run log '{log_path}' ({exc}); removed '{output_file}' "
                "so it is not left without a configuration record."
            ) from exc
        logging.warning("Could not update run log '%s': %s", log_path, exc)
    logging.info("The processed file has been saved as '%s'.", output_file)
    if staged_log is not None:
        logging.info("Run log saved to '%s'.", log_path)


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:  # noqa: D401 – imperative mood is OK for main entry point
    """Run the full read → filter → aggregate → (enrich) → write pipeline.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    _DEFAULT_INPUT = r"Path\To\Your\RIDERSHIP_BY_ROUTE_AND_STOP_(ALL_TIME_PERIODS).XLSX"
    _DEFAULT_OUTPUT_DIR = r"Path\To\Output\Folder"
    if str(INPUT_FILE_PATH) == _DEFAULT_INPUT or (
        OUTPUT_DIR is not None and str(OUTPUT_DIR) == _DEFAULT_OUTPUT_DIR
    ):
        logging.warning(
            "File paths are still set to their defaults. Update INPUT_FILE_PATH and "
            "OUTPUT_DIR in the CONFIGURATION section before running."
        )
        return 2

    if GTFS_JOIN_KEY not in {"stop_id", "stop_code"}:
        logging.error(
            "GTFS_JOIN_KEY must be 'stop_id' or 'stop_code'; got '%s'.",
            GTFS_JOIN_KEY,
        )
        return 1

    try:
        return run_data_request()
    except DataRequestError as exc:
        logging.error("%s", exc)
        return 1


def run_data_request() -> int:
    """Run the pipeline with the current CONFIGURATION; called by :func:`main`.

    Returns:
        0 on success, 1 when the required run log could not be written.

    Raises:
        DataRequestError: On an expected failure (missing or invalid input,
            unwritable output, an output path on the input file); :func:`main`
            logs it and returns 1.
    """
    # Resolve the effective STOP_IDS filter: STOP_IDS_FILE (if set) takes
    # precedence over the inline STOP_IDS list.
    effective_stop_ids: List[str] = resolve_stop_ids(STOP_IDS, STOP_IDS_FILE)

    input_file: Path = INPUT_FILE_PATH

    # Build output file path
    base_name: str = input_file.stem
    output_fname: str = f"{base_name}{OUTPUT_FILE_SUFFIX}{OUTPUT_FILE_EXTENSION}"
    output_dir: Path = OUTPUT_DIR if OUTPUT_DIR else input_file.parent
    output_file: Path = output_dir / output_fname
    if output_file.resolve() == input_file.resolve():
        raise DataRequestError(
            f"The output path is the input file ({input_file}), which is never overwritten. "
            "Set OUTPUT_DIR to another folder or OUTPUT_FILE_SUFFIX to a non-empty value."
        )

    # Read (ID columns as text, normalized before any filtering) and validate
    ridership_df: pd.DataFrame = normalize_identifiers(read_excel_file(input_file))
    verify_required_columns(ridership_df, REQUIRED_COLUMNS)
    validate_identifiers(ridership_df)
    stop_names: pd.Series = canonical_stop_names(ridership_df)

    # Apply route filters first so the route-level analysis denominator covers
    # every stop on each kept route, then narrow further by STOP_IDS.
    route_filtered_data: pd.DataFrame = filter_data(
        ridership_df,
        routes=ROUTES,
        routes_exclude=ROUTES_EXCLUDE,
    )
    filtered_data: pd.DataFrame = filter_data(route_filtered_data, stop_ids=effective_stop_ids)

    # Build & log selection-vs-system summary (filtered rows vs. full input)
    selection_summary: pd.DataFrame = build_selection_summary(ridership_df, filtered_data)

    # Log missing optional STOP_IDS
    log_missing_stop_ids(effective_stop_ids, filtered_data["STOP_ID"])

    # Aggregate + format. final_filtered is a (possibly rounded) copy for the
    # "Original" sheet; filtered_data keeps full precision for other summaries.
    final_filtered, aggregated_peaks, all_time_aggregated = process_aggregations(
        filtered_data, stop_names=stop_names
    )

    # Optional GTFS enrichment
    clean_stops: pd.DataFrame | None = None
    gtfs_stops: pd.DataFrame | None = None
    if GTFS_PATH is not None:
        gtfs_stops = load_gtfs_stops(GTFS_PATH)
        logging.info(
            "Loaded GTFS: %d stops; joining ridership STOP_ID against GTFS '%s'.",
            len(gtfs_stops),
            GTFS_JOIN_KEY,
        )
        all_time_aggregated = enrich_with_gtfs(all_time_aggregated, gtfs_stops, GTFS_JOIN_KEY)
        aggregated_peaks = {
            period: enrich_with_gtfs(df_agg, gtfs_stops, GTFS_JOIN_KEY)
            for period, df_agg in aggregated_peaks.items()
        }
        # Sum unrounded rows, then round: summing rounded rows drifts from
        # the "All Time Periods" totals (two 0.14s → 0.2 instead of 0.3).
        clean_stops = build_clean_stops_sheet(filtered_data, gtfs_stops, GTFS_JOIN_KEY)

    # Optional route-level analysis. When STOP_IDS is set, restrict the sheet
    # to routes that actually serve at least one filtered stop — otherwise the
    # output would list every route in route_filtered_data, including ones the
    # user's stop selection has nothing to do with. Within each kept route,
    # all stops are still included so the comparison stays meaningful, and
    # STOP_IDS only drives the "In Filter" column.
    route_analysis: pd.DataFrame | None = None
    if EXPORT_ROUTE_LEVEL_ANALYSIS:
        route_scope: pd.DataFrame = route_filtered_data.copy()
        route_scope["ROUTE_NAME"] = route_scope["ROUTE_NAME"].astype(str).str.strip()
        if effective_stop_ids:
            relevant_routes: set[str] = set(
                filtered_data["ROUTE_NAME"].astype(str).str.strip().unique()
            )
            route_scope = route_scope[route_scope["ROUTE_NAME"].isin(relevant_routes)]
        route_analysis = build_route_level_analysis(
            route_scope,
            stop_ids_filter=effective_stop_ids,
            gtfs_stops=gtfs_stops,
            gtfs_join_key=GTFS_JOIN_KEY,
            stop_names=stop_names,
        )

    # Write the workbook and its run log into a staging folder inside the
    # output folder, then publish both, so a failed required log never leaves
    # an untraced workbook behind (and never clobbers the previous pair).
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        staging = tempfile.TemporaryDirectory(prefix=".data_request_", dir=output_dir)
    except OSError as exc:
        raise DataRequestError(f"Could not write to output folder '{output_dir}': {exc}") from exc
    with staging as staging_dir:
        staged_workbook: Path = Path(staging_dir) / output_file.name
        write_to_excel(
            staged_workbook,
            final_filtered,
            aggregated_peaks,
            all_time_aggregated,
            selection_summary=selection_summary,
            clean_stops=clean_stops,
            route_analysis=route_analysis,
        )

        # Sidecar run log — required by default so outputs are always traceable.
        staged_log: Path | None = Path(staging_dir) / f"{output_file.stem}_runlog.txt"
        if not write_run_log(
            output_file,
            log_path=staged_log,
            stop_ids_file=STOP_IDS_FILE,
            effective_stop_ids=effective_stop_ids,
        ):
            if REQUIRE_RUN_LOG:
                logging.error(
                    "Run log could not be written, so no workbook was saved. Set "
                    "REQUIRE_RUN_LOG = False to save the workbook without a log when "
                    "a sidecar file is genuinely impossible."
                )
                return 1
            staged_log = None

        publish_outputs(staged_workbook, output_file, staged_log)

    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
