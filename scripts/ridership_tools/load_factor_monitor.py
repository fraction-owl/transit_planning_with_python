"""Flag bus trips that exceed route-specific load-factor thresholds.

This module reads raw trip-level ridership data, calculates load factors,
applies optional route filters, classifies trips by service period, and flags
load-factor violations.  It then exports:

- A combined CSV (machine-readable).
- A combined single-sheet Excel file (quick inspection).
- Per-route Excel workbooks (one sheet per direction).
- A plain-text violation log (optional).

Typical use cases
- Operational load monitoring.
- Trip screening for planner review. A flag alone cannot establish peak-hour compliance.
- Automated route-level reporting.

Outputs
-------
All outputs are written to ``OUTPUT_DIR`` (created if it does not exist):

- ``<input stem>_processed.csv`` -- combined trip-level table with load factors
  and violation flags (machine-readable). ``LOAD_FACTOR_VIOLATION`` is
  ``TRUE``, ``FALSE``, or ``UNKNOWN`` for a trip with a blank ``MAX_LOAD``; it
  compares the unrounded load factor, so ``DECIMAL_PLACES`` affects display only.
- ``<input stem>_processed.xlsx`` (``OUTPUT_FILE``) -- the same table as a
  single-sheet workbook for quick inspection.
- ``<ROUTE_NAME>.xlsx`` -- one workbook per route, with one sheet per
  direction.
- ``<output stem>_violations_log.txt`` (``VIOLATION_LOG_FILE``) -- plain-text
  violation log, written when ``WRITE_VIOLATION_LOG`` is True.
- ``<output stem>_runlog.txt`` -- sidecar run log capturing the verbatim
  CONFIGURATION block.

Typical usage
-------------
Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
Pro's Python window, or a Jupyter notebook. Supply one Statistics by Route and
Trip .xlsx detail sheet for the reporting period. Keep the column names in
row 1, one row per reported trip and no totals or repeated rows. Use Excel
times or HH:MM[:SS] and preserve route names as text. The calculation uses
MAX_LOAD, which can be an aggregate. A row does not establish a service date.

Set BUS_CAPACITY to seats per bus. Set EXPRESS_ROUTES_FILE to a text file of
ROUTE_NAME values or leave it blank and edit LOWER_LIMIT_ROUTES. Edit both
limits here to use agency-specific screening thresholds.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import os
import zipfile
from pathlib import Path
from typing import Final

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

INPUT_FILE: Final[str] = r"File\Path\To\Your\STATISTICS_BY_ROUTE_AND_TRIP.XLSX"

# Folder where all outputs (CSV, Excel workbooks, logs) are written.
# It is created if it does not already exist.
OUTPUT_DIR: Final[str] = r"Path\To\Your\Output_Folder"

OUTPUT_FILE: Final[str] = os.path.join(OUTPUT_DIR, Path(INPUT_FILE).stem + "_processed.xlsx")
BUS_CAPACITY: Final[int] = 39  # Seated passengers only. Check this agency-wide assumption.

# Optional UTF-8 text file, one ROUTE_NAME per line. Use # for comments.
# When set, this replaces the manual express list. All other routes use the local limit.
EXPRESS_ROUTES_FILE: Final[str] = ""
LOWER_LIMIT_ROUTES: Final[list[str]] = []  # Express
LOWER_LOAD_FACTOR_LIMIT: Final[float] = 1.0
HIGHER_LOAD_FACTOR_LIMIT: Final[float] = 1.25

# Provide these as lists of route strings.
# Leave them empty if you do not want any filtering.
FILTER_IN_ROUTES: list[str] = []  # e.g. ["101", "202"]
FILTER_OUT_ROUTES: list[str] = []  # e.g. ["105", "106"]

# Specify how many decimals to round the LOAD_FACTOR to. Display only:
# violations are judged on the unrounded load factor.
DECIMAL_PLACES: Final[int] = 4

WRITE_VIOLATION_LOG: Final[bool] = True
VIOLATION_LOG_FILE: Final[str] = OUTPUT_FILE.replace(".xlsx", "_violations_log.txt")

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# When True, a failed run-log write aborts the script so the analyst is never
# left with an output workbook that lacks a matching configuration record.
REQUIRE_RUN_LOG: bool = True

# === END CONFIG ===

# The planning runner resolves route lists against GTFS before starting this script.
GTFS_SHORT_NAMES: list[str] | None = None

# =============================================================================
# FUNCTIONS
# =============================================================================


def load_data(input_file: str) -> pd.DataFrame:
    """Load required columns from an Excel file.

    Args:
    ----------
    input_file :
        Absolute or relative path to ``STATISTICS_BY_ROUTE_AND_TRIP.XLSX`` or
        a similar ridership file.

    Returns:
    -------
    pandas.DataFrame
        A DataFrame containing *only* the columns needed for downstream
        processing.

    Raises:
    ------
    FileNotFoundError
        If *input_file* does not exist.
    ValueError
        If the expected columns are missing.
    """
    # Route names are IDs, not numbers: read them as text so a numeric cell (101)
    # matches the configured "101" and text IDs keep any leading zeros.
    with pd.ExcelFile(input_file, engine="openpyxl") as workbook:
        if len(workbook.sheet_names) != 1:
            raise ValueError("Keep one detail sheet only. Remove summary sheets and totals.")
        data_frame = workbook.parse(0, dtype={"ROUTE_NAME": str}, keep_default_na=False)
    selected_columns = [
        "SERIAL_NUMBER",
        "ROUTE_NAME",
        "DIRECTION_NAME",
        "TRIP_START_TIME",
        "BLOCK",
        "MAX_LOAD",
        "MAX_LOAD_P",
        "ALL_RECORDS_MAX_LOAD",
    ]
    missing = sorted(set(selected_columns) - set(data_frame))
    if missing:
        raise ValueError(
            f"Put the Statistics by Route and Trip headers in row 1. Missing {missing}."
        )
    selected_columns.extend(c for c in ("TRIP_NUMBER", "TRIPS_COUNT") if c in data_frame)
    data = data_frame[selected_columns].copy()
    for column in ("SERIAL_NUMBER", "ROUTE_NAME", "DIRECTION_NAME"):
        blank = data[column].isna() | data[column].astype(str).str.strip().eq("")
        if blank.any():
            raise ValueError(
                f"Fill {column} in row {int(blank.idxmax()) + 2} or remove the non-detail row."
            )
    directions = data["DIRECTION_NAME"].astype(str)
    bad_title = directions.str.contains(r"[\\/*?:\[\]]") | (directions.str.len() > 31)
    if bad_title.any():
        raise ValueError(
            f"Use a valid Excel sheet name (up to 31 characters) for DIRECTION_NAME "
            f"in row {int(bad_title.idxmax()) + 2}."
        )
    duplicates = data.duplicated(keep=False)
    if duplicates.any():
        raise ValueError(f"Remove repeated detail rows. Check row {int(duplicates.idxmax()) + 2}.")
    times = []
    for row, value in enumerate(data["TRIP_START_TIME"], 2):
        if isinstance(value, dt.datetime):
            value = value.time()
        if not isinstance(value, dt.time):
            try:
                value = dt.time.fromisoformat(str(value).strip())
            except ValueError as exc:
                raise ValueError(
                    f"Set TRIP_START_TIME in row {row} to an Excel time or HH:MM[:SS]."
                ) from exc
        times.append(value)
    data["TRIP_START_TIME"] = pd.Series(times, index=data.index)
    return data


def assign_service_period(ts: pd.Timestamp | dt.time) -> str:
    """Map a trip’s start time to a service-period label.

    Args:
        ts: A pandas/NumPy time-like scalar (``pd.Timestamp``, ``datetime.time``,
            or ``None``/``NaT``).

    Returns:
        One of the seven period strings shown in the table below.
    """
    hour = ts.hour
    if 4 <= hour < 6:
        return "AM Early"
    elif 6 <= hour < 9:
        return "AM Peak"
    elif 9 <= hour < 15:
        return "Midday"
    elif 15 <= hour < 18:
        return "PM Peak"
    elif 18 <= hour < 21:
        return "PM Late"
    elif 21 <= hour < 24:
        return "PM Nite"
    else:
        return "Other"


def normalize_route_name(value: object) -> object:
    """Return a route designator as trimmed text, so 101, 101.0 and "101" all match.

    Text keeps its leading zeros (``"007"`` stays ``"007"``); only a number
    holding a whole value loses its decimal part. Missing values pass through.

    Args:
        value: A route name from the source data or a configured route list.

    Returns:
        The route name as a string, or the missing value unchanged.
    """
    if value is None or value is pd.NA or (isinstance(value, float) and math.isnan(value)):
        return value
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _normalized_routes(routes: list) -> set[object]:
    """Normalize a configured route list with :func:`normalize_route_name`."""
    return {normalize_route_name(route) for route in routes}


def express_routes() -> list[str]:
    """Read the optional short-name list once per report, preserving leading zeros."""
    if not EXPRESS_ROUTES_FILE:
        return LOWER_LIMIT_ROUTES
    lines = Path(EXPRESS_ROUTES_FILE).read_text(encoding="utf-8-sig").splitlines()
    return [name for line in lines if (name := line.partition("#")[0].strip())]


def process_data(
    data_frame: pd.DataFrame,
    bus_capacity: int,
    filter_in_routes: list,
    filter_out_routes: list,
    decimals: int,
) -> pd.DataFrame:
    """Transform raw ridership data into an analysis-ready DataFrame.

    The transformation pipeline:

        1. Normalize ``ROUTE_NAME`` to text, then apply `filter_in_routes` and
           `filter_out_routes`.
        2. Add column ``SERVICE_PERIOD``.
        3. Compute ``LOAD_FACTOR`` and flag ``LOAD_FACTOR_VIOLATION`` from the
           unrounded ratio (``UNKNOWN`` where ``MAX_LOAD`` is blank), then
           round ``LOAD_FACTOR`` for display.
        4. Add ``ROUTE_LIMIT_TYPE``.
        5. Sort rows by descending ``LOAD_FACTOR``.

    Args:
        data_frame (pd.DataFrame):
            Raw trip-level ridership data.
        bus_capacity (int):
            Agency-wide number of seats per bus.
        filter_in_routes (list[str]):
            If truthy, **keep only** routes whose short name appears here.
        filter_out_routes (list[str]):
            If truthy, **drop** routes whose short name appears here.
        decimals (int):
            Number of decimal places to retain for ``LOAD_FACTOR``.

    Returns:
        pandas.DataFrame:
            A fully processed and neatly sorted DataFrame.
    """
    if type(bus_capacity) is not int or bus_capacity <= 0:
        raise ValueError("Set BUS_CAPACITY to a positive whole number of seats.")
    for limit in (LOWER_LOAD_FACTOR_LIMIT, HIGHER_LOAD_FACTOR_LIMIT):
        if not math.isfinite(limit) or limit <= 0:
            raise ValueError("Set both load factor limits to positive finite numbers.")

    # Use short names consistently for classification and exclusions.
    data_frame = data_frame.copy()
    data_frame["ROUTE_NAME"] = data_frame["ROUTE_NAME"].map(normalize_route_name)
    if GTFS_SHORT_NAMES is not None:
        unmatched = ~data_frame["ROUTE_NAME"].isin(GTFS_SHORT_NAMES)
        if unmatched.any():
            route = data_frame.loc[unmatched, "ROUTE_NAME"].iloc[0]
            raise ValueError(
                f"ROUTE_NAME {route!r} does not match a GTFS route_short_name. "
                "Check the workbook and feed."
            )
    if filter_in_routes:
        data_frame = data_frame[
            data_frame["ROUTE_NAME"].isin(_normalized_routes(filter_in_routes))
        ].copy()
    if filter_out_routes:
        data_frame = data_frame[
            ~data_frame["ROUTE_NAME"].isin(_normalized_routes(filter_out_routes))
        ].copy()

    if data_frame.empty:
        raise ValueError("No trip rows remain. Check the detail sheet and route filters.")
    unsafe = data_frame["ROUTE_NAME"].str.contains(r'[<>:"/\\|?*]', na=True)
    if unsafe.any():
        raise ValueError("Use nonblank ROUTE_NAME values that are safe workbook filenames.")
    raw = data_frame["MAX_LOAD"]
    blank = raw.isna() | raw.astype(str).str.strip().eq("")
    loads = pd.to_numeric(raw, errors="coerce").astype(float)
    invalid = ~blank & (~loads.map(math.isfinite) | (loads < 0))
    if invalid.any():
        raise ValueError(
            f"Fix MAX_LOAD in row {int(invalid.idxmax()) + 2}. "
            "Use a nonnegative number or leave unknown loads blank."
        )

    data_frame["MAX_LOAD"] = loads
    data_frame["SERVICE_PERIOD"] = data_frame["TRIP_START_TIME"].apply(assign_service_period)
    express = data_frame["ROUTE_NAME"].isin(_normalized_routes(express_routes()))
    data_frame["SERVICE_CLASS"] = express.map({True: "Express", False: "Local"})
    data_frame["ROUTE_LIMIT_TYPE"] = express.map({True: "LOW", False: "HIGH"})
    limits = express.map({True: LOWER_LOAD_FACTOR_LIMIT, False: HIGHER_LOAD_FACTOR_LIMIT})
    data_frame["LOAD_FACTOR_LIMIT"] = limits
    data_frame["BUS_SEATS"] = bus_capacity
    # Compare before rounding. A missing measurement is never a pass.
    factors = loads / bus_capacity
    flags = (factors > limits).map({True: "TRUE", False: "FALSE"})
    data_frame["LOAD_FACTOR_VIOLATION"] = flags.mask(blank, "UNKNOWN")
    data_frame["LOAD_FACTOR"] = factors.round(decimals)
    if blank.any():
        logging.warning("%d trip(s) have no MAX_LOAD. Review UNKNOWN rows.", blank.sum())

    # Sort by 'LOAD_FACTOR' in descending order
    return data_frame.sort_values(by="LOAD_FACTOR", ascending=False)


def create_route_workbooks(data_frame: pd.DataFrame) -> None:
    """Generate one Excel workbook per route, with sheets per direction.

    Workbooks are written to the directory containing :pydata:`OUTPUT_FILE`,
    which is :pydata:`OUTPUT_DIR` in a normal run.

    Parameters:
    ----------
    data_frame :
        The processed DataFrame returned by :func:`process_data`.
    """
    # Determine the directory in which to save per-route files
    output_dir = os.path.dirname(OUTPUT_FILE) or "."
    os.makedirs(output_dir, exist_ok=True)

    # Group by each ROUTE_NAME
    for route_name, route_df in data_frame.groupby("ROUTE_NAME", sort=False):
        wb = Workbook()
        default_sheet = wb.active
        if default_sheet:
            wb.remove(default_sheet)

        # Within each route, group by DIRECTION_NAME
        for direction_name, direction_df in route_df.groupby("DIRECTION_NAME", sort=False):
            # Sort trips by TRIP_START_TIME
            direction_df_sorted = direction_df.sort_values(
                by="TRIP_START_TIME", kind="mergesort"
            ).reset_index(drop=True)

            ws = wb.create_sheet(title=str(direction_name))

            # Write header row (bolded)
            headers = list(direction_df_sorted.columns)
            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=1, column=col_idx, value=header)
                cell.font = Font(bold=True)

            # Write each trip row
            for row_idx, (_, row) in enumerate(direction_df_sorted.iterrows(), start=2):
                for col_idx, header in enumerate(headers, start=1):
                    val = row[header]
                    if header == "TRIP_START_TIME":
                        # Preserve time formatting if possible
                        if hasattr(val, "strftime"):
                            cell_val = val
                        elif pd.isna(val):
                            cell_val = ""
                        else:
                            cell_val = val
                        cell = ws.cell(row=row_idx, column=col_idx, value=cell_val)
                        cell.number_format = "hh:mm"
                    else:
                        ws.cell(row=row_idx, column=col_idx, value=val)

            # Adjust column widths based on content
            for idx, col in enumerate(headers, start=1):
                # fillna after astype(str): pandas 3 keeps missing values as NaN
                # through astype(str), and len(NaN) raises TypeError
                content_series = direction_df_sorted[col].astype(str).fillna("")
                max_length = max(content_series.map(len).max(), len(str(col)))
                adjusted_width = max_length + 2
                column_letter = get_column_letter(idx)
                ws.column_dimensions[column_letter].width = adjusted_width

        # Save the workbook named after the route
        filename = f"{route_name}.xlsx"
        file_path = os.path.join(output_dir, filename)
        wb.save(file_path)
        logging.info("Saved workbook: %s", file_path)


def export_to_csv(data_frame: pd.DataFrame, csv_file_path: str) -> None:
    """Write *data_frame* to disk as a CSV.

    Args:
    ----------
    data_frame :
        The DataFrame to export.
    csv_file_path :
        Destination path for the CSV file.  Any existing file is overwritten.
    """
    data_frame.to_csv(csv_file_path, index=False)
    logging.info("Processed file saved to CSV: %s", csv_file_path)


def export_to_excel(data_frame: pd.DataFrame, output_file: str) -> None:
    """Export *data_frame* to a single-sheet Excel workbook.

    Column widths are auto-sized for readability.

    Args:
    ----------
    data_frame :
        The DataFrame to export.
    output_file :
        Destination ``.xlsx`` path.
    """
    with pd.ExcelWriter(output_file, engine="openpyxl") as writer:
        data_frame.to_excel(writer, index=False, sheet_name="Sheet1")
        worksheet = writer.sheets["Sheet1"]

        # Adjust column widths based on the maximum length of the content in each column
        for idx, col in enumerate(data_frame.columns, 1):
            # fillna after astype(str): pandas 3 keeps missing values as NaN
            # through astype(str), and len(NaN) raises TypeError
            series = data_frame[col].astype(str).fillna("")
            max_length = max(series.map(len).max(), len(str(col)))
            adjusted_width = max_length + 2  # Add extra space for clarity
            column_letter = get_column_letter(idx)
            worksheet.column_dimensions[column_letter].width = adjusted_width


def write_violation_log(data_frame: pd.DataFrame, log_file_path: str) -> None:
    """List over-limit rows and missing observations separately, with the applied limits."""
    flags = data_frame["LOAD_FACTOR_VIOLATION"]
    over = int((flags == "TRUE").sum())
    unknown = int((flags == "UNKNOWN").sum())
    summary = (
        f"{over} over limit out of {len(flags) - unknown} measured trip rows. {unknown} unknown."
    )
    columns = [
        "SERIAL_NUMBER",
        "ROUTE_NAME",
        "SERVICE_CLASS",
        "DIRECTION_NAME",
        "TRIP_NUMBER",
        "TRIP_START_TIME",
        "BLOCK",
        "TRIPS_COUNT",
        "MAX_LOAD",
        "BUS_SEATS",
        "LOAD_FACTOR",
        "LOAD_FACTOR_LIMIT",
        "SERVICE_PERIOD",
    ]
    with open(log_file_path, "w", encoding="utf-8", newline="") as log_file:
        log_file.write(summary + "\n")
        log_file.write(
            "Review reported peaks individually. Peak-hour compliance requires separate analysis.\n"
        )
        for flag, title in (
            ("TRUE", "Over limit"),
            ("UNKNOWN", f"{unknown} trip(s) have no MAX_LOAD"),
        ):
            rows = data_frame.loc[flags == flag]
            if not rows.empty:
                log_file.write(f"\n{title}\n")
                rows[[c for c in columns if c in rows]].to_csv(log_file, sep="\t", index=False)
    logging.info("Saved trip review log to %s", log_file_path)


# =============================================================================
# RUN LOG
# =============================================================================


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


def resolve_source_file() -> Path | None:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


def write_run_log(output_file: str, express_names: list[str] | None = None) -> bool:
    """Write a sidecar _runlog.txt alongside *output_file* capturing the config block.

    Returns:
        ``True`` if the log was written successfully, ``False`` otherwise.
    """
    out_path = Path(output_file)
    log_path = out_path.with_name(f"{out_path.stem}_runlog.txt")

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
        "LOAD FACTOR MONITOR RUN LOG",
        "=" * 72,
        f"Run timestamp:   {dt.datetime.now().isoformat(timespec='seconds')}",
        f"Output file:     {output_file}",
        f"Source script:   {source_display}",
        "",
        "-" * 72,
        f"Effective input: {INPUT_FILE}",
        f"Seats: {BUS_CAPACITY}, express limit: {LOWER_LOAD_FACTOR_LIMIT}, "
        f"local limit: {HIGHER_LOAD_FACTOR_LIMIT}",
        f"Express route names in report: {express_names}",
        f"Excluded routes: {FILTER_OUT_ROUTES}, included routes: {FILTER_IN_ROUTES}",
        "CONFIGURATION (verbatim from source)",
        "-" * 72,
        config_text,
        "=" * 72,
    ]

    try:
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logging.info("Run log saved to '%s'.", log_path)
        return True
    except OSError as exc:
        logging.error("Error writing run log: %s", exc)
        return False


# =============================================================================
# MAIN
# =============================================================================


def main(*, validate_only: bool = False) -> int:
    """Run the full ETL pipeline and create all exports.

    Returns:
        Exit code 0 on success, 1 on runtime failure or 2 for invalid inputs.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    _DEFAULT_INPUT = r"File\Path\To\Your\STATISTICS_BY_ROUTE_AND_TRIP.XLSX"
    _DEFAULT_OUTPUT_DIR = r"Path\To\Your\Output_Folder"
    if INPUT_FILE == _DEFAULT_INPUT or OUTPUT_DIR == _DEFAULT_OUTPUT_DIR:
        logging.warning(
            "File paths are still set to their defaults. Update INPUT_FILE and "
            "OUTPUT_DIR in the CONFIGURATION section before running."
        )
        return 2

    try:
        processed_data = process_data(
            load_data(INPUT_FILE), BUS_CAPACITY, FILTER_IN_ROUTES, FILTER_OUT_ROUTES, DECIMAL_PLACES
        )
        for route in processed_data["ROUTE_NAME"].unique():
            path = Path(OUTPUT_DIR) / f"{route}.xlsx"
            if path.resolve() in {Path(INPUT_FILE).resolve(), Path(OUTPUT_FILE).resolve()}:
                raise ValueError(f"Choose a different folder or filename to protect {path.name}.")
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        logging.error("%s | %s", INPUT_FILE, exc)
        return 2
    if validate_only:
        return 0
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # -------------------------------------------------------------------------
    # 1) EXPORT COMBINED CSV (good for programmatic consumption)
    # -------------------------------------------------------------------------
    combined_csv_path = os.path.join(OUTPUT_DIR, Path(INPUT_FILE).stem + "_processed.csv")
    export_to_csv(processed_data, combined_csv_path)

    # -------------------------------------------------------------------------
    # 2) EXPORT COMBINED EXCEL (good for a quick, single-sheet view)
    # -------------------------------------------------------------------------
    export_to_excel(processed_data, OUTPUT_FILE)
    logging.info("Processed file saved to Excel: %s", OUTPUT_FILE)

    # -------------------------------------------------------------------------
    # 3) EXPORT PER-ROUTE EXCEL WORKBOOKS (one .xlsx per route, sheets per direction)
    # -------------------------------------------------------------------------
    create_route_workbooks(processed_data)

    # Review the same flags in the console and the text report.
    over = processed_data["LOAD_FACTOR_VIOLATION"] == "TRUE"
    if over.any():
        logging.warning(
            "%d trip row(s) exceed their load limit. Review the flagged rows.", over.sum()
        )
    if WRITE_VIOLATION_LOG:
        write_violation_log(processed_data, VIOLATION_LOG_FILE)

    express_names = sorted(
        set(processed_data.loc[processed_data["SERVICE_CLASS"] == "Express", "ROUTE_NAME"])
    )
    if not write_run_log(OUTPUT_FILE, express_names) and REQUIRE_RUN_LOG:
        logging.error(
            "Run log could not be written. Set REQUIRE_RUN_LOG = False to "
            "suppress this error when a sidecar file is genuinely impossible."
        )
        return 1

    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
