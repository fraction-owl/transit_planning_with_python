"""Convert nested CLEVER reports to TIDES and verify the scheduled trips against GTFS.

Run from run_planning_tools.py or with --folder, --gtfs and a fresh --output directory.
The source export dates and folder labels do not determine service dates or routes.

Use --split-folders to scan only runtime/ and stop_events/ below --folder.
Use --same-day-clocks only when visit clocks always fall on the calendar date
in Date. For overnight service supply complete timestamps. Runtime records
always require dated timestamps. Inspect source_files.csv for per-field counts
after row filtering and before deduplication. Blank fields are not parse errors.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Sequence

import pandas as pd

if TYPE_CHECKING or __package__:
    from . import convert_to_tides_stop_visits as visits
    from . import convert_to_tides_trips_performed as trips
else:
    import convert_to_tides_stop_visits as visits
    import convert_to_tides_trips_performed as trips

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
INPUT_DIR: Path | None = None  # Nested Event Runtime Analysis and Stop Visit Events
GTFS_PATH: Path | None = None  # Feed ZIP, directory or signup CSV
OUTPUT_DIR: Path | None = None  # Empty destination outside the export tree
CROSSWALK_PATH: Path | None = None
SPLIT_FOLDERS = False
SAME_DAY_CLOCKS = False
ROUTES: list[str] = []  # Optional source route IDs that agree with GTFS route_id
START_DATE = ""
END_DATE = ""
REQUIRE_RUN_LOG = True
# === END CONFIG ===

KEY = ["service_date", "trip_id_performed"]
MATCH = KEY + ["route_id", "vehicle_id"]
TP = ["Date", "Trip", "Route", "Timepoint ID", "Timepoint Order", "Scheduled Passing Time"]
COLUMNS = {
    # The paired join needs Vehicle even if standalone runtime reports allow it to be absent.
    "runtime": list(dict.fromkeys([*trips.REQ_COLS, "Vehicle"])),
    "visits": [name for name in visits.COLUMN_MAP.values() if name],
}
TIME_FIELDS = {
    "Scheduled Passing Time",
    "Actual Time",
    "Departure Time",
    "Arrival Time",
    "Scheduled Start Time",
    "Scheduled Finish Time",
    "Actual Start Time",
    "Actual Finish Time",
}


def clean(value: str) -> str:
    """Allow case, spaces, underscores and punctuation variations in column names."""
    return re.sub("[^a-z0-9]", "", value.casefold())


def read_report(path: Path) -> tuple[str, pd.DataFrame]:
    """Find a report header even after banner lines and preserve text IDs."""
    aliases = {clean(c): c for names in COLUMNS.values() for c in names}
    aliases.update({"triptype": "Trip Type", "timepointsequence": "Timepoint Order"})
    with path.open("rb") as f:
        probe = f.read(8192)
    if probe.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        try:
            probe.decode("utf-8-sig")
            encoding = "utf-8-sig"
        except UnicodeDecodeError:
            encoding = "cp1252"
    hint = clean(path.stem)
    kind = ""
    with path.open(encoding=encoding, errors="replace", newline="") as f:
        for offset, line in enumerate(f):
            if offset >= 40:
                break
            sep = max([",", "\t", ";"], key=line.count)
            fields = [clean(c) for c in next(csv.reader([line], delimiter=sep), [])]
            if {"tripid", "route", "triptype"} <= set(fields):
                kind = "runtime"
                break
            if {"trip", "date", "timepointid"} <= set(fields):
                kind = "visits"
                break
    if not kind:
        if "eventruntimeanalysis" in hint or "stopvisitevents" in hint:
            raise ValueError("Report header not found. Export a detailed CLEVER CSV with headers.")
        return "ignored", pd.DataFrame()
    try:
        df = pd.read_csv(
            path,
            dtype=str,
            keep_default_na=False,
            skiprows=offset,
            sep=sep,
            encoding=encoding,
            index_col=False,
        )
    except UnicodeDecodeError:
        df = pd.read_csv(
            path,
            dtype=str,
            keep_default_na=False,
            skiprows=offset,
            sep=sep,
            encoding="cp1252",
            index_col=False,
        )
    df.columns = [aliases.get(clean(c), c) for c in df.columns]
    if df.columns.duplicated().any():
        raise ValueError("Duplicate header after normalization.")
    required = COLUMNS["runtime"] if kind == "runtime" else TP + ["Vehicle"]
    missing = set(required) - set(df.columns)
    if missing:
        raise ValueError(f"Missing {kind} columns {sorted(missing)}")
    if kind == "visits" and not {"Arrival Time", "Departure Time", "Actual Time"} & set(df):
        raise ValueError("Stop Visit Events needs an actual, arrival or departure time column.")
    return kind, df[[name for name in COLUMNS[kind] if name in df]].copy()


def parse_times(col: pd.Series) -> pd.Series:
    """Normalize mixed US date/time formats for pandas 1.x and 2.x."""
    raw = col.astype("string").str.strip().str.replace(r"\s+", " ", regex=True)
    raw = raw.where(raw.str.contains(r"\d+[/\-]\d+[/\-]\d+", na=False))
    if int(pd.__version__.split(".")[0]) >= 2:
        parsed = pd.to_datetime(raw, errors="coerce", format="mixed")
    else:
        parsed = pd.to_datetime(raw, errors="coerce")
    lost = col.fillna("").astype(str).str.strip().ne("") & parsed.isna()
    if lost.any():
        logging.warning("Could not parse %d nonblank %s timestamps.", lost.sum(), col.name)
    return parsed


def load(
    folder: Path,
    dest: Path,
    routes: list[str],
    start: str = "",
    end: str = "",
    *,
    split_folders: bool = False,
    same_day_clocks: bool = False,
) -> dict[str, pd.DataFrame]:
    """Read both file families across all folders before resolving trip IDs."""
    data: dict[str, list[pd.DataFrame]] = {"runtime": [], "visits": []}
    audit = []
    errors = []
    if not folder.is_dir():
        raise ValueError(
            f"Cannot open CLEVER folder {folder}. Check clever_folder in input_paths.txt."
        )
    roots = [folder / "runtime", folder / "stop_events"] if split_folders else [folder]
    for root in roots:
        if not root.is_dir():
            raise ValueError(f"Missing CLEVER input directory {root}. Check --split-folders.")
    files = sorted(
        (
            p
            for root in roots
            for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() == ".csv" and not p.name.startswith(("~$", "."))
        ),
        key=lambda p: str(p).casefold(),
    )
    logging.info("Found %d CLEVER CSV files.", len(files))
    for path in files:
        item = {
            "file": str(path.relative_to(folder)),
            "report": "error",
            "rows": 0,
            "route_rows": 0,
            "issue": "",
        }
        audit.append(item)
        try:
            kind, df = read_report(path)
            item.update(report=kind, rows=len(df))
            if kind == "ignored":
                logging.warning("Ignored unrecognized CSV %s", item["file"])
                continue
            df = df.loc[df["Route"].str.strip().ne("")].copy()
            item["nonblank_route_rows"] = len(df)
            for col in df:
                df[col] = df[col].astype("string").str.strip()
            # The label precedes the spaced dash in the CLEVER display name.
            route = trips.parse_route_id_from_route_text(df["Route"])
            df["Route"] = route.str.replace(r"\s+", "", regex=True)
            if routes:
                df = df[df.Route.isin(routes)].copy()
            item["route_rows"] = len(df)
            if df.empty:
                continue
            df["Vehicle"] = trips.normalize_vehicle_id(df["Vehicle"])
            if kind == "runtime":
                df["TripID"] = df["TripID"].str.replace(r"\.0$", "", regex=True)
                is_revenue = df["Trip Type"].str.casefold().isin(["revenue", "in service"])
                df.loc[is_revenue, "Trip Type"] = "Revenue"
                df = df.loc[is_revenue].copy()
                bad = df["TripID"].fillna("").eq("")
                if bad.any():
                    logging.warning(
                        "Excluded %d missing runtime trip IDs in %s", int(bad.sum()), path.name
                    )
                df = df.loc[~bad].copy()
            else:
                df["Date"] = parse_times(df["Date"]).dt.strftime("%m/%d/%Y")
                df["Trip"] = df["Trip"].str.replace(r"\.0$", "", regex=True)
                bare = df["Trip"].str.fullmatch(r"[A-Za-z0-9_-]+", na=False)
                df.loc[bare, "Trip"] = "ID " + df.loc[bare, "Trip"]
                if "Variation" in df:
                    n = pd.to_numeric(df["Variation"], errors="coerce")
                    df["Variation"] = n.where(n.mod(1).eq(0))
            if kind == "runtime":
                first = parse_times(df["Scheduled Start Time"])
                first = first.fillna(parse_times(df["Actual Start Time"]))
                dates = trips.service_date_from_start(first, trips.SERVICE_DAY_START_HOUR)
            else:
                dates = pd.to_datetime(df["Date"], format="%m/%d/%Y", errors="coerce").dt.strftime(
                    "%Y-%m-%d"
                )
            item["undated"] = int(dates.isna().sum())
            item["first_date"] = dates.dropna().min() if dates.notna().any() else ""
            item["last_date"] = dates.dropna().max() if dates.notna().any() else ""
            if start and end:
                df = df.loc[dates.fillna("").between(start, end)].copy()
            item["in_window"] = len(df)
            item["vehicle_blank_in_window"] = int(df.Vehicle.isna().sum())
            if item["vehicle_blank_in_window"]:
                logging.warning(
                    "Excluded %d rows missing vehicle in %s.",
                    item["vehicle_blank_in_window"],
                    item["file"],
                )
                df = df.loc[df.Vehicle.notna()].copy()
            if df.empty:
                continue
            for col in TIME_FIELDS.intersection(df.columns):
                values = df[col]
                item[clean(col) + "_supplied"] = int(values.fillna("").ne("").sum())
                if same_day_clocks and kind == "visits":
                    clock = values.str.fullmatch(
                        r"(?i)\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?", na=False
                    )
                    values = values.mask(clock, df["Date"] + " " + values)
                parsed = parse_times(values)
                item[clean(col) + "_parsed"] = int(parsed.notna().sum())
                df[col] = parsed.dt.strftime("%Y-%m-%d %H:%M:%S")
            if not df.empty:
                data[kind].append(df)
        except (OSError, ValueError, csv.Error, TypeError) as err:
            item["issue"] = str(err)
            errors.append(f"{item['file']} - {err}")
    pd.DataFrame(
        audit,
        columns=[
            "file",
            "report",
            "rows",
            "nonblank_route_rows",
            "route_rows",
            "undated",
            "first_date",
            "last_date",
            "in_window",
            "vehicle_blank_in_window",
            *[
                clean(c) + suffix
                for c in sorted(TIME_FIELDS)
                for suffix in ("_supplied", "_parsed")
            ],
            "issue",
        ],
    ).to_csv(dest / "source_files.csv", index=False)
    if errors:
        raise ValueError(f"{errors[0]} See source_files.csv for all file errors.")
    result = {}
    for name, frames in data.items():
        if frames:
            union = pd.concat(frames, ignore_index=True)
            result[name] = union.drop_duplicates().reset_index(drop=True)
            logging.info(
                "%s: %s files, %s duplicate source rows removed.",
                name,
                len(frames),
                len(union) - len(result[name]),
            )
    if "runtime" not in result:
        raise ValueError("No runtime trips in range. Check source_files.csv, routes and dates.")
    return result


def retain(df: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    """Apply an inclusive operating-date filter after conversion."""
    if not start and not end:
        return df.copy()
    return df.loc[df["service_date"].between(start, end)].copy()


def unique(df: pd.DataFrame, keys: list[str], dest: Path, label: str) -> pd.DataFrame:
    """Collapse equivalent rows and reject conflicting observations."""
    d = df.drop_duplicates()
    conflict = d.duplicated(keys, keep=False)
    if conflict.any():
        d.loc[conflict].to_csv(dest / f"{label}_conflicts.csv", index=False)
        raise ValueError(f"Overlapping exports disagree. Review {label}_conflicts.csv.")
    logging.info("Removed %d equivalent %s records", len(df) - len(d), label)
    return d.copy()


def runtime_summary(df: pd.DataFrame, dest: Path) -> None:
    """Summarize paired nonnegative trip lengths even without Stop Visit Events."""
    detail = df[KEY + ["route_id"]].copy()
    for kind in ("schedule", "actual"):
        start = pd.to_datetime(df[kind + "_trip_start"], errors="coerce")
        end = pd.to_datetime(df[kind + "_trip_end"], errors="coerce")
        minutes = (end - start).dt.total_seconds() / 60
        detail[kind] = minutes.where(minutes >= 0)
    detail["paired"] = detail["actual"].notna() & detail["schedule"].notna()
    for kind in ("schedule", "actual"):
        detail[kind] = detail[kind].where(detail["paired"])
    table = detail.groupby(["service_date", "route_id"], as_index=False).agg(
        revenue_records=("trip_id_performed", "size"),
        paired_trips=("paired", "sum"),
        mean_scheduled_minutes=("schedule", "mean"),
        mean_actual_minutes=("actual", "mean"),
    )
    table["mean_difference_minutes"] = table.mean_actual_minutes - table.mean_scheduled_minutes
    table.round(2).to_csv(dest / "runtime_by_date.csv", index=False)


def convert(args: argparse.Namespace) -> str:
    """Produce fresh TIDES files, check the joins and report missing routes."""
    dest = args.output
    raw = load(
        args.folder,
        dest,
        args.routes,
        args.start,
        args.end,
        split_folders=getattr(args, "split_folders", False),
        same_day_clocks=getattr(args, "same_day_clocks", False),
    )
    routes = list(dict.fromkeys(args.routes)) or sorted(set(raw["runtime"].Route))
    tr = trips.convert_to_tides_with_gtfs(
        raw["runtime"],
        gtfs_path=args.gtfs,
        audit_dir=dest,
        crosswalk_path=args.crosswalk,
        report_dates=(args.start, args.end),
    )
    if tr.empty:
        raise ValueError("No usable trips in range. Check Vehicle, TripID and start timestamps.")
    tr = unique(tr, KEY, dest, "trips")
    tr.to_csv(dest / "trips_performed.csv", index=False)
    runtime_summary(tr, dest)
    sv = pd.DataFrame(columns=visits.TIDES_COLS)
    if "visits" in raw:
        source = raw["visits"]
        sv = visits.convert_to_tides(source)
        sv["route_id"] = source.loc[sv.index, "Route"]
        sv = retain(sv, args.start, args.end)
        checked = sv.merge(tr[MATCH], on=MATCH, how="left", validate="many_to_one", indicator=True)
        bad = checked["_merge"].ne("both")
        if bad.any():
            checked.loc[bad].to_csv(dest / "unmatched_visits.csv", index=False)
            logging.warning(
                "Excluded %d unmatched timepoints. Review unmatched_visits.csv.", bad.sum()
            )
        sv = checked.loc[~bad, visits.TIDES_COLS].copy()
        invalid = sv.trip_stop_sequence.isna() | sv.stop_id.fillna("").eq("")
        if invalid.any():
            logging.warning("Excluded %d visits missing sequence or timepoint ID.", invalid.sum())
            sv = sv.loc[~invalid]
        sv = unique(sv, KEY + ["trip_stop_sequence"], dest, "visits")
        if sv.empty:
            raise ValueError(
                "No timepoint matches. Check Date, Trip token, Vehicle, Route and report ranges. "
                "Runtime results are available."
            )
        # Carry the CLEVER timepoint pattern into the trip table for the OTP join.
        patterns = sv[KEY + ["pattern_id"]].drop_duplicates()
        conflict = patterns.duplicated(KEY, keep=False)
        if conflict.any():
            logging.warning("Multiple timepoint patterns on the same trip. Left those blank.")
        patterns = patterns.loc[~conflict]
        tr = tr.drop(columns=["pattern_id"]).merge(
            patterns, on=KEY, how="left", validate="one_to_one"
        )
        tr.to_csv(dest / "trips_performed.csv", index=False)
        sv.to_csv(dest / "stop_visits.csv", index=False)
    covered = tr.merge(sv[KEY].drop_duplicates().assign(has_visits=True), how="left", on=KEY)
    covered["has_visits"] = covered["has_visits"].eq(True)
    counts = (
        covered.groupby("route_id")
        .agg(revenue_records=("route_id", "size"), trips_with_timepoints=("has_visits", "sum"))
        .reindex(routes, fill_value=0)
    )
    daily = covered.groupby(["service_date", "route_id"]).agg(
        revenue_records=("route_id", "size"), trips_with_timepoints=("has_visits", "sum")
    )
    daily.to_csv(dest / "coverage_by_date.csv")
    visit_routes = set(raw["visits"].Route) if "visits" in raw else set()
    for route, row in counts.iterrows():
        if not row.revenue_records:
            logging.warning("No runtime trips for route %s.", route)
        elif (
            route in visit_routes
            and row.trips_with_timepoints < row.revenue_records
            and not sv.empty
        ):
            logging.warning(
                "%s: %d of %d runtime trips have matched timepoints.",
                route,
                row.trips_with_timepoints,
                row.revenue_records,
            )
    counts["scope"] = [
        "OTP + runtime"
        if row.trips_with_timepoints
        else ("Runtime only" if row.revenue_records else "No runtime data")
        for row in counts.itertuples()
    ]
    counts["gtfs_matches"] = (
        tr.trip_id_scheduled.ne("").groupby(tr.route_id).sum().reindex(counts.index, fill_value=0)
    )
    linked = covered.has_visits & covered.trip_id_scheduled.ne("")
    counts["timepoint_trips_with_gtfs"] = (
        linked.groupby(covered.route_id).sum().reindex(counts.index, fill_value=0)
    )
    counts.to_csv(dest / "route_coverage.csv")
    route_summary = ", ".join(
        f"{r} {int(v.gtfs_matches)}/{int(v.revenue_records)}" for r, v in counts.iterrows()
    )
    if counts.gtfs_matches.sum() == 0:
        raise ValueError(
            "Zero GTFS matches. Check trip_match_audit.csv and the feed dates before OTP."
        )
    if not sv.empty:
        missing = counts.loc[
            (counts.trips_with_timepoints > 0) & (counts.timepoint_trips_with_gtfs == 0)
        ]
        if not missing.empty:
            raise ValueError(
                f"No GTFS links for timepoints on {list(missing.index)}. See trip_match_audit.csv."
            )
    matched = int(tr.trip_id_scheduled.ne("").sum())
    msg = f"GTFS matches {matched:,}/{len(tr):,} across {tr.route_id.nunique()} routes. "
    msg += route_summary + ". "
    if sv.empty:
        return msg + "Runtime only. Add Stop Visit Events for OTP."
    return msg + f"{len(sv):,} matched timepoint visits."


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


def build_arg_parser() -> argparse.ArgumentParser:
    """Mirror settings on the command line."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "For multiple GTFS signups, pass --gtfs a CSV with signup,start_date,end_date,gtfs. "
            "Use non-overlapping inclusive YYYY-MM-DD windows and paths relative to the CSV. "
            "Example row: winter,2026-01-01,2026-03-31,feeds/winter.zip"
        ),
        allow_abbrev=False,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--folder", type=Path, default=INPUT_DIR, help="Raw CLEVER CSV folder")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR, help="New run directory")
    parser.add_argument(
        "--gtfs", type=Path, default=GTFS_PATH, help="GTFS folder, ZIP or dated signup manifest CSV"
    )
    parser.add_argument("--crosswalk", type=Path, default=CROSSWALK_PATH, help="Trip lookup CSV")
    parser.add_argument("--routes", nargs="+", default=ROUTES, help="Limit to these route IDs")
    parser.add_argument("--start", default=START_DATE, help="First service date, YYYY-MM-DD")
    parser.add_argument("--end", default=END_DATE, help="Last service date, YYYY-MM-DD")
    parser.add_argument(
        "--split-folders",
        action=argparse.BooleanOptionalAction,
        default=SPLIT_FOLDERS,
        help="Scan only runtime/ and stop_events/ recursively",
    )
    parser.add_argument(
        "--same-day-clocks",
        action=argparse.BooleanOptionalAction,
        default=SAME_DAY_CLOCKS,
        help="Use Date for visit clocks on same-day service",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Convert one set of raw exports with the same performed keys in both tables."""
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    if not all((args.folder, args.gtfs, args.output)):
        logging.error("Set --folder, --gtfs and --output before conversion.")
        return 2
    try:
        if args.start or args.end:
            if (
                not args.start
                or not args.end
                or date.fromisoformat(args.start) > date.fromisoformat(args.end)
            ):
                raise ValueError("Supply both service dates in chronological order.")
        if args.folder.resolve() in (args.output.resolve(), *args.output.resolve().parents):
            raise ValueError("Choose an output folder outside the CLEVER input tree.")
        args.output.mkdir(exist_ok=True, parents=True)
        if any(p.name != "console.log" for p in args.output.iterdir()):
            raise ValueError("Choose a fresh output folder for each conversion.")
    except (OSError, ValueError) as err:
        logging.error("%s", err)
        return 2

    modes = trips.TRIP_ID_MODE, visits.TRIP_ID_MODE
    try:
        trips.TRIP_ID_MODE = visits.TRIP_ID_MODE = "hashed"
        detail = convert(args)
        status = 0
        logging.info("%s", detail)
    except Exception as err:
        logging.error("Conversion failed: %s", err)
        detail = str(err)
        status = 1
    finally:
        trips.TRIP_ID_MODE, visits.TRIP_ID_MODE = modes
    try:
        (args.output / "conversion.json").write_text(
            json.dumps({"detail": detail}, indent=2), encoding="utf-8"
        )
        source = Path(__file__).resolve()
        log = "\n".join(
            [
                datetime.now().astimezone().isoformat(),
                str(source),
                extract_config_block(source),
                json.dumps(vars(args), default=str, indent=2),
                detail,
            ]
        )
        for dest in args.output.glob("*.csv"):
            dest.with_name(dest.stem + "_runlog.txt").write_text(log, encoding="utf-8")
    except (OSError, ValueError) as err:
        logging.error("Could not write conversion details: %s", err)
        if REQUIRE_RUN_LOG:
            return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
