"""Prepare one set of aggregate ridership exports without manufacturing dated trips.

Use one folder per signup or month. See RIDECHECK.md for the detail keys,
units and source precedence. Only openpyxl is required. Keep results private.
"""

from __future__ import annotations

import argparse
import csv
import logging
import math
import re
import sys
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, List, Optional, Sequence
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

# CONFIGURATION
# === BEGIN CONFIG ===
INPUT_FOLDER = ""
OUTPUT_DIR = "prepared_ridecheck"  # Use a fresh directory for each run.
PERIOD_TYPE = "signup"
START_DATE = ""
END_DATE = ""
UNITS = "unconfirmed"  # daily_average or period_total for additive detail
STOP_SOURCE = "auto"  # route_stop or stop_usage to choose explicitly
ROUTE_FIELD = "ROUTE_NAME"
STOP_FIELD = "STOP_ID"
# === END CONFIG ===

DAYS = {"WKDY": "weekday", "SAT": "saturday", "SUN": "sunday", "HOL": "holiday"}
REPORTS = {
    "statistics_by_route_and_trip": "loads",
    "ridership_by_route_and_trip": "trips",
    "ridership_by_route_and_stop": "route_stop",
    "stop_usage_by_stop_id": "stop_usage",
}
# Output names are independent of the vendor. Each table retains its own grain.
TRIP_FIELDS = {
    "trip": "TRIP_NUMBER",
    "serial": "SERIAL_NUMBER",
    "block": "BLOCK",
    "start_time": "TRIP_START_TIME",
    "observations": "TRIPS_COUNT",
}
COLUMNS = {
    "loads": {
        **TRIP_FIELDS,
        "mean_peak": "MAX_LOAD",
        "reported_factor": "MAX_LOAD_P",
        "highest_observation": "ALL_RECORDS_MAX_LOAD",
    },
    "trips": {
        **TRIP_FIELDS,
        "boardings": "PASSENGERS_ON",
        "alightings": "PASSENGERS_OFF",
        "revenue_hours": "REVENUE_HOURS",
        "revenue_miles": "REVENUE_MILES",
    },
    "route_stop": {
        "period": "TIME_PERIOD",
        "sequence": "SORT_ORDER",
        "boardings": "BOARD_ALL",
        "alightings": "ALIGHT_ALL",
        "trips": "TRIPS_ALL",
        "gross_trips": "TRIPS_GROSS",
        "average_serviced": "AVG_SERVICED",
    },
    "stop_usage": {"boardings": "XBOARDINGS", "alightings": "XALIGHTINGS", "trips": "XTRIPS"},
}
REQUIRED = {
    "loads": {"TRIP_START_TIME", "MAX_LOAD"},
    "trips": {"TRIP_START_TIME", "PASSENGERS_ON"},
    "route_stop": {"BOARD_ALL", "ALIGHT_ALL", "TIME_PERIOD"},
    "stop_usage": {"XBOARDINGS", "XALIGHTINGS"},
}
LABELS = {"trip", "serial", "block", "sequence", "period"}
SUMMARIES = {
    "ALL",
    "ALL DAY",
    "ALL TIME PERIODS",
    "ALL PERIODS",
    "TOTAL",
    "TOTALS",
    "SUBTOTAL",
    "GRAND TOTAL",
    "BOTH",
    "BOTH DIRECTIONS",
    "ALL DIRECTIONS",
}
Row = dict[str, Any]


def discover(root: Path) -> dict[tuple[str, str], list[Path]]:
    """Accept report/day/file.xlsx or the generator's day/report.xlsx."""
    found = defaultdict(list)
    aliases = {**DAYS, **{v.upper(): v for v in DAYS.values()}, "WKDAY": "weekday"}
    for folder in sorted(root.iterdir()):
        if not folder.is_dir():
            continue
        kind = REPORTS.get(folder.name.lower())
        day = aliases.get(folder.name.upper())
        if not (kind or day):
            continue
        for item in sorted(folder.iterdir()):
            if kind and item.is_dir() and item.name.upper() in aliases:
                candidates = [(kind, aliases[item.name.upper()], f) for f in sorted(item.iterdir())]
            elif day and item.stem.lower() in REPORTS:
                candidates = [(REPORTS[item.stem.lower()], day, item)]
            else:
                continue
            for report, service, path in candidates:
                if (
                    path.is_file()
                    and path.suffix.lower() == ".xlsx"
                    and not path.name.startswith("~$")
                ):
                    found[report, service].append(path)
    return found


def label(value: Any) -> str:
    """Keep text IDs intact, including leading zeros, and reject summary labels."""
    token = "" if value is None else str(value).strip()
    if re.sub(r"[\s_-]+", " ", token.upper()).rstrip(":") in SUMMARIES:
        raise ValueError(f"Remove summary label {token!r}. Export detail rows only.")
    return token


def quantity(value: Any) -> float | None:
    """Allow blanks and well-formed nonnegative values, including US thousands."""
    if value is None or not str(value).strip():
        return None
    if isinstance(value, str):
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?|\.\d+", value.strip()):
            raise ValueError("Use a nonnegative number or leave unknown values blank.")
        value = value.replace(",", "")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("Expected a count or rate.")
    result = float(value)
    if result < 0 or not math.isfinite(result):
        raise ValueError("Use a finite, nonnegative value.")
    return result


def clock(value: Any) -> str:
    """Normalize workbook times without inferring a service date."""
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M:%S %p"):
        try:
            return datetime.strptime(str(value).strip(), fmt).strftime("%H:%M:%S")
        except ValueError:
            continue
    raise ValueError("Use an Excel time or HH:MM[:SS].")


def detail(raw: Row, kind: str, args: argparse.Namespace) -> Row:
    """Convert a single source row while retaining its original identifiers."""
    stop = kind in {"route_stop", "stop_usage"}
    fields = {
        "route": args.route_field,
        "direction": "DIRECTION_NAME",
        "route_number": "ROUTE_NUMBER",
        "route_name": "ROUTE_NAME",
    }
    if stop:
        fields.update(stop=args.stop_field, stop_key="STOP_KEY", stop_id="STOP_ID")
    row = {}
    for name, field in {**fields, **COLUMNS[kind]}.items():
        fn = label if name in fields or name in LABELS else quantity
        try:
            value = (clock if name == "start_time" else fn)(raw.get(field))
            if (
                name in {"route", "stop", "period"} or field == "DIRECTION_NAME" and field in raw
            ) and not value:
                raise ValueError("Missing identifier or grouping label.")
        except ValueError as exc:
            raise ValueError(f"{field}: {exc}") from exc
        row[name] = value
    return row


def workbook(path: Path, kind: str, args: argparse.Namespace, info: Row) -> list[Row]:
    """Validate the complete file before releasing any of its records."""
    with closing(load_workbook(path, read_only=True, keep_links=False)) as book:
        sheets = [s for s in book.worksheets if s.sheet_state == "visible"]
        if len(sheets) != 1:
            raise ValueError("Supply one visible detail worksheet.")
        sheet = sheets[0]
        info["sheet"] = sheet.title
        records = sheet.iter_rows()
        names = [str(c.value or "").strip().upper() for c in next(records, ())]
        required = REQUIRED[kind] | {args.route_field}
        if kind in {"route_stop", "stop_usage"}:
            required.add(args.stop_field)
        if missing := required - set(names):
            raise ValueError(f"Row 1 missing {sorted(missing)}. Check fields and report folder.")
        if len(set(names)) != len(names) or "" in names:
            raise ValueError("Use distinct nonblank column headers in row 1.")
        seen: dict[tuple, int] = {}
        rows = []
        for number, cells in enumerate(records, 2):
            if all(c.value is None for c in cells):
                continue
            try:
                for name, cell in zip(names, cells):
                    if cell.data_type in {"f", "e"}:
                        raise ValueError(f"{name}: export values without formulas or Excel errors.")
                row = detail(dict(zip(names, (c.value for c in cells))), kind, args)
                key = (row["route"], row["direction"].casefold())
                if "stop" in row:
                    key += (row["stop"], row.get("period", "").casefold(), row.get("sequence"))
                else:
                    key += (row["trip"] or row["serial"], row["start_time"], row["block"])
                if key in seen:
                    raise ValueError(f"Duplicate detail key with row {seen[key]}. Check grouping.")
                seen[key] = number
                rows.append({"source_row": number, **row})
            except ValueError as exc:
                raise ValueError(f"Row {number}: {exc}") from exc
        if not rows:
            raise ValueError("No detail rows below row 1.")
        return rows


def totals(rows: list[Row], field: str) -> float | None:
    """Do not substitute zero for an absent record or sum through unknowns."""
    if rows and all(r.get(field) is not None for r in rows):
        return math.fsum(r[field] for r in rows)
    return None


def compare(groups: dict[str, list[Row]], selected: str, confirmed: bool) -> Row:
    """Compare parallel reports on one key without ever pooling their counts."""
    result: Row = {"source": selected}
    for field in ("boardings", "alightings"):
        values = {k: totals(rows, field) if confirmed else None for k, rows in groups.items()}
        result[field] = values.get(selected)
        result.update({f"{k}_{field}": v for k, v in values.items()})
        a, b = values["route_stop"], values["stop_usage"]
        result["difference_" + field] = None if a is None or b is None else a - b
    a, b = groups["route_stop"], groups["stop_usage"]
    if not (a and b):
        result["comparison"] = "unpaired"
    elif not confirmed:
        result["comparison"] = "units unconfirmed"
    elif any(result["difference_" + k] is None for k in ("boardings", "alightings")):
        result["comparison"] = "incomplete"
    elif any(abs(result["difference_" + k]) > 1e-8 for k in ("boardings", "alightings")):
        result["comparison"] = "different"
    else:
        result["comparison"] = "matched"
    return result


def summaries(
    data: dict[str, list[Row]], source: str, confirmed: bool
) -> tuple[list[Row], list[Row]]:
    """Produce independent route and route-stop comparisons for one service type."""
    routes = defaultdict(lambda: defaultdict(list))
    stops = defaultdict(lambda: defaultdict(list))
    for kind, rows in data.items():
        for row in rows:
            routes[row["route"]][kind].append(row)
            if "stop" in row:
                stops[row["route"], row["stop"]][kind].append(row)
    by_route = []
    for route, group in sorted(routes.items()):
        counts = compare(
            {k: group[k] for k in ("route_stop", "stop_usage", "trips")}, source, confirmed
        )
        loads = [r["mean_peak"] for r in group["loads"] if r["mean_peak"] is not None]
        peaks = [
            r["highest_observation"] for r in group["loads"] if r["highest_observation"] is not None
        ]
        by_route.append(
            dict(
                route=route,
                **counts,
                reported_trips=len(group["trips"]) or None,
                load_rows=len(group["loads"]) or None,
                measured_loads=len(loads) if group["loads"] else None,
                highest_mean_peak=max(loads, default=None),
                highest_observation=max(peaks, default=None),
            )
        )
    by_stop = []
    for (route, stop), group in sorted(stops.items()):
        counts = compare({k: group[k] for k in ("route_stop", "stop_usage")}, source, confirmed)
        by_stop.append(dict(route=route, stop=stop, **counts))
    return by_route, by_stop


def write_table(folder: Path, name: str, rows: list[Row], log: str) -> None:
    """Write new files only, with the settings alongside the data."""
    if not rows:
        return
    with (folder / f"{name}.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    with (folder / f"{name}_runlog.txt").open("x", encoding="utf-8") as stream:
        stream.write(log)


def prepare(args: argparse.Namespace) -> list[Row]:
    """Write an inventory of all 16 combinations and retain each usable report."""
    root = Path(args.input_folder).resolve()
    out = Path(args.output_dir).resolve()
    if not args.input_folder or not root.is_dir():
        raise ValueError("Set input_folder to one signup or month folder.")
    if root == out or root in out.parents:
        raise ValueError("Choose a new output folder outside the source folder.")
    if args.start_date or args.end_date:
        if not (args.start_date and args.end_date):
            raise ValueError("Supply both dates or leave both blank.")
        if date.fromisoformat(args.start_date) > date.fromisoformat(args.end_date):
            raise ValueError("Start date follows end date.")
    files = discover(root)
    if not files:
        raise ValueError(
            f"No reports at {root}. Expected report/WKDY/file.xlsx or weekday/report.xlsx."
        )
    out.mkdir(parents=True, exist_ok=True)
    if any(p.suffix.lower() in {".csv", ".txt"} for p in out.iterdir()):
        raise ValueError(f"Choose a fresh output folder. Existing files at {out}.")
    script = Path(__file__).resolve()
    log = (
        f"{datetime.now().astimezone().isoformat()}\n{script}\n"
        f"{extract_config_block(script)}\n{vars(args)}\n"
    )
    inventory = []
    route_rows = []
    stop_rows = []
    for day in DAYS.values():
        scope = dict(
            label=root.name,
            period_type=args.period_type,
            start_date=args.start_date,
            end_date=args.end_date,
            day_type=day,
            units=args.units,
        )
        source = args.stop_source
        if source == "auto":
            source = next(
                (k for k in ("route_stop", "stop_usage", "trips") if (k, day) in files), ""
            )
        data = {}
        for kind in REPORTS.values():
            paths = files.get((kind, day), [])
            info = dict(
                **scope,
                report=kind,
                source_selected=kind == source,
                route_field=args.route_field,
                stop_field=args.stop_field,
                file=" | ".join(map(str, paths)),
                sheet="",
                rows=0,
                status="absent",
                issue="",
            )
            inventory.append(info)
            if not paths:
                continue
            try:
                if len(paths) > 1:
                    raise ValueError("Multiple workbooks. Keep one authoritative export here.")
                rows = workbook(paths[0], kind, args, info)
            except (
                ValueError,
                KeyError,
                TypeError,
                OverflowError,
                OSError,
                BadZipFile,
                InvalidFileException,
                ParseError,
                EOFError,
            ) as exc:
                info.update(status="blocked", issue=str(exc))
                logging.warning("%s %s | %s | %s | %s", day, kind, info["file"], info["sheet"], exc)
                continue
            info.update(rows=len(rows), status="ok")
            data[kind] = rows
            write_table(out, f"{kind}_{day}", [{**scope, **r} for r in rows], log)
        routes, stops = summaries(data, source, args.units != "unconfirmed")
        route_rows.extend({**scope, **r} for r in routes)
        stop_rows.extend({**scope, **r} for r in stops)
    write_table(out, "inventory", inventory, log)
    write_table(out, "routes_by_day", route_rows, log)
    write_table(out, "stops_by_route_day", stop_rows, log)
    return inventory


# Copied from utils/run_log.py and utils/cli_helpers.py.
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


def build_arg_parser() -> argparse.ArgumentParser:
    """Mirror inline settings for users calling the converter from a shell."""
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    p.add_argument("--input-folder", default=INPUT_FOLDER, help="One extracted signup or month")
    p.add_argument("--output-dir", default=OUTPUT_DIR, help="Fresh output directory")
    p.add_argument(
        "--period-type", default=PERIOD_TYPE, choices=["signup", "month"], help="Report scope"
    )
    p.add_argument("--start-date", default=START_DATE, help="Confirmed first date, YYYY-MM-DD")
    p.add_argument("--end-date", default=END_DATE, help="Confirmed last date, YYYY-MM-DD")
    p.add_argument(
        "--units",
        default=UNITS,
        choices=["unconfirmed", "daily_average", "period_total"],
        help="Shared boarding and alighting units",
    )
    p.add_argument(
        "--stop-source",
        default=STOP_SOURCE,
        choices=["auto", "route_stop", "stop_usage"],
        help="One authoritative stop report",
    )
    p.add_argument(
        "--route-field",
        default=ROUTE_FIELD,
        choices=["ROUTE_NAME", "ROUTE_NUMBER"],
        help="Route identifier",
    )
    p.add_argument(
        "--stop-field", default=STOP_FIELD, choices=["STOP_ID", "STOP_KEY"], help="Stop identifier"
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Return 2 for blocked reports even when other outputs were prepared."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    try:
        inventory = prepare(args)
    except ValueError as exc:
        logging.error("%s", exc)
        return 2
    except OSError as exc:
        logging.error("Cannot prepare Ridecheck reports: %s", exc)
        return 1
    blocked = sum(r["status"] == "blocked" for r in inventory)
    logging.info(
        "Prepared %s reports, %s blocked. See %s/inventory.csv.",
        sum(r["status"] == "ok" for r in inventory),
        blocked,
        args.output_dir,
    )
    return 2 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())
