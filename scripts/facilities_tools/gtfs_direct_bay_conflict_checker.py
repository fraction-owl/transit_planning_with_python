"""Flag obvious same-minute, same-bay terminal conflicts directly from GTFS.

Only the first stop's scheduled departure and the last stop's scheduled arrival
are examined for each trip. The analysis intentionally ignores block_id,
layovers, deadheads, TODS, and inferred vehicle locations. It assumes one bus
can use each GTFS stop_id (bay) in a scheduled minute; results are *potential*
conflicts, not a full facility-capacity or vehicle-blocking analysis.

Choose exactly one SERVICE_DATE (calendar-aware) or CALENDAR_SERVICE_IDS.
Without that selection, unrelated service days could produce false conflicts.
GTFS times beyond 24:00 remain on their originating service day and are not
collapsed to clock time. Seconds are floored to the scheduled minute.

Output: one plain CSV row per pair of distinct trips at the same bay/minute,
with a header-only CSV when there are no conflicts. The run log records the
selection and number of screened endpoints. An empty stop-filter selection
is an error rather than being reported as a clean schedule.

Edit the CONFIGURATION section and run this file as a script or in a notebook.
Requires pandas; no arcpy, blocking, or TODS files are needed.
"""

from __future__ import annotations

import datetime as dt
import io
import itertools
import logging
import os
import zipfile
from pathlib import Path
from typing import Optional

import pandas as pd

# ==================================================================================================
# CONFIGURATION
# ==================================================================================================
# === BEGIN CONFIG ===

GTFS_PATH = r"your_GTFS_folder_or_zip\here"
OUTPUT_FOLDER = r"your_output_folder\here"

# Set exactly one of these. SERVICE_DATE resolves calendar.txt and
# calendar_dates.txt; CALENDAR_SERVICE_IDS is useful for draft feeds with no
# calendar. A service_id can occur on multiple dates, but is screened as one
# representative service day (not a fleet/blocking simulation).
SERVICE_DATE = ""  # YYYYMMDD, e.g. "20270712"
CALENDAR_SERVICE_IDS: list[str] = []

# Optional physical bay selection, matched against stops.txt. Empty lists
# screen every first/last stop in the selected trips. Filters are a union.
STOP_ID_FILTER: list[str] = []
STOP_CODE_FILTER: list[str] = []

OUTPUT_FILENAME = "gtfs_direct_bay_conflicts.csv"
RUN_LOG_FILENAME = "gtfs_direct_bay_conflicts_runlog.txt"

# === END CONFIG ===

REQUIRED_GTFS_FILES = ("trips.txt", "stop_times.txt", "routes.txt", "stops.txt")
OPTIONAL_GTFS_FILES = ("calendar.txt", "calendar_dates.txt", "frequencies.txt")

OUTPUT_COLUMNS = [
    "Service Selection", "Time", "Stop ID", "Stop Code", "Stop Name",
    "Route 1", "Direction 1", "Trip 1", "Event 1",
    "Route 2", "Direction 2", "Trip 2", "Event 2",
]


def read_gtfs(path: str) -> dict[str, pd.DataFrame]:
    """Read the required/optional GTFS text tables from a folder or ZIP."""
    source = Path(path)
    names = REQUIRED_GTFS_FILES + OPTIONAL_GTFS_FILES
    if source.is_dir():
        contents = {
            name: (source / name).read_bytes()
            for name in names if (source / name).is_file()
        }
    elif source.is_file() and zipfile.is_zipfile(source):
        contents = {}
        with zipfile.ZipFile(source) as archive:
            for member in archive.infolist():
                name = Path(member.filename).name
                if name not in names or member.is_dir():
                    continue
                if name in contents:
                    raise ValueError(f"Multiple GTFS archive entries named {name}.")
                contents[name] = archive.read(member)
    else:
        raise ValueError(f"GTFS_PATH must be an existing folder or ZIP: {path}")
    missing = sorted(set(REQUIRED_GTFS_FILES) - set(contents))
    if missing:
        raise ValueError(f"GTFS is missing required files: {missing}")
    return {
        name.removesuffix(".txt"): pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)
        for name, raw in contents.items()
    }


def select_service_ids(
    data: dict[str, pd.DataFrame],
    service_date: str,
    service_ids: list[str],
) -> list[str]:
    """Resolve the requested service day or explicit service_ids."""
    if bool(service_date) == bool(service_ids):
        raise ValueError("Set exactly one of SERVICE_DATE and CALENDAR_SERVICE_IDS.")
    if service_ids:
        return sorted(set(map(str, service_ids)))
    if len(service_date) != 8 or not service_date.isdigit():
        raise ValueError("SERVICE_DATE must be YYYYMMDD.")
    try:
        date = dt.datetime.strptime(service_date, "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid SERVICE_DATE: {service_date}") from exc
    if "calendar" not in data and "calendar_dates" not in data:
        raise ValueError("SERVICE_DATE needs calendar.txt or calendar_dates.txt.")
    selected: set[str] = set()
    calendar = data.get("calendar")
    if calendar is not None:
        required = {"service_id", "start_date", "end_date", date.strftime("%A").lower()}
        if required - set(calendar.columns):
            missing = sorted(required - set(calendar.columns))
            raise ValueError(f"calendar.txt missing columns: {missing}")
        day = date.strftime("%A").lower()
        for row in calendar.to_dict("records"):
            if row["start_date"] <= service_date <= row["end_date"] and row[day] == "1":
                selected.add(row["service_id"])
    exceptions = data.get("calendar_dates")
    if exceptions is not None:
        required = {"service_id", "date", "exception_type"}
        if required - set(exceptions.columns):
            raise ValueError(
                f"calendar_dates.txt missing columns: {sorted(required - set(exceptions.columns))}"
            )
        changed = exceptions[exceptions["date"] == service_date]
        if changed.duplicated(["service_id", "date"]).any():
            raise ValueError("Duplicate calendar_dates exception for a service/date.")
        for row in changed.to_dict("records"):
            if row["exception_type"] == "1":
                selected.add(row["service_id"])
            elif row["exception_type"] == "2":
                selected.discard(row["service_id"])
            else:
                raise ValueError(f"Invalid calendar_dates exception_type: {row['exception_type']}")
    if not selected:
        raise ValueError(f"No active service_ids found for {service_date}.")
    return sorted(selected)


def scheduled_minute(value: str) -> int:
    """Return minutes since service-day midnight; preserve GTFS hours >= 24."""
    parts = str(value).strip().split(":")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Invalid/missing GTFS endpoint time: {value!r}")
    hour, minute, second = map(int, parts)
    if minute >= 60 or second >= 60:
        raise ValueError(f"Invalid GTFS endpoint time: {value!r}")
    return hour * 60 + minute


def terminal_events(
    data: dict[str, pd.DataFrame],
    service_ids: list[str],
    stop_ids: Optional[list[str]] = None,
    stop_codes: Optional[list[str]] = None,
) -> pd.DataFrame:
    """Return scheduled first departures and last arrivals for selected trips."""
    trips = data["trips"].copy()
    stop_times = data["stop_times"].copy()
    routes = data["routes"].copy()
    stops = data["stops"].copy()
    for table, required in (
        (trips, {"trip_id", "route_id", "service_id"}),
        (stop_times, {"trip_id", "stop_id", "stop_sequence", "arrival_time", "departure_time"}),
        (routes, {"route_id"}),
        (stops, {"stop_id"}),
    ):
        if required - set(table.columns):
            missing = sorted(required - set(table.columns))
            raise ValueError(f"GTFS table missing required columns: {missing}")
    if trips["trip_id"].duplicated().any() or routes["route_id"].duplicated().any():
        raise ValueError("trips.txt trip_id and routes.txt route_id must be unique.")
    if stops["stop_id"].duplicated().any():
        raise ValueError("stops.txt stop_id must be unique.")
    trips = trips[trips["service_id"].isin(service_ids)]
    if trips.empty:
        raise ValueError("No trips match the selected service_ids.")
    frequencies = data.get("frequencies")
    if frequencies is not None and "trip_id" in frequencies:
        templates = set(frequencies["trip_id"]) & set(trips["trip_id"])
        if templates:
            raise ValueError(
                "Selected trips use frequencies.txt templates; expand them into scheduled trips "
                "before running the direct bay check."
            )
    stop_times = stop_times[stop_times["trip_id"].isin(trips["trip_id"])].copy()
    if stop_times.empty or set(trips["trip_id"]) - set(stop_times["trip_id"]):
        raise ValueError("One or more selected trips have no stop_times rows.")
    sequence = pd.to_numeric(stop_times["stop_sequence"], errors="coerce")
    if sequence.isna().any() or (sequence % 1 != 0).any():
        raise ValueError("Selected stop_sequence values must be integers.")
    stop_times["stop_sequence"] = sequence.astype(int)
    if stop_times.duplicated(["trip_id", "stop_sequence"]).any():
        raise ValueError("Duplicate stop_sequence within a trip.")
    stop_times = stop_times.sort_values(["trip_id", "stop_sequence"])
    first = stop_times.groupby("trip_id", sort=False).head(1).copy()
    first["event"] = "DEPARTURE"
    first["scheduled_time"] = first["departure_time"]
    last = stop_times.groupby("trip_id", sort=False).tail(1).copy()
    last["event"] = "ARRIVAL"
    last["scheduled_time"] = last["arrival_time"]
    events = pd.concat([first, last], ignore_index=True)
    if events["scheduled_time"].astype(str).str.strip().eq("").any():
        raise ValueError("Selected trips have untimed first departures or last arrivals.")
    events["minute"] = events["scheduled_time"].map(scheduled_minute)
    if "direction_id" not in trips:
        trips["direction_id"] = ""
    for col in ("route_short_name", "route_long_name"):
        if col not in routes:
            routes[col] = ""
    routes["route"] = routes["route_short_name"].where(
        routes["route_short_name"].ne(""), routes["route_long_name"]
    )
    routes["route"] = routes["route"].where(routes["route"].ne(""), routes["route_id"])
    trips = trips.merge(routes[["route_id", "route"]], on="route_id", validate="many_to_one")
    events = events.merge(
        trips[["trip_id", "route", "direction_id"]], on="trip_id", validate="many_to_one"
    )
    for col in ("stop_code", "stop_name"):
        if col not in stops:
            stops[col] = ""
    events = events.merge(
        stops[["stop_id", "stop_code", "stop_name"]],
        on="stop_id", how="left", validate="many_to_one", indicator=True,
    )
    if events["_merge"].ne("both").any():
        raise ValueError("Selected endpoints reference stops absent from stops.txt.")
    events = events.drop(columns=["_merge"])
    if stop_ids or stop_codes:
        selected = pd.Series(False, index=events.index)
        if stop_ids:
            selected |= events["stop_id"].isin([str(value) for value in stop_ids])
        if stop_codes:
            selected |= events["stop_code"].isin([str(value) for value in stop_codes])
        events = events[selected].copy()
        if events.empty:
            raise ValueError("No terminal events match STOP_ID_FILTER or STOP_CODE_FILTER.")
    return events


def detect_conflicts(events: pd.DataFrame, selection: str) -> pd.DataFrame:
    """Emit one pairwise row per distinct-trip conflict at one stop/minute."""
    rows = []
    for (stop_id, minute), group in events.groupby(["stop_id", "minute"], sort=True):
        visits = []
        for trip_id, trip in group.groupby("trip_id", sort=True):
            first = trip.iloc[0]
            visits.append(
                (str(trip_id), str(first["route"]), str(first["direction_id"]),
                 "/".join(sorted(set(trip["event"]))))
            )
        if len(visits) < 2:
            continue
        stop = group.iloc[0]
        for left, right in itertools.combinations(visits, 2):
            rows.append({
                "Service Selection": selection,
                "Time": f"{minute // 60:02d}:{minute % 60:02d}",
                "Stop ID": str(stop_id),
                "Stop Code": str(stop["stop_code"]),
                "Stop Name": str(stop["stop_name"]),
                "Route 1": left[1], "Direction 1": left[2],
                "Trip 1": left[0], "Event 1": left[3],
                "Route 2": right[1], "Direction 2": right[2],
                "Trip 2": right[0], "Event 2": right[3],
            })
    return pd.DataFrame(rows, columns=OUTPUT_COLUMNS)


def run() -> pd.DataFrame:
    """Analyze the configured feed and write a plain CSV plus run log."""
    if GTFS_PATH.startswith("your_") or OUTPUT_FOLDER.startswith("your_"):
        raise ValueError("Configure GTFS_PATH and OUTPUT_FOLDER before running.")
    data = read_gtfs(GTFS_PATH)
    ids = select_service_ids(data, SERVICE_DATE, CALENDAR_SERVICE_IDS)
    events = terminal_events(data, ids, STOP_ID_FILTER, STOP_CODE_FILTER)
    selection = SERVICE_DATE or ";".join(ids)
    conflicts = detect_conflicts(events, selection)
    out = Path(OUTPUT_FOLDER)
    out.mkdir(parents=True, exist_ok=True)
    if Path(OUTPUT_FILENAME).name != OUTPUT_FILENAME or not OUTPUT_FILENAME.endswith(".csv"):
        raise ValueError("OUTPUT_FILENAME must be a CSV basename.")
    if Path(RUN_LOG_FILENAME).name != RUN_LOG_FILENAME:
        raise ValueError("RUN_LOG_FILENAME must be a basename.")
    report = out / OUTPUT_FILENAME
    temporary = report.with_suffix(report.suffix + ".tmp")
    conflicts.to_csv(temporary, index=False)
    os.replace(temporary, report)
    details = (
        f"GTFS_PATH={GTFS_PATH}\nSERVICE_DATE={SERVICE_DATE}\n"
        f"SERVICE_IDS_USED={ids}\nSTOP_ID_FILTER={STOP_ID_FILTER}\n"
        f"STOP_CODE_FILTER={STOP_CODE_FILTER}\n"
        "MODE=scheduled first-stop departures and last-stop arrivals only\n"
        "BLOCKS=ignored; LAYOVERS=ignored; BAY_CAPACITY=one bus per stop_id\n"
        "TIME_RESOLUTION=minute (seconds floored; hours >= 24 preserved)\n"
        f"ENDPOINT_EVENTS_SCREENED={len(events)}\n"
        f"CONFLICT_PAIRS={len(conflicts)}\n"
    )
    (out / RUN_LOG_FILENAME).write_text(details, encoding="utf-8")
    logging.info(
        "Screened %s endpoints, found %s conflict pairs: %s",
        len(events), len(conflicts), report,
    )
    return conflicts


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    try:
        run()
    except (ValueError, OSError, pd.errors.ParserError) as exc:
        logging.error("Direct bay conflict check failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
