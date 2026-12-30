"""Process OTP-by-timepoint exports into monthly route/direction/variation deliverables.

Deprecated for new analyses. Use otp_runtime_from_tides.py with --monthly-reports
and --levels route_stop on trips_performed and stop_visits. Keep this script
for archived vendor totals and reproducing the legacy variation reports.

This script reads an OTP-by-timepoint CSV or joined TIDES Parquet file. It treats
each unique (Short Route, Direction, Variation) as its own pattern. It converts the source data to
a monthly grain (YYYY-MM) to avoid relying on potentially meaningless day-level dates in the
export.

Workflow
--------
- Normalize key fields (Short Route, Direction, Variation, Timepoint Order).
- Construct a canonical Year-Month (YYYY-MM) field, row by row:
  - Prefer an existing YYYY-MM column where it is populated.
  - Otherwise derive from Date where parseable, and backfill remaining rows using Month when
    the other dated rows show that month in exactly one year.
- Aggregate to monthly totals per stop (Timepoint Order) and recompute OTP, early, and late
  percentages from the aggregated counts.
- Generate per-variation outputs:
  - Monthly pivot tables of % On Time and Total Counts (rows = Year-Month, columns = stop order).
  - A stop-level summary for the analysis window that retains Timepoint ID/Description as
    context.
  - Optional line plots showing on-time/early/late % across stop order, including a dashed
    reference line for a configurable OTP standard.

Notes:
    - Variations are handled separately because different variants can serve different stops, in
      different orders, or follow different paths.
    - If a route pattern changes mid-year, run separate month windows (start/end month config) to
      avoid mixing incompatible patterns.
    - If the export cannot support a reliable YYYY-MM (no usable YYYY-MM field, no parseable
      dates, and no way to infer year for Month values), the script fails loudly rather than
      guessing.

Outputs
-------
All files land in the output folder (``OUTPUT_DIR`` / ``--outdir``):

- ``<input stem>_processed.csv`` - the long monthly table (one row per route/direction/variation/
  stop/month with recomputed OTP percentages); ``--output`` overrides the path.
- ``variation_index.csv`` - one row per (route, direction, variation) with its total counts,
  row count, and first/last observed month.
- Per variation, files named ``<route>_<direction>_<variation>_n<N>_*``: ``*_pct.csv`` and
  ``*_cnt.csv`` (monthly pivots of % On Time and Total Counts by stop order), ``*_summary.csv``
  (the stop-level summary with Timepoint ID/Description context), ``*_timepoints.csv``
  (timepoint lookup; disable with ``--no-timepoint-lookups``), and ``*_otp_line.png``
  (line plot; disable with ``--no-line-plots``).

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass ``-i/--input`` and ``-d/--outdir``, plus
optional filter flags such as ``-r/--routes`` and ``--start-month``/``--end-month``) and run from
a shell, ArcGIS Pro's Python window, or a Jupyter notebook.
"""

from __future__ import annotations

import argparse
import difflib
import logging
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

CSV_PATH: Path | str = r"Path\To\Your\OTP by Timepoint Aggregated.csv"
OUTPUT_DIR: Path | str = r"Path\To\Your\Output_Folder"

OUT_SUFFIX: str = "_processed"

SHORT_ROUTE_FILTER: List[str] = []  # Add your desired routes, if needed

# When filtering by timepoints, pass **Timepoint Order** values here (integers).
TIMEPOINT_FILTER: List[int] = []

# RDT triples use **Timepoint Order** as the 3rd value (ROUTE,DIRECTION,ORDER)
RDT_FILTER: List[Tuple[str, str, int]] = []

# Optional analysis window (inclusive), formatted "YYYY-MM".
ANALYSIS_START_MONTH: str | None = None
ANALYSIS_END_MONTH: str | None = None

# If not None, keep only the top N variations per (route, direction) by Total Counts.
TOP_VARIATIONS_PER_ROUTE_DIR: int | None = None

ALLOWED_DIRECTIONS: List[str] = [
    "NORTHBOUND",
    "SOUTHBOUND",
    "EASTBOUND",
    "WESTBOUND",
    "LOOP",
]

SORT_TIMEPOINT_ORDER_ASC: bool = True

# OTP standard (percent). Used only for plotting reference line.
OTP_STANDARD_PCT: float = 85.0

WRITE_TIMEPOINT_LOOKUPS: bool = True

GENERATE_LINE_PLOTS: bool = True
PLOT_DPI: int = 160

# TIDES-specific configuration
OTP_EARLY_MIN: int = -1
OTP_LATE_MIN: int = 5  # Inclusive, consistent with otp_runtime_from_tides.py

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

# TIDES columns read as text, so route "007" keeps its zeros and direction 0 stays "0".
TIDES_TEXT_COLUMNS: Tuple[str, ...] = (
    "route_id",
    "direction_id",
    "pattern_id",
    "stop_id",
    "timepoint",
)

# Values of the TIDES timepoint column that mean TRUE (compared without regard to case).
TRUE_TEXT: frozenset[str] = frozenset({"true", "t", "1", "yes", "y"})

# =============================================================================
# ARGUMENTS
# =============================================================================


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


def build_argparser() -> argparse.ArgumentParser:
    """Create and configure the CLI argument parser."""
    p = argparse.ArgumentParser(
        description=(
            "Recalculate OTP percentages, apply optional filters, and output pivot+summary tables."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "-i", "--input", default=CSV_PATH, help="Path to the input CSV or joined TIDES Parquet."
    )
    p.add_argument(
        "-t",
        "--timepoints",
        nargs="*",
        default=TIMEPOINT_FILTER,
        type=int,
        metavar="TIMEPOINT_ORDER",
        help="Timepoint Order values to keep (integers).",
    )
    p.add_argument(
        "-r",
        "--routes",
        nargs="*",
        default=SHORT_ROUTE_FILTER,
        metavar="SHORT_ROUTE",
        help="Short Route codes to keep (the full route_id for TIDES input).",
    )
    p.add_argument(
        "-g",
        "--rdt",
        default="",
        type=str,
        help=(
            "Route,Direction,TimepointOrder triples separated by ';', "
            "e.g. '151,NORTHBOUND,3;152,SOUTHBOUND,5'. Direction is normalized."
        ),
    )
    p.add_argument("-d", "--outdir", default=OUTPUT_DIR, help="Folder for all output files.")
    p.add_argument(
        "-o",
        "--output",
        default=None,
        help="Explicit output CSV path for the long (processed) table.",
    )
    p.add_argument(
        "--start-month",
        default=ANALYSIS_START_MONTH,
        type=str,
        metavar="YYYY-MM",
        help="Inclusive analysis start month (e.g., 2025-01). If omitted, no start bound.",
    )
    p.add_argument(
        "--end-month",
        default=ANALYSIS_END_MONTH,
        type=str,
        metavar="YYYY-MM",
        help="Inclusive analysis end month (e.g., 2025-06). If omitted, no end bound.",
    )
    p.add_argument(
        "--top-variations",
        default=TOP_VARIATIONS_PER_ROUTE_DIR,
        type=int,
        metavar="N",
        help="Keep only the top N variations per (route, direction) by Total Counts.",
    )
    p.add_argument(
        "--no-timepoint-lookups",
        action="store_true",
        help="Disable writing *_timepoints.csv lookup files.",
    )
    p.add_argument(
        "--no-line-plots",
        action="store_true",
        help="Disable writing *_otp_line.png plot files.",
    )
    return p


def parse_rdt_arg(arg: str) -> List[Tuple[str, str, int]]:
    """Parse the `--rdt` option into (route, direction, timepoint_order) triples."""
    if not arg.strip():
        return RDT_FILTER

    triples: List[Tuple[str, str, int]] = []
    for chunk in arg.split(";"):
        parts = [p.strip() for p in chunk.split(",")]
        if len(parts) != 3:
            sys.exit(f"ERROR: bad --rdt chunk '{chunk}'. Use ROUTE,DIRECTION,TIMEPOINT_ORDER.")
        route, direction, order_raw = parts
        try:
            order_val = int(order_raw)
        except ValueError:
            sys.exit(f"ERROR: bad --rdt chunk '{chunk}'. TIMEPOINT_ORDER must be an integer.")
        triples.append((route, direction, order_val))
    return triples


# =============================================================================
# CORE HELPERS
# =============================================================================


def make_short_route(route_str: str) -> str:
    """Return the short code of a CLEVER route label (portion before the first dash, no spaces)."""
    return str(route_str).split("-", 1)[0].replace(" ", "").strip()


def construct_output_path(inp: Path, outdir: str | Path, explicit: str | None) -> Path:
    """Resolve the path for the long-table CSV output."""
    if explicit:
        return Path(explicit)
    suffix = ".csv" if inp.suffix.casefold() == ".parquet" else inp.suffix
    return Path(outdir) / f"{inp.stem}{OUT_SUFFIX}{suffix}"


def normalize_timepoint_order_column(df: pd.DataFrame) -> pd.DataFrame:
    """Validate and normalize the 'Timepoint Order' column to integer values."""
    col = "Timepoint Order"
    if col not in df.columns:
        sys.exit("ERROR: input CSV is missing required column 'Timepoint Order'.")

    coerced = pd.to_numeric(df[col], errors="coerce")
    if coerced.isna().any():
        cols = [col]
        extras = ["Timepoint ID", "Timepoint Description", "Route", "Direction", "Variation"]
        for extra in extras:
            if extra in df.columns:
                cols.append(extra)
        bad = df.loc[coerced.isna(), cols].head(10)
        sys.exit(
            "ERROR: 'Timepoint Order' contains non-numeric values. "
            f"Examples:\n{bad.to_string(index=False)}"
        )

    df[col] = coerced.astype("Int64")
    return df


def normalize_variation_column(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize the 'Variation' column to a stable string label."""
    if "Variation" not in df.columns:
        df["Variation"] = "UNKNOWN"
        return df

    df["Variation"] = (
        df["Variation"]
        .astype("string")
        .fillna("UNKNOWN")
        .map(lambda s: s.strip() if s is not None else "UNKNOWN")
        .replace("", "UNKNOWN")
    )
    return df


def normalize_direction_value(value: str, allowed: List[str]) -> str:
    """Coerce a free-text direction to one of the allowed values."""
    val = (value or "").strip().upper()
    if val in allowed:
        return val

    guess = difflib.get_close_matches(val, allowed, n=1, cutoff=0.6)
    if guess:
        fixed = guess[0]
        logging.warning("Direction normalized: %r → %r", value, fixed)
        return fixed

    logging.warning("Unrecognized direction %r; defaulting to 'LOOP'", value)
    return "LOOP"


def normalize_directions_column(df: pd.DataFrame, allowed: List[str]) -> pd.DataFrame:
    """Normalize the 'Direction' column in place to the allowed list."""
    df["Direction"] = (
        df["Direction"].astype(str).map(lambda s: normalize_direction_value(s, allowed))
    )
    return df


def parse_month_yyyy_mm(value: str) -> pd.Period:
    """Parse a month string in YYYY-MM format into a monthly Period."""
    try:
        return pd.Period(value, freq="M")
    except Exception as exc:  # noqa: BLE001
        sys.exit(f"ERROR: invalid month {value!r}; expected 'YYYY-MM'. {exc}")


def month_name_to_number(value: str) -> int | None:
    """Convert common month tokens to a month number (1-12)."""
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None

    # Accept 'Apr', 'April', '04', '4'
    m_map = {
        "jan": 1,
        "january": 1,
        "feb": 2,
        "february": 2,
        "mar": 3,
        "march": 3,
        "apr": 4,
        "april": 4,
        "may": 5,
        "jun": 6,
        "june": 6,
        "jul": 7,
        "july": 7,
        "aug": 8,
        "august": 8,
        "sep": 9,
        "sept": 9,
        "september": 9,
        "oct": 10,
        "october": 10,
        "nov": 11,
        "november": 11,
        "dec": 12,
        "december": 12,
    }

    low = v.lower()
    if low in m_map:
        return m_map[low]

    # numeric month
    try:
        n = int(low)
    except ValueError:
        return None
    if 1 <= n <= 12:
        return n
    return None


def add_year_month_column(df: pd.DataFrame) -> pd.DataFrame:
    """Add a stable monthly grain column 'Year-Month' (string 'YYYY-MM').

    Each row takes its month from the first source that has one:
      1) An existing 'Year-Month' / 'YearMonth' / 'YYYY-MM' value (already in YYYY-MM)
      2) A parseable 'Date' → Year-Month
      3) 'Month' plus a year inferred from the rows that already have a month --
         only when those rows show that month in exactly one year

    If any row is still without a month, the script fails loudly rather than
    guessing a year.
    """
    ym = pd.Series(pd.NA, index=df.index, dtype="string")

    candidates = ["Year-Month", "YearMonth", "YYYY-MM", "year_month", "yearmonth"]
    for c in candidates:
        if c in df.columns:
            raw = df[c].astype("string").str.strip()
            raw = raw.mask(raw.isin(["", "NaT", "nan", "<NA>"]))
            if raw.notna().any():
                ym = raw.map(
                    lambda s: str(parse_month_yyyy_mm(s)) if pd.notna(s) else pd.NA
                ).astype("string")
                break

    if "Date" in df.columns and ym.isna().any():
        date_parsed = pd.to_datetime(df["Date"], errors="coerce")
        ym = ym.fillna(date_parsed.dt.strftime("%Y-%m").astype("string"))

    missing = ym.isna()
    no_year: List[int] = []
    many_years: List[int] = []
    if missing.any() and "Month" in df.columns:
        years_by_month: Dict[int, set] = {}
        for period in ym.dropna().map(parse_month_yyyy_mm).unique():
            years_by_month.setdefault(int(period.month), set()).add(int(period.year))

        month_num = df.loc[missing, "Month"].map(month_name_to_number)
        for idx, mnum in month_num.items():
            if mnum is None or pd.isna(mnum):
                continue
            years = years_by_month.get(int(mnum), set())
            if len(years) == 1:
                ym.loc[idx] = f"{next(iter(years)):04d}-{int(mnum):02d}"
            elif years:
                many_years.append(int(mnum))
            else:
                no_year.append(int(mnum))

    unresolved = ym.isna()
    if unresolved.any():
        cols = [c for c in ("Date", "Month", "Route", "Direction", "Variation") if c in df.columns]
        bad = df.loc[unresolved, cols].head(10)
        detail = ""
        if no_year:
            detail += f" Month(s) with no dated row to take a year from: {sorted(set(no_year))}."
        if many_years:
            detail += f" Month(s) seen in more than one year: {sorted(set(many_years))}."
        sys.exit(
            f"ERROR: Could not assign a Year-Month to {int(unresolved.sum())} row(s): no "
            "YYYY-MM value, no parseable Date, and no Month whose year is unambiguous."
            f"{detail} Add a YYYY-MM field (recommended) or fix the export. Examples:\n"
            f"{bad.to_string(index=False)}"
        )

    df["Year-Month"] = ym.astype(str)
    return df


def filter_month_range(
    df: pd.DataFrame, start_month: str | None, end_month: str | None
) -> pd.DataFrame:
    """Filter rows by an inclusive month range using the 'Year-Month' column."""
    if start_month is None and end_month is None:
        return df

    period = df["Year-Month"].map(lambda s: parse_month_yyyy_mm(str(s)))

    mask = pd.Series(True, index=df.index)
    if start_month is not None:
        start_p = parse_month_yyyy_mm(start_month)
        mask &= period >= start_p
    if end_month is not None:
        end_p = parse_month_yyyy_mm(end_month)
        mask &= period <= end_p

    dropped = int((~mask).sum())
    if dropped:
        logging.info(
            "Month filter dropped %d rows outside [%s, %s].", dropped, start_month, end_month
        )

    return df.loc[mask].copy()


def filter_basic(df: pd.DataFrame, timepoints: List[int], routes: List[str]) -> pd.DataFrame:
    """Sub-set the DataFrame by Timepoint Order and Short Route."""
    if timepoints:
        df = df[df["Timepoint Order"].isin(timepoints)]
    if routes:
        df = df[df["Short Route"].isin(routes)]
    return df


def filter_rdt(df: pd.DataFrame, triples: List[Tuple[str, str, int]]) -> pd.DataFrame:
    """Return only rows whose (route, direction, timepoint_order) matches `triples`."""
    if not triples:
        return df

    mask = pd.Series(False, index=df.index)
    for r, d, t_ord in triples:
        mask |= (
            (df["Short Route"] == r)
            & (df["Direction"] == d.upper())
            & (df["Timepoint Order"] == t_ord)
        )
    return df[mask]


def infer_timepoint_orders_for_group(group_df: pd.DataFrame, ascending: bool) -> List[int]:
    """Infer the ordered list of Timepoint Order values for a single group."""
    orders = (
        group_df["Timepoint Order"].dropna().astype("Int64").drop_duplicates().astype(int).tolist()
    )
    orders.sort(reverse=not ascending)
    return orders


def build_timepoint_lookup_for_group(group_df: pd.DataFrame) -> pd.DataFrame:
    """Build a lookup table for Timepoint Order → Timepoint ID/Description for one group."""
    if "Timepoint ID" not in group_df.columns:
        group_df = group_df.assign(**{"Timepoint ID": pd.NA})
    if "Timepoint Description" not in group_df.columns:
        group_df = group_df.assign(**{"Timepoint Description": pd.NA})

    cols = ["Timepoint Order", "Timepoint ID", "Timepoint Description", "Total Counts"]
    g = group_df[cols].copy()
    g = g.sort_values("Total Counts", ascending=False)

    lookup = (
        g.drop_duplicates(subset=["Timepoint Order"], keep="first")
        .drop(columns=["Total Counts"])
        .sort_values("Timepoint Order")
        .reset_index(drop=True)
    )
    return lookup


def aggregate_to_month(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate to monthly grain by stop and recompute OTP percentages."""
    group_cols = ["Short Route", "Direction", "Variation", "Year-Month", "Timepoint Order"]

    agg = (
        df.groupby(group_cols, dropna=False)
        .agg(
            **{
                "Sum # On Time": ("Sum # On Time", "sum"),
                "Sum # Early": ("Sum # Early", "sum"),
                "Sum # Late": ("Sum # Late", "sum"),
            }
        )
        .reset_index()
    )

    agg["Total Counts"] = (agg["Sum # On Time"] + agg["Sum # Early"] + agg["Sum # Late"]).astype(
        "Int64"
    )
    denom = agg["Total Counts"].replace(0, pd.NA)

    agg["% On Time"] = (agg["Sum # On Time"] / denom * 100).round(2)
    agg["% Early"] = (agg["Sum # Early"] / denom * 100).round(2)
    agg["% Late"] = (agg["Sum # Late"] / denom * 100).round(2)

    return agg


def filter_top_variations(df_monthly: pd.DataFrame, top_n: int | None) -> pd.DataFrame:
    """Optionally keep only the top N variations per (Short Route, Direction)."""
    if top_n is None:
        return df_monthly

    totals = (
        df_monthly.groupby(["Short Route", "Direction", "Variation"], dropna=False)["Total Counts"]
        .sum()
        .reset_index()
    )
    totals["Rank"] = totals.groupby(["Short Route", "Direction"])["Total Counts"].rank(
        method="first",
        ascending=False,
    )
    keep = totals.loc[totals["Rank"] <= top_n, ["Short Route", "Direction", "Variation"]]
    out = df_monthly.merge(keep, on=["Short Route", "Direction", "Variation"], how="inner")

    dropped = len(df_monthly) - len(out)
    logging.info("Top-variation filter kept %d rows (dropped %d rows).", len(out), dropped)
    return out


def slugify_for_filename(value: str) -> str:
    """Return a filesystem-safe slug for naming output files."""
    v = (value or "").strip()
    if not v:
        return "UNKNOWN"
    v = re.sub(r"\s+", "_", v)
    v = re.sub(r"[^A-Za-z0-9_.-]+", "", v)
    return v or "UNKNOWN"


def save_variation_line_plot(
    summary_df: pd.DataFrame, outpath: Path, dpi: int, otp_standard: float
) -> None:
    """Save a line plot of On-time/Early/Late percentages across stop order."""
    import matplotlib.pyplot as plt  # local import to keep base deps light

    x = summary_df["Timepoint Order"].astype(int)

    plt.figure()
    plt.plot(x, summary_df["AvgOnTime"], marker="o", label="On-time %")
    plt.plot(x, summary_df["AvgEarly"], marker="o", label="Early %")
    plt.plot(x, summary_df["AvgLate"], marker="o", label="Late %")

    plt.axhline(otp_standard, linestyle="--", color="red", label=f"Standard ({otp_standard:.0f}%)")

    plt.xlabel("Timepoint Order")
    plt.ylabel("Percent")
    plt.title("OTP by Stop Order")
    plt.grid(True)
    plt.legend()
    plt.tight_layout()
    plt.savefig(outpath, dpi=dpi)
    plt.close()


def _parquet_frame(
    path: Path, keep_text: bool = False, columns: list[str] | None = None
) -> pd.DataFrame:
    """Read one flat TIDES file directly, preserving the CSV loader's null rules."""
    try:
        from importlib import import_module

        import numpy as np

        pa = import_module("pyarrow")
        pq = import_module("pyarrow.parquet")
    except (ImportError, OSError) as exc:
        raise ValueError(
            f"Reading {path.name} requires PyArrow in this Python environment."
        ) from exc
    try:
        with path.open("rb") as source:
            reader = pq.ParquetFile(source)
            names = reader.schema_arrow.names
            if not all(names) or len(names) != len(set(names)):
                raise ValueError("Blank or duplicate column names")
            if columns == []:
                return pd.DataFrame(columns=names)
            selected = None if columns is None else [c for c in columns if c in names]
            table = reader.read(columns=selected)
            # Convert typed native exports before pandas can round nullable integer IDs.
            if any(field.type != pa.string() for field in table.schema):
                table = table.cast(pa.schema([(c, pa.string()) for c in table.column_names]))
            frame = table.to_pandas(ignore_metadata=True, strings_to_categorical=True)
        # Match the installed CSV parser, including differences across pandas releases.
        from pandas._libs.parsers import STR_NA_VALUES  # ty: ignore[import-not-found]

        missing = {""} if keep_text else STR_NA_VALUES
        # Normalize distinct labels once. A code of -1 selects the final null entry.
        result = {}
        for name in frame.columns:
            column = frame[name]
            if not isinstance(column.dtype, pd.CategoricalDtype):
                result[name] = column.mask(column.isin(missing) | column.isna(), np.nan)
                continue
            labels = column.cat.categories
            lookup = np.empty(len(labels) + 1, dtype=object)
            lookup[:-1] = labels.to_numpy()
            lookup[:-1][labels.isin(missing)] = np.nan
            lookup[-1] = np.nan
            result[name] = lookup[column.cat.codes.to_numpy()]
        return pd.DataFrame(result, copy=False)
    except Exception as exc:
        raise ValueError(f"Could not read Parquet table {path}: {exc}") from exc


def preprocess_tides_data(df: pd.DataFrame) -> pd.DataFrame:
    """Convert TIDES operational data (trips+stops) into the internal analysis format.

    Performs the following:
      1. Keeps scheduled visits.
      2. Keeps only timepoint visits (``timepoint`` TRUE) when the column is present.
      3. Scores departures with arrival fallback for missing times.
      4. Classifies each stop visit as On Time, Early, or Late based on OTP thresholds.
      5. Maps TIDES columns to the script's expected internal column names.
    """
    logging.info("Detected TIDES input format. Preprocessing...")

    # Match the TIDES runtime report for unmarked and non-scheduled visits.
    if "schedule_relationship" in df.columns:
        rel = df["schedule_relationship"].astype("string").fillna("").str.strip().str.casefold()
        df = df.loc[rel.isin(["", "scheduled"])].copy()

    # Score timepoints only; ordinary stops would otherwise enter the timepoint report.
    if "timepoint" in df.columns:
        is_timepoint = (
            df["timepoint"].fillna("").astype(str).str.strip().str.casefold().isin(TRUE_TEXT)
        )
        dropped = int((~is_timepoint).sum())
        df = df.loc[is_timepoint].copy()
        if dropped:
            logging.info("Dropped %d stop visits not marked as timepoints.", dropped)
    else:
        logging.warning("TIDES input has no 'timepoint' column; every stop visit is scored.")

    # Ensure required date/time columns are parsed
    for col in ["schedule_departure_time", "actual_departure_time"]:
        df[col] = pd.to_datetime(df[col], errors="coerce")
        arrival = col.replace("departure", "arrival")
        if arrival in df:
            df[col] = df[col].fillna(pd.to_datetime(df[arrival], errors="coerce"))

    # Calculate deviation in minutes (Actual - Scheduled)
    dev_minutes = (
        df["actual_departure_time"] - df["schedule_departure_time"]
    ).dt.total_seconds() / 60

    # Calculate OTP buckets
    # On Time: OTP_EARLY_MIN <= dev <= OTP_LATE_MIN
    # Early: dev < OTP_EARLY_MIN
    # Late: dev > OTP_LATE_MIN
    on_time_mask = dev_minutes.between(OTP_EARLY_MIN, OTP_LATE_MIN, inclusive="both")
    early_mask = dev_minutes < OTP_EARLY_MIN
    late_mask = dev_minutes > OTP_LATE_MIN

    df["Sum # On Time"] = on_time_mask.astype(int)
    df["Sum # Early"] = early_mask.astype(int)
    df["Sum # Late"] = late_mask.astype(int)

    # Map columns
    # TIDES -> Internal
    # route_id -> Route
    # direction_id -> Direction
    # pattern_id -> Variation
    # scheduled_stop_sequence -> Timepoint Order
    # stop_id -> Timepoint ID (and Description if missing)
    # service_date -> Year-Month (formatted as YYYY-MM)

    # Ensure route/direction exist (assumed joined or present)
    if "route_id" not in df.columns:
        sys.exit("ERROR: TIDES input missing 'route_id' column.")
    if "direction_id" not in df.columns:
        sys.exit("ERROR: TIDES input missing 'direction_id' column.")

    df["Route"] = df["route_id"]
    # Text, so a --rdt direction such as "0" matches however the IDs were read.
    df["Direction"] = df["direction_id"].astype("string").str.strip()
    df["Variation"] = df.get("pattern_id", "UNKNOWN")
    df["Timepoint Order"] = df.get("scheduled_stop_sequence")

    # Handle Timepoint Description
    if "Timepoint Description" not in df.columns:
        # Use stop_name if available, else stop_id
        if "stop_name" in df.columns:
            df["Timepoint Description"] = df["stop_name"]
        else:
            df["Timepoint Description"] = df.get("stop_id", "UNKNOWN")

    df["Timepoint ID"] = df.get("stop_id", "UNKNOWN")

    # Construct Year-Month from service_date
    if "service_date" in df.columns:
        # Parse service_date to ensure it's a datetime then format
        s_date = pd.to_datetime(df["service_date"], errors="coerce")
        df["Year-Month"] = s_date.dt.to_period("M").astype(str)

    # Filter out rows where Timepoint Order or Schedule Time is missing
    # We cannot calculate OTP or aggregate correctly without these.
    # (e.g., 'Added' stops might lack a schedule)
    pre_len = len(df)
    df = df.dropna(subset=["Timepoint Order", "schedule_departure_time"])
    post_len = len(df)
    if pre_len != post_len:
        logging.info(
            "Dropped %d rows missing schedule info or timepoint order.", pre_len - post_len
        )

    # Keep only necessary columns for downstream processing
    # The downstream expects: Route, Direction, Variation, Timepoint Order, Year-Month,
    # Sum # On Time, Sum # Early, Sum # Late, Timepoint ID, Timepoint Description
    cols = [
        "Route",
        "Direction",
        "Variation",
        "Timepoint Order",
        "Year-Month",
        "Sum # On Time",
        "Sum # Early",
        "Sum # Late",
        "Timepoint ID",
        "Timepoint Description",
    ]
    # Filter to cols that exist
    cols = [c for c in cols if c in df.columns]
    return df[cols].copy()


# =============================================================================
# OUTPUT BUILDERS
# =============================================================================


def pivot_monthly_by_stop(
    df_monthly: pd.DataFrame,
    metric: str,
    ascending: bool,
) -> Dict[Tuple[str, str, str], pd.DataFrame]:
    """Monthly pivot per (route, direction, variation)."""
    results: Dict[Tuple[str, str, str], pd.DataFrame] = {}
    group_cols = ["Short Route", "Direction", "Variation"]

    for (route, direction, variation), g in df_monthly.groupby(group_cols):
        cfg_orders = infer_timepoint_orders_for_group(g, ascending=ascending)
        if not cfg_orders:
            logging.warning(
                "[%s %s %s] No Timepoint Order values found; skipped.",
                route,
                direction,
                variation,
            )
            continue

        g = g.assign(
            TPORD=pd.Categorical(
                g["Timepoint Order"].astype("Int64"),
                categories=pd.array(cfg_orders, dtype="int64"),
                ordered=True,
            )
        )

        pivot = g.pivot_table(
            index="Year-Month", columns="TPORD", values=metric, aggfunc="first", observed=False
        )

        missing_cols = [o for o in cfg_orders if o not in pivot.columns]
        if missing_cols:
            pivot[missing_cols] = pd.NA

        pivot = pivot[cfg_orders].sort_index()
        pivot.insert(0, "Year-Month", pivot.index.astype(str))
        pivot = pivot.reset_index(drop=True)

        results[(route, direction, variation)] = pivot

    return results


def summary_route_direction(
    df_monthly: pd.DataFrame,
    df_context: pd.DataFrame,
    ascending: bool,
    group_n: Dict[Tuple[str, str, str], int],
) -> Dict[Tuple[str, str, str], pd.DataFrame]:
    """Stop-level summary for the whole analysis window, per (route, direction, variation)."""
    summaries: Dict[Tuple[str, str, str], pd.DataFrame] = {}
    group_cols = ["Short Route", "Direction", "Variation"]

    for (route, direction, variation), g in df_monthly.groupby(group_cols):
        cfg_orders = infer_timepoint_orders_for_group(g, ascending=ascending)
        if not cfg_orders:
            logging.warning(
                "[%s %s %s] No Timepoint Order values found; skipped.",
                route,
                direction,
                variation,
            )
            continue

        n_total = group_n.get((route, direction, variation), int(g["Total Counts"].sum()))

        summ = (
            g.groupby("Timepoint Order")
            .agg(
                AvgOnTime=("% On Time", "mean"),
                AvgEarly=("% Early", "mean"),
                AvgLate=("% Late", "mean"),
                Count=("Total Counts", "sum"),
            )
            .reindex(cfg_orders)
        )
        summ.index.name = "Timepoint Order"
        out = summ.reset_index()

        ctx = df_context[
            (df_context["Short Route"] == route)
            & (df_context["Direction"] == direction)
            & (df_context["Variation"] == variation)
        ].copy()

        if ctx.empty:
            lookup = out.assign(**{"Timepoint ID": pd.NA, "Timepoint Description": pd.NA})[
                ["Timepoint Order", "Timepoint ID", "Timepoint Description"]
            ]
        else:
            # Build a contextual lookup using group Total Counts as weights
            ctx_tmp = ctx.copy()
            if "Total Counts" not in ctx_tmp.columns:
                # If context df hasn't been aggregated yet, approximate weight
                # from processed sum
                if "Sum # Processed" in ctx_tmp.columns:
                    ctx_tmp["Total Counts"] = pd.to_numeric(
                        ctx_tmp["Sum # Processed"], errors="coerce"
                    ).fillna(0)
                else:
                    ctx_tmp["Total Counts"] = 1
            lookup = build_timepoint_lookup_for_group(ctx_tmp)

        out = out.merge(lookup, on="Timepoint Order", how="left")

        out.insert(0, "Variation", variation)
        out.insert(0, "Direction", direction)
        out.insert(0, "Short Route", route)
        out["N"] = n_total

        summaries[(route, direction, variation)] = out

    return summaries


def build_variation_index(df_monthly: pd.DataFrame) -> pd.DataFrame:
    """Return one row per (route, direction, variation) with n and month bounds."""
    group_cols = ["Short Route", "Direction", "Variation"]
    return (
        df_monthly.groupby(group_cols, dropna=False)
        .agg(
            N=("Total Counts", "sum"),
            Rows=("Total Counts", "size"),
            StartMonth=("Year-Month", "min"),
            EndMonth=("Year-Month", "max"),
        )
        .reset_index()
        .sort_values(["Short Route", "Direction", "N"], ascending=[True, True, False])
    )


# =============================================================================
# MAIN
# =============================================================================


def main(argv: Sequence[str] | None = None) -> int:
    """Entry-point guarded by ``if __name__ == "__main__"``.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = build_argparser()
    args = parser.parse_args(notebook_safe_argv(argv))

    if (
        args.input == r"Path\To\Your\OTP by Timepoint Aggregated.csv"
        and args.outdir == r"Path\To\Your\Output_Folder"
    ):
        logging.warning(
            "CSV_PATH and/or OUTPUT_DIR are still set to placeholder values. "
            "Please update them in the CONFIGURATION section before running."
        )
        return 2

    input_path = Path(args.input)
    if not input_path.exists():
        logging.warning(
            "Input file not found: %s — update CSV_PATH in the CONFIGURATION section "
            "(or pass --input) to your actual OTP by Timepoint Aggregated export before running.",
            input_path,
        )
        logging.info("Completed (no data processed — update CSV_PATH to proceed).")
        return 1

    logging.warning(
        "Legacy timepoint report. For new analyses use otp_runtime_from_tides.py "
        "with --monthly-reports --levels route_stop and the two TIDES tables."
    )
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    if input_path.suffix.casefold() == ".parquet":
        try:
            df_raw = _parquet_frame(input_path)
        except ValueError as exc:
            logging.error("%s", exc)
            return 1
    else:
        df_raw = pd.read_csv(input_path, dtype=dict.fromkeys(TIDES_TEXT_COLUMNS, str))

    # Detect TIDES signature
    tides_signature = ["service_date", "schedule_departure_time", "actual_departure_time"]
    is_tides = all(c in df_raw.columns for c in tides_signature)

    if input_path.suffix.casefold() == ".parquet" and not is_tides:
        logging.error("Supply a joined TIDES visit table with scheduled and actual departures.")
        return 1
    if is_tides:
        df_raw = preprocess_tides_data(df_raw)
        # TIDES data implies directions are IDs (e.g. 0, 1) and should not be normalized
        # to cardinal directions like NORTHBOUND.
    else:
        required = [
            "Route",
            "Direction",
            "Timepoint Order",
            "Sum # On Time",
            "Sum # Early",
            "Sum # Late",
        ]
        missing = [c for c in required if c not in df_raw.columns]
        if missing:
            logging.error("Missing required columns: %s", missing)
            return 1

    # Normalize / enrich --------------------------------------------------------
    # A TIDES route_id is the route itself ("R-1" and "R-2" stay distinct); only CLEVER
    # labels such as "101-Downtown" are cut to their short code.
    if is_tides:
        df_raw["Short Route"] = df_raw["Route"].astype(str).str.strip()
    else:
        df_raw["Short Route"] = df_raw["Route"].astype(str).apply(make_short_route)
    df_raw = normalize_variation_column(df_raw)

    if not is_tides:
        df_raw = normalize_directions_column(df_raw, ALLOWED_DIRECTIONS)

    df_raw = normalize_timepoint_order_column(df_raw)

    # Monthly grain -------------------------------------------------------------
    df_raw = add_year_month_column(df_raw)
    df_raw = filter_month_range(df_raw, args.start_month, args.end_month)

    # Monthly aggregation (source of truth for analysis) ------------------------
    df_monthly = aggregate_to_month(df_raw)

    # Filters (monthly) ---------------------------------------------------------
    df_monthly = filter_basic(df_monthly, args.timepoints, args.routes)
    df_monthly = filter_rdt(df_monthly, parse_rdt_arg(args.rdt))

    if df_monthly.empty:
        logging.error("No rows remain after filtering; nothing to write.")
        return 1

    # Optional top-variation filter (monthly) ----------------------------------
    df_monthly = filter_top_variations(df_monthly, args.top_variations)
    if df_monthly.empty:
        logging.error("No rows remain after top-variation filtering; nothing to write.")
        return 1

    # Long table output (monthly) ----------------------------------------------
    out_path = construct_output_path(input_path, outdir, args.output)
    df_monthly.to_csv(out_path, index=False)
    logging.info("Processed %d monthly rows → %s", len(df_monthly), out_path.resolve())

    # Variation index (n / bounds) ---------------------------------------------
    variation_index = build_variation_index(df_monthly)
    variation_index_path = outdir / "variation_index.csv"
    variation_index.to_csv(variation_index_path, index=False)
    logging.info("Wrote %s", variation_index_path.resolve())

    n_map = {
        (r, d, v): int(n)
        for r, d, v, n in variation_index[
            ["Short Route", "Direction", "Variation", "N"]
        ].itertuples(index=False, name=None)
    }

    # pivots & summaries --------------------------------------------------------
    pivot_pct = pivot_monthly_by_stop(df_monthly, "% On Time", ascending=SORT_TIMEPOINT_ORDER_ASC)
    pivot_cnt = pivot_monthly_by_stop(
        df_monthly, "Total Counts", ascending=SORT_TIMEPOINT_ORDER_ASC
    )
    summaries = summary_route_direction(
        df_monthly=df_monthly,
        df_context=df_raw,
        ascending=SORT_TIMEPOINT_ORDER_ASC,
        group_n=n_map,
    )

    write_lookups = WRITE_TIMEPOINT_LOOKUPS and not args.no_timepoint_lookups
    write_plots = GENERATE_LINE_PLOTS and not args.no_line_plots

    for (route, direction, variation), wide_pct in pivot_pct.items():
        var_slug = slugify_for_filename(str(variation))
        n_total = n_map.get((route, direction, variation), 0)
        stem = f"{route}_{direction}_{var_slug}_n{n_total}"

        wide_pct.to_csv(outdir / f"{stem}_pct.csv", index=False)
        pivot_cnt[(route, direction, variation)].to_csv(outdir / f"{stem}_cnt.csv", index=False)

        summary_df = summaries[(route, direction, variation)]
        summary_df.to_csv(outdir / f"{stem}_summary.csv", index=False)

        if write_lookups:
            cols = ["Timepoint Order", "Timepoint ID", "Timepoint Description"]
            tp_lookup = summary_df[cols].copy()
            tp_lookup.to_csv(outdir / f"{stem}_timepoints.csv", index=False)

        if write_plots:
            plot_path = outdir / f"{stem}_otp_line.png"
            save_variation_line_plot(
                summary_df, plot_path, dpi=PLOT_DPI, otp_standard=OTP_STANDARD_PCT
            )

        logging.info(
            "Wrote %s* files for %s %s %s (n=%d).", stem, route, direction, variation, n_total
        )

    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
