"""Build a shareable ZIP of fictitious Ridecheck tables from local XLSX or CSV headers.

Run once per signup. Sources may contain just the header row. Only known column
names and their order inform the generated tables. No GTFS or vendor data rows
are needed. See generate_mock_ridecheck.md for supported layouts and limitations.
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import sys
import zipfile
from bisect import bisect_right
from calendar import Calendar
from collections import Counter
from contextlib import closing
from datetime import time
from pathlib import Path
from typing import List, Optional, Sequence

from faker import Faker
from openpyxl import Workbook, load_workbook

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
INPUT: Path | None = None  # A local detail export or folder for one signup
OUTPUT = Path("mock_ridecheck.zip")
SEED = 42
SIGNUP = 1  # Synthetic sequence number, never a source label
DAY_TYPE = "auto"
HEADER_ROW = 1
ROUTES = 3
TRIPS = 12  # Per route, including both directions
STOPS = 8  # Per route
SEATS = 39
# === END CONFIG ===

DAYS = ("weekday", "saturday", "sunday", "holiday", "unspecified")
STATISTICS = "statistics_by_route_and_trip"
RIDERSHIP = "ridership_by_route_and_trip"
BY_STOP = "ridership_by_route_and_stop"
USAGE = "stop_usage_by_stop_id"
NTD = "ntd_ridership_by_route"
MONTHS = (
    "January February March April May June July August September October November December".split()
)
PERIODS = ("AM Early", "AM Peak", "Midday", "PM Peak", "PM Late", "PM Nite")
Row = dict[str, object]


def headers(path: Path, number: int) -> list[str]:
    """Read a single header row. Never forward source workbook objects to the writer."""
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            records = csv.reader(stream)
            for _ in range(number - 1):
                next(records, None)
            values = next(records, [])
    else:
        with closing(load_workbook(path, read_only=True, keep_links=False)) as book:
            sheets = [s for s in book.worksheets if s.sheet_state == "visible"]
            if len(sheets) != 1:
                raise ValueError("Provide exactly one visible detail sheet.")
            values = next(sheets[0].iter_rows(min_row=number, max_row=number, values_only=True), ())
    if not values or len(values) > 16384:
        raise ValueError("Check the header row and column count.")
    return [re.sub(r"[ -]+", "_", str(v or "").strip().upper()) for v in values]


def report_kind(columns: list[str], stem: str) -> str:
    """Identify a layout from its fields, resolving overlapping trip exports by name."""
    fields = set(columns)
    if {"MTH_BOARD", "SERVICE_PERIOD"} <= fields:
        return NTD
    if {"STOP_ID", "XBOARDINGS", "XALIGHTINGS"} <= fields:
        return USAGE
    if {"STOP_ID", "BOARD_ALL", "ALIGHT_ALL"} <= fields:
        return BY_STOP
    if "TRIP_START_TIME" in fields:
        if "PASSENGERS_ON" in fields and ("MAX_LOAD" not in fields or "ridership" in stem.lower()):
            return RIDERSHIP
        if "MAX_LOAD" in fields:
            return STATISTICS
    raise ValueError("Unknown Ridecheck layout. Check the detail sheet and --header-row.")


def day_type(path: Path, override: str) -> str:
    """Use only fixed day labels. Never embed a source path in the ZIP."""
    if override != "auto":
        return override
    aliases = {
        "wkdy": "weekday",
        "wkday": "weekday",
        "sat": "saturday",
        "sun": "sunday",
        "hol": "holiday",
    }
    tokens = re.findall("[a-z]+", str(path).lower())
    found = {aliases.get(t, t) for t in tokens} & set(DAYS)
    if len(found) > 1:
        raise ValueError("Multiple day types in path. Specify --day-type.")
    return next(iter(found), "unspecified")


def synthetic_tables(args: argparse.Namespace, day: str) -> dict[str, list[Row]]:
    """Build all four views from the same synthetic passenger movements.

    Generate a daily average profile for each scheduled departure. All riders
    alight by the terminal. Pool stops over trips for the two stop reports.
    """
    fake = Faker("en_US")
    fake.seed_instance(args.seed)
    names = [fake.street_name() for _ in range(args.routes * args.stops)]
    fake.seed_instance(f"{args.seed}/{args.signup}/{day}")
    observed = {"weekday": 40, "saturday": 8, "sunday": 8, "holiday": 2}.get(day, 10)
    trips: list[Row] = []
    periods: dict[tuple[int, int, str], Counter[str]] = {}
    usage: dict[tuple[int, int], Counter[str]] = {}
    for route in range(args.routes):
        for index in range(args.trips):
            direction = index % 2
            start = 300 + index * 1080 // args.trips
            # Keep tenths as integers until export so all four reports reconcile.
            peak = load = board = passenger_stops = serviced = 0
            demand = fake.random_int(0, 3 * args.seats)
            for seq in range(args.stops):
                stop = route * args.stops + (args.stops - 1 - seq if direction else seq)
                last = seq == args.stops - 1
                off = load if last else fake.random_int(0, load // 2)
                on = 0 if last else fake.random_int(0, demand)
                load += on - off
                peak = max(peak, load)
                board += on
                passenger_stops += load
                serviced += int(on + off > 0)
                clock = (start + 45 * seq // (args.stops - 1)) % 1440
                period = PERIODS[bisect_right((360, 540, 900, 1080, 1320), clock)]
                counts = periods.setdefault((stop, direction, period), Counter())
                total = usage.setdefault((stop, direction), Counter())
                for bucket in (counts, total):
                    bucket.update(on=on, off=off, trips=1, load=load, used=int(on + off > 0))
                    bucket["max"] = max(bucket["max"], load)
            trip = len(trips) + 1
            miles = 10
            actual = fake.random_int(39, 60)
            dwell = fake.random_int(1, 8)
            early, late = fake.random_int(0, 1), fake.random_int(0, 2)
            on_time = 5 - early - late
            trips.append(
                {
                    "SERIAL_NUMBER": trip,
                    "ROUTE_NUMBER": route + 1,
                    "ROUTE_NAME": f"{route + 1:03}",
                    "DIRECTION_NAME": ("Outbound", "Inbound")[direction],
                    "DIRECTION_NAME_ALT": ("Out", "In")[direction],
                    "TRIP_NUMBER": f"T{trip:05}",
                    "TRIP_START_TIME": time(start // 60, start % 60),
                    "BLOCK": f"B{trip:05}",
                    "RUN": trip,
                    "TRIPS": 1,
                    "TRIPS_COUNT": observed,
                    "REVENUE_HOURS": 0.75,
                    "REVENUE_MILES": miles,
                    "MAX_LOAD": peak / 10,
                    "MAX_LOAD_P": round(peak / 10 / args.seats, 4),
                    "ALL_RECORDS_MAX_LOAD": (peak + 9) // 10
                    + (fake.random_int(0, 6) if peak else 0),
                    "PASSENGERS_ON": board / 10,
                    "PASSENGERS_OFF": board / 10,
                    "PASSENGER_MILES": round(passenger_stops / 10 * miles / (args.stops - 1), 2),
                    "SCHEDULED_RUNNING_TIME": 45,
                    "ACTUAL_RUNNING_TIME": actual,
                    "SCHEDULED_SPEED": round(miles / 0.75, 2),
                    "ACTUAL_SPEED": round(miles * 60 / actual, 2),
                    "PASS_PER_MILE": board / 100,
                    "PASS_PER_HOUR": round(board / 7.5, 2),
                    "SORTING": "Route and Trip",
                    "SURVEY_DATE": None,
                    "NSF": None,
                    "SERVICED": round(serviced / args.stops, 4),
                    "DWELL_TIME": dwell,
                    "MOVING_SPEED": round(miles * 60 / (actual - dwell), 2),
                    "TP_EARLY": early,
                    "TP_LATE": late,
                    "TP_ONTIME": on_time,
                    "ONTIME": on_time / 5,
                    "BICYCLES": 0,
                    "WHEELCHAIRS": 0,
                    "KNEELS": 0,
                    "LOAD_DURATION": 0,
                    "LOAD_DURATION_ALT": 0,
                    "TRAFFIC_PRIORITY": 0,
                    "VEHICLE_COUNT": None,
                }
            )

    def stop_fields(stop: int, direction: int) -> Row:
        """Keep shared identifiers stable across reports and day types."""
        number = stop // args.stops + 1
        key = f"S{stop + 1:05}"
        return {
            "ROUTE_NAME": f"{number:03}",
            "ROUTE_NUMBER": number,
            "DIRECTION_NAME": ("Outbound", "Inbound")[direction],
            "DIRECTION_NAME_ALT": ("Out", "In")[direction],
            "STOP_ID": key,
            "STOP_DISPLAY": key,
            "STOP_KEY": key,
            "STOP": names[stop],
            "STOP_NAME": names[stop],
            "TRAVEL_DIRECTION": ("E", "W")[direction],
            "SORT_ORDER": args.stops - stop % args.stops if direction else stop % args.stops + 1,
        }

    stops = [
        {
            **stop_fields(i, d),
            "TIME_PERIOD": p,
            "TIME_PERIOD_SORT": PERIODS.index(p) + 1,
            "BOARD_ALL": c["on"] / 10,
            "ALIGHT_ALL": c["off"] / 10,
            "LOAD_ALL": c["load"] / 10,
            "MAX_LOAD_ALL": c["max"] / 10,
            "TRIPS_ALL": c["trips"],
            "TRIPS_GROSS": c["trips"] * observed,
            "AVG_SERVICED": round(c["used"] / c["trips"], 4),
            "VEHICLE_SEATS_ALL": c["trips"] * args.seats,
            "BICYCLE_ALL": 0,
            "WHEELCHAIR_ALL": 0,
            "KNEEL_ALL": 0,
        }
        for (i, d, p), c in periods.items()
    ]
    totals = [
        {
            **stop_fields(i, d),
            "XBOARDINGS": c["on"] / 10,
            "XALIGHTINGS": c["off"] / 10,
            "XTRIPS": c["trips"],
            "XWHEELCHAIRS": 0,
            "XBICYCLES": 0,
            "ROUTE_DIRECTION": f"{i // args.stops + 1:03}-{d}",
            "STOP_ID_NEAR": None,
            "STOP_DISPLAY_NEAR": None,
            "STOP_KEY_NEAR": None,
        }
        for (i, d), c in usage.items()
    ]
    return {STATISTICS: trips, RIDERSHIP: trips, BY_STOP: stops, USAGE: totals}


def monthly_rows(args: argparse.Namespace, month: int) -> list[Row]:
    """Create independent monthly NTD controls with daily scheduled and actual trips."""
    fake = Faker("en_US")
    fake.seed_instance(f"{args.seed}/ntd/{month}")
    rows = []
    weeks = Calendar().monthdayscalendar(2026, month)
    counts = Counter(
        "Weekday" if i < 5 else ("Saturday" if i == 5 else "Sunday")
        for week in weeks
        for i, date in enumerate(week)
        if date
    )
    for route in range(1, args.routes + 1):
        for period, days in counts.items():
            actual = fake.random_int(max(1, args.trips - 2), args.trips)
            board = fake.random_int(4, 55) * actual
            hours, miles = actual * 0.75, actual * 10
            rows.append(
                {
                    "MTH_YR": f"{MONTHS[month - 1]} 2026",
                    "SERVICE_PERIOD": period,
                    "SCHEDULE_NAME": f"Mock {period}",
                    "ROUTE_NAME": f"{route:03}",
                    "REV_MILES": miles,
                    "REV_HOURS": hours,
                    "BOARD_PER_MI": round(board / miles, 2),
                    "BOARD_PER_HR": round(board / hours, 2),
                    "AVG_TRIP_LEN": 4,
                    "BOARD": board,
                    "ALIGHT": board,
                    "PASS_MILES": board * 4,
                    "ASCH_TRIPS": args.trips,
                    "ACTUAL_TRIPS": actual,
                    "DAYS": days,
                    "MTH_BOARD": board * days,
                    "MTH_REV_HOURS": hours * days,
                    "MTH_PASS_MILES": board * 4 * days,
                }
            )
    return rows


def render(columns: list[str], rows: list[Row]) -> bytes:
    """Project only fixed, generated fields. Replace unsupported headers and blank their cells."""
    allowed = rows[0].keys()
    safe = [key if key in allowed else f"EXTRA_{i:03}" for i, key in enumerate(columns, 1)]
    if len(set(safe)) != len(safe):
        raise ValueError("Duplicate recognized column. Keep one copy of each detail field.")
    missing = sum(key not in allowed for key in safe)
    if missing:
        logging.warning("Replaced %d unrecognized columns with blank EXTRA fields.", missing)
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Synthetic")
    sheet.append(safe)
    for row in rows:
        sheet.append([row.get(key) for key in safe])
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def create_bundle(args: argparse.Namespace) -> None:
    """Validate a complete input batch before writing a new ZIP with fixed member names."""
    root = args.input
    if root is None or not root.exists():
        raise ValueError("Set INPUT or --input to a detail file or folder.")
    if args.output.suffix.lower() != ".zip" or args.output.exists():
        raise ValueError("Choose a new .zip output path. Existing files are never replaced.")
    if min(args.routes, args.trips, args.seats, args.header_row, args.signup) < 1 or args.stops < 2:
        raise ValueError("Use positive settings and at least two stops per route.")
    if args.routes * args.trips * args.stops > 1_000_000:
        raise ValueError("Reduce routes x trips x stops to at most 1,000,000.")
    candidates = [root] if root.is_file() else sorted(root.rglob("*"))
    files = [
        p
        for p in candidates
        if p.is_file() and not p.name.startswith("~$") and p.suffix.lower() in {".xlsx", ".csv"}
    ]
    if not files:
        raise ValueError("Supply .xlsx or .csv files.")
    outputs: dict[str, bytes] = {}
    cache: dict[str, dict[str, list[Row]]] = {}
    month = 0
    for path in files:
        logging.info("Reading headers from %s", path.name)
        cols = headers(path, args.header_row)
        kind = report_kind(cols, path.stem)
        if kind == NTD:
            month += 1
            if month > 12:
                raise ValueError("Supply at most 12 monthly NTD templates.")
            rows = monthly_rows(args, month)
            name = f"monthly/ntd_2026_{month:02}_{MONTHS[month - 1][:3]}.xlsx"
            outputs[name] = render(cols, rows)
            logging.info("Generated %s with %d synthetic rows", name, len(rows))
            continue
        relative = path.relative_to(root.parent if root.is_file() else root)
        days = DAYS[:-1] if args.day_type == "all" else (day_type(relative, args.day_type),)
        for day in days:
            name = f"signup_{args.signup:02}/{day}/{kind}.xlsx"
            if name in outputs:
                raise ValueError(
                    f"Duplicate {kind} for {day}. Separate signups or label day types."
                )
            if day not in cache:
                cache[day] = synthetic_tables(args, day)
            rows = cache[day][kind]
            outputs[name] = render(cols, rows)
            logging.info("Generated %s with %d synthetic rows", name, len(rows))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.output, "x") as archive:
        for name, data in outputs.items():
            archive.writestr(name, data)
    logging.info("Review the generated files before sharing %s", args.output)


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
    """Expose the configuration for repeatable command-line runs."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument(
        "--input", type=Path, default=INPUT, help="Detail file or one signup folder"
    )
    parser.add_argument("--output", type=Path, default=OUTPUT, help="New shareable ZIP")
    parser.add_argument(
        "--day-type",
        choices=("auto", "all", *DAYS),
        default=DAY_TYPE,
        help="Infer from relative paths, set one label, or expand one template to all four days",
    )
    parser.add_argument("--signup", type=int, default=SIGNUP, help="Synthetic signup number")
    parser.add_argument("--seed", type=int, default=SEED, help="Faker random seed")
    parser.add_argument("--header-row", type=int, default=HEADER_ROW, help="One-based header row")
    parser.add_argument("--routes", type=int, default=ROUTES, help="Synthetic routes")
    parser.add_argument("--trips", type=int, default=TRIPS, help="Departures per route")
    parser.add_argument("--stops", type=int, default=STOPS, help="Stops per route")
    parser.add_argument("--seats", type=int, default=SEATS, help="Seats per vehicle")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Return zero on success, two for configuration errors and one for I/O failures."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    try:
        create_bundle(args)
    except ValueError as exc:
        logging.error("%s", exc)
        return 2
    except (OSError, zipfile.BadZipFile, csv.Error) as exc:
        logging.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
