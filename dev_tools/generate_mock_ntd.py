"""Generate monthly NTD ridership-by-route workbooks for Mock DC Transit.

Writes one workbook per month in the route-level layout that
``ntd_monthly_summary.py``, ``ntd_monthly_trends_export.py`` and
``ntd_anchor_builder.py`` read: one row per route and service period (Weekday,
Saturday, Sunday), with monthly totals and per-service-day averages.
``ROUTE_NAME`` holds the GTFS ``route_id``.

Service supplied comes from the mock GTFS editions in
``tests/fixtures/gtfs/mock_gtfs_dc_archive.zip`` (written by ``generate_mock_gtfs.py``),
each month from the edition for its own year:

- ``DAYS``: dates in the month, falling on that service period's days of the
  week, on which the route runs at least one trip. Only route 50H runs on the
  feeds' holidays, so they count as service days for it and for no other route.
- ``ASCH_TRIPS``: scheduled trips per service day.
- ``REV_HOURS`` / ``MTH_REV_HOURS``: scheduled time from each trip's first
  departure to its last arrival, per service day / per month. Layovers,
  deadheads and pull-outs are not counted.
- ``REV_MILES``: scheduled trip distance per service day, the difference between
  the ``shape_dist_traveled`` (feet) of each trip's first and last stop.

Boardings are invented. Each route and service period starts from a number of
boardings per scheduled trip (BOARDINGS_PER_TRIP, about the averages in the TIDES
fixtures for January to March 2026), scaled by YEAR_FACTOR and MONTH_FACTOR with
a few percent of seeded noise. Passenger miles are boardings times an average
passenger trip length, a share of the route's average trip distance
(PASSENGER_TRIP_SHARE). A route and service period with no service days in a
month has no row, as in route reports that list only the schedules operated.

Three ridership events are seeded so the NTD scripts' checks have something to
find; service runs as scheduled through each (RIDERSHIP_CHANGES, OUTAGES):

- Route 40 boardings rise 30% from March 2026.
- Route 10 boardings fall 20% from October 2026.
- Route 20 reports zero weekday boardings for June 2025.

Workbook bytes are reproducible: document properties and ZIP timestamps are fixed.

Inputs:
    - GTFS_ARCHIVE: a ZIP holding one GTFS feed folder per edition (EDITIONS).

Outputs:
    <OUTPUT_DIR>/mock_ntd_dc.zip, holding dc_ntd/ntd_ridership_by_route_YYYY_MM_mon.xlsx
    for every month from START_MONTH to END_MONTH. Copy it to
    tests/fixtures/ntd/mock_ntd_dc.zip and extract its workbooks into sample_data/ntd/.
"""

from __future__ import annotations

import calendar
import csv
import io
import logging
import random
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Final

from openpyxl import Workbook

# =============================================================================
# CONFIGURATION
# =============================================================================

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent

# Mock GTFS editions to draw service from, and the folder in GTFS_ARCHIVE that
# holds each year's feed. Every month in the range needs its year listed here.
GTFS_ARCHIVE: Final[Path] = REPO_ROOT / "tests" / "fixtures" / "gtfs" / "mock_gtfs_dc_archive.zip"
EDITIONS: Final[dict[int, str]] = {2024: "dc_2024", 2025: "dc_2025", 2026: "dc_2026"}

OUTPUT_DIR: Final[Path] = Path("./fixtures_generated")
OUTPUT_ZIP_NAME: Final[str] = "mock_ntd_dc.zip"
ZIP_FOLDER: Final[str] = "dc_ntd"
WORKBOOK_NAME: Final[str] = "ntd_ridership_by_route_{year:04d}_{month:02d}_{mon}.xlsx"
SHEET_NAME: Final[str] = "Ridership"

# Inclusive month range, as (year, month).
START_MONTH: Final[tuple[int, int]] = (2024, 1)
END_MONTH: Final[tuple[int, int]] = (2026, 12)

# Boardings per scheduled trip in 2026, by route and service period: about the
# TIDES fixtures' averages for January to March 2026. Route 40 has no TIDES rows,
# so its values are set lower to suit its short trips. Route 15 runs only in 2024
# and has no TIDES rows either; its values are set lower than route 10's, the
# other north-south local. A route operated in a service period missing here has
# no boardings basis and stops the run.
BOARDINGS_PER_TRIP: Final[dict[str, dict[str, float]]] = {
    "DC_R10": {"Weekday": 110.0, "Saturday": 113.0, "Sunday": 110.0},
    "DC_R15": {"Weekday": 55.0, "Saturday": 45.0},
    "DC_R20": {"Weekday": 43.0},
    "DC_R30": {"Weekday": 137.0, "Saturday": 133.0, "Sunday": 132.0},
    "DC_R40": {"Weekday": 70.0, "Saturday": 60.0, "Sunday": 55.0},
    "DC_R50H": {"Weekday": 105.0, "Saturday": 105.0, "Sunday": 105.0},
}
# Ridership level by year, relative to 2026.
YEAR_FACTOR: Final[dict[int, float]] = {2024: 0.94, 2025: 0.97, 2026: 1.0}
# Seasonal factor by calendar month. January to March average 1.0, so 2026 stays
# near the TIDES averages there.
MONTH_FACTOR: Final[dict[int, float]] = {
    1: 0.97,
    2: 0.99,
    3: 1.04,
    4: 1.03,
    5: 1.02,
    6: 0.97,
    7: 0.94,
    8: 0.95,
    9: 1.04,
    10: 1.05,
    11: 1.01,
    12: 0.95,
}
# Monthly boardings vary by up to this many percent either way, seeded.
NOISE_PCT: Final[float] = 3.0
RANDOM_SEED: Final[int] = 42

# Boardings changes with no change in service: (route_id, first month, factor),
# applied to every service period from that month on.
# - Route 40 rises. No script flags a rise; it shows in the year-over-year table
#   and chart from ntd_monthly_trends_export.py, above the systemwide band.
# - Route 10 falls in the last three months, so ntd_monthly_summary.py flags it:
#   its last two months are more than 10% below the average of the 12 before.
RIDERSHIP_CHANGES: Final[tuple[tuple[str, tuple[int, int], float], ...]] = (
    ("DC_R40", (2026, 3), 1.30),
    ("DC_R10", (2026, 10), 0.80),
)
# (route_id, service period, (year, month)) reported with zero boardings while its
# service days, trips, hours and miles stand, as when no boardings were counted.
# ntd_monthly_trends_export.py flags it as zero_ridership_nonzero_days, and
# ntd_anchor_builder.py --grain panel drops that route and month.
OUTAGES: Final[frozenset[tuple[str, str, tuple[int, int]]]] = frozenset(
    {("DC_R20", "Weekday", (2025, 6))}
)

# Average passenger trip length, as a share of the route's average trip distance.
PASSENGER_TRIP_SHARE: Final[dict[str, float]] = {
    "DC_R10": 0.35,
    "DC_R15": 0.35,
    "DC_R20": 0.60,
    "DC_R30": 0.35,
    "DC_R40": 0.30,
    "DC_R50H": 0.40,
}

# Fixed workbook metadata, so regenerating unchanged data gives identical bytes.
FIXED_TIMESTAMP: Final[str] = "2026-01-01T00:00:00Z"
FIXED_ZIP_TIME: Final[tuple[int, int, int, int, int, int]] = (2026, 1, 1, 0, 0, 0)

# =============================================================================
# CONSTANTS
# =============================================================================

SERVICE_PERIODS: Final[tuple[str, ...]] = ("Weekday", "Saturday", "Sunday")
SCHEDULE_SUFFIX: Final[dict[str, str]] = {"Weekday": "M-F", "Saturday": "SAT", "Sunday": "SUN"}
COLUMNS: Final[list[str]] = [
    "MTH_YR",
    "SERVICE_PERIOD",
    "SCHEDULE_NAME",
    "ROUTE_NAME",
    "REV_MILES",
    "REV_HOURS",
    "BOARD_PER_MI",
    "BOARD_PER_HR",
    "AVG_TRIP_LEN",
    "BOARD",
    "ALIGHT",
    "PASS_MILES",
    "ASCH_TRIPS",
    "DAYS",
    "MTH_BOARD",
    "MTH_REV_HOURS",
    "MTH_PASS_MILES",
]
FEET_PER_MILE: Final[float] = 5280.0

# =============================================================================
# FUNCTIONS
# =============================================================================


@dataclass(frozen=True)
class TripService:
    """One scheduled trip's route, service and length."""

    route_id: str
    service_id: str
    hours: float
    miles: float


@dataclass(frozen=True)
class Edition:
    """The parts of one GTFS feed the workbooks need."""

    service_dates: dict[str, set[date]]
    trips: tuple[TripService, ...]


def service_period(day: date) -> str:
    """Return the NTD service period for a date's day of the week."""
    weekday = day.weekday()
    if weekday < 5:
        return "Weekday"
    return "Saturday" if weekday == 5 else "Sunday"


def iter_months(start: tuple[int, int], end: tuple[int, int]) -> list[tuple[int, int]]:
    """Return every (year, month) from *start* to *end*, inclusive."""
    months = []
    year, month = start
    while (year, month) <= end:
        months.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _parse_date(text: str) -> date:
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def _gtfs_seconds(text: str) -> int:
    hours, minutes, seconds = (int(part) for part in text.strip().split(":"))
    return hours * 3600 + minutes * 60 + seconds


def _read_table(archive: zipfile.ZipFile, folder: str, name: str) -> list[dict[str, str]]:
    with archive.open(f"{folder}/{name}") as handle:
        return list(csv.DictReader(io.TextIOWrapper(handle, encoding="utf-8-sig")))


def active_dates(
    calendar_rows: list[dict[str, str]], calendar_date_rows: list[dict[str, str]]
) -> dict[str, set[date]]:
    """Expand calendar.txt and calendar_dates.txt to each service_id's active dates."""
    day_columns = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    dates: dict[str, set[date]] = defaultdict(set)
    for row in calendar_rows:
        runs = [row[column] == "1" for column in day_columns]
        day, end = _parse_date(row["start_date"]), _parse_date(row["end_date"])
        dates.setdefault(row["service_id"], set())  # kept even with no weekly days
        while day <= end:
            if runs[day.weekday()]:
                dates[row["service_id"]].add(day)
            day += timedelta(days=1)
    for row in calendar_date_rows:
        day = _parse_date(row["date"])
        if row["exception_type"] == "1":
            dates[row["service_id"]].add(day)
        elif row["exception_type"] == "2":
            dates[row["service_id"]].discard(day)
    return dict(dates)


def load_edition(archive_path: Path, folder: str) -> Edition:
    """Read one GTFS edition's service dates and each trip's hours and miles."""
    with zipfile.ZipFile(archive_path) as archive:
        service_dates = active_dates(
            _read_table(archive, folder, "calendar.txt"),
            _read_table(archive, folder, "calendar_dates.txt"),
        )
        trip_rows = _read_table(archive, folder, "trips.txt")
        # First and last stop of each trip: (sequence, departure s, distance ft).
        first: dict[str, tuple[int, int, float]] = {}
        last: dict[str, tuple[int, int, float]] = {}
        for row in _read_table(archive, folder, "stop_times.txt"):
            seq = int(row["stop_sequence"])
            dist = float(row["shape_dist_traveled"])
            trip_id = row["trip_id"]
            if trip_id not in first or seq < first[trip_id][0]:
                first[trip_id] = (seq, _gtfs_seconds(row["departure_time"]), dist)
            if trip_id not in last or seq > last[trip_id][0]:
                last[trip_id] = (seq, _gtfs_seconds(row["arrival_time"]), dist)
    trips = []
    for row in trip_rows:
        trip_id = row["trip_id"]
        if trip_id not in first:
            raise ValueError(f"{folder}: trip {trip_id} has no stop_times")
        hours = (last[trip_id][1] - first[trip_id][1]) / 3600.0
        # Trips run either way along a shared shape, so distance can count down.
        miles = abs(last[trip_id][2] - first[trip_id][2]) / FEET_PER_MILE
        trips.append(TripService(row["route_id"], row["service_id"], hours, miles))
    return Edition(service_dates=service_dates, trips=tuple(trips))


def daily_service(edition: Edition, year: int) -> dict[tuple[date, str], list[float]]:
    """Sum each route's trips, hours and miles on every date of *year*.

    Returns:
        ``{(date, route_id): [trips, hours, miles]}`` for dates the route runs.
    """
    by_service: dict[str, dict[str, list[float]]] = defaultdict(dict)
    for trip in edition.trips:
        totals = by_service[trip.service_id].setdefault(trip.route_id, [0.0, 0.0, 0.0])
        totals[0] += 1
        totals[1] += trip.hours
        totals[2] += trip.miles
    out: dict[tuple[date, str], list[float]] = {}
    for service_id, routes in by_service.items():
        for day in edition.service_dates.get(service_id, set()):
            if day.year != year:
                continue
            for route_id, totals in routes.items():
                day_totals = out.setdefault((day, route_id), [0.0, 0.0, 0.0])
                for i in range(3):
                    day_totals[i] += totals[i]
    return out


def ridership_change(route_id: str, year: int, month: int) -> float:
    """Return the product of the RIDERSHIP_CHANGES factors in effect for a route-month."""
    factor = 1.0
    for route, first_month, change in RIDERSHIP_CHANGES:
        if route == route_id and (year, month) >= first_month:
            factor *= change
    return factor


def month_rows(
    year: int,
    month: int,
    daily: dict[tuple[date, str], list[float]],
    rng: random.Random,
) -> list[dict[str, object]]:
    """Build one month's workbook rows, one per route and service period run."""
    # (route_id, period) -> [days, trips, hours, miles]
    totals: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    for (day, route_id), (trips, hours, miles) in daily.items():
        if day.month != month:
            continue
        entry = totals[(route_id, service_period(day))]
        entry[0] += 1
        entry[1] += trips
        entry[2] += hours
        entry[3] += miles
    month_label = f"{calendar.month_name[month]} {year}"
    mon = calendar.month_abbr[month].upper()
    rows: list[dict[str, object]] = []
    for route_id, period in sorted(totals, key=lambda k: (k[0], SERVICE_PERIODS.index(k[1]))):
        days, trips, hours, miles = totals[(route_id, period)]
        rate = BOARDINGS_PER_TRIP.get(route_id, {}).get(period)
        if rate is None or route_id not in PASSENGER_TRIP_SHARE:
            raise ValueError(f"No boardings basis for {route_id} {period}; add it to the config.")
        noise = 1.0 + rng.uniform(-NOISE_PCT, NOISE_PCT) / 100.0
        change = ridership_change(route_id, year, month)
        mth_board = round(trips * rate * YEAR_FACTOR[year] * MONTH_FACTOR[month] * change * noise)
        avg_trip_len = round(PASSENGER_TRIP_SHARE[route_id] * miles / trips, 1)
        if (route_id, period, (year, month)) in OUTAGES:
            mth_board, avg_trip_len = 0, 0.0
        mth_pass_miles = round(mth_board * avg_trip_len)
        rev_miles = round(miles / days, 1)
        rev_hours = round(hours / days, 1)
        board = round(mth_board / days)
        rows.append(
            {
                "MTH_YR": month_label,
                "SERVICE_PERIOD": period,
                "SCHEDULE_NAME": f"{year}_{mon} ({SCHEDULE_SUFFIX[period]})",
                "ROUTE_NAME": route_id,
                "REV_MILES": rev_miles,
                "REV_HOURS": rev_hours,
                "BOARD_PER_MI": round(board / rev_miles, 2),
                "BOARD_PER_HR": round(board / rev_hours, 1),
                "AVG_TRIP_LEN": avg_trip_len,
                "BOARD": board,
                "ALIGHT": board,
                "PASS_MILES": round(mth_pass_miles / days),
                "ASCH_TRIPS": round(trips / days),
                "DAYS": int(days),
                "MTH_BOARD": mth_board,
                "MTH_REV_HOURS": round(hours, 1),
                "MTH_PASS_MILES": mth_pass_miles,
            }
        )
    return rows


def generate(
    archive_path: Path = GTFS_ARCHIVE,
    start: tuple[int, int] = START_MONTH,
    end: tuple[int, int] = END_MONTH,
    seed: int = RANDOM_SEED,
) -> dict[tuple[int, int], list[dict[str, object]]]:
    """Build every month's workbook rows from the GTFS editions.

    Returns:
        ``{(year, month): rows}`` in month order.
    """
    rng = random.Random(seed)
    months = iter_months(start, end)
    missing = sorted({year for year, _ in months} - set(EDITIONS))
    if missing:
        raise ValueError(f"No GTFS edition configured for year(s): {missing}")
    daily_by_year = {
        year: daily_service(load_edition(archive_path, EDITIONS[year]), year)
        for year in sorted({year for year, _ in months})
    }
    return {
        (year, month): month_rows(year, month, daily_by_year[year], rng) for year, month in months
    }


def workbook_name(year: int, month: int) -> str:
    """Return the workbook filename for a month."""
    return WORKBOOK_NAME.format(year=year, month=month, mon=calendar.month_abbr[month].lower())


def workbook_bytes(rows: list[dict[str, object]]) -> bytes:
    """Write *rows* to a one-sheet .xlsx with fixed metadata and return its bytes."""
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = SHEET_NAME
    sheet.append(COLUMNS)
    for row in rows:
        sheet.append([row[column] for column in COLUMNS])
    book.properties.creator = "generate_mock_ntd.py"
    raw = io.BytesIO()
    book.save(raw)

    # openpyxl stamps the save time into docProps/core.xml and every ZIP entry.
    fixed = io.BytesIO()
    with zipfile.ZipFile(raw) as src, zipfile.ZipFile(fixed, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                text = re.sub(
                    r"(<dcterms:(?:created|modified)[^>]*>)[^<]*(<)",
                    rf"\g<1>{FIXED_TIMESTAMP}\g<2>",
                    data.decode("utf-8"),
                )
                data = text.encode("utf-8")
            out.writestr(zipfile.ZipInfo(info.filename, FIXED_ZIP_TIME), data, zipfile.ZIP_DEFLATED)
    return fixed.getvalue()


def write_fixture(frames: dict[tuple[int, int], list[dict[str, object]]], path: Path) -> None:
    """Write every month's workbook into one ZIP under ZIP_FOLDER/."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        for (year, month), rows in frames.items():
            info = zipfile.ZipInfo(f"{ZIP_FOLDER}/{workbook_name(year, month)}", FIXED_ZIP_TIME)
            archive.writestr(info, workbook_bytes(rows))


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Generate the workbooks and write them to ``OUTPUT_DIR``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        frames = generate()
        out_path = OUTPUT_DIR / OUTPUT_ZIP_NAME
        write_fixture(frames, out_path)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        logging.error("%s", exc)
        return 1
    rows = sum(len(r) for r in frames.values())
    logging.info("Wrote %d workbooks (%d rows) -> %s", len(frames), rows, out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
