"""Flag direct GTFS stop-visit conflicts without vehicle blocking.

Screen *all* stop_times rows, including intermediate stops. When arrival and
departure are explicitly scheduled, a vehicle is counted at that stop during
every minute from arrival through departure (inclusive). When only one time
is provided, only that observed scheduled minute is counted. Fully untimed
visits are skipped and disclosed; no intermediate times are interpolated.

Two *different trips* scheduled at the same GTFS stop_id in the same minute
are flagged. The script ignores block_id, layovers between trips, deadheads,
TODS and inferred bus locations. It assumes each stop_id represents a
single physical bay. Results are schedule preflight flags, not proof of
simultaneous physical vehicle occupancy or a facility-capacity analysis.

Choose exactly one SERVICE_DATE (calendar-aware) or CALENDAR_SERVICE_IDS.
Without that selection, unrelated service days could produce false conflicts.
GTFS times beyond 24:00 remain on their originating service day and are not
collapsed to clock time. Seconds are floored to the scheduled minute.

Output: one plain CSV row per pair of distinct trips at the same bay/minute,
with a header-only CSV when there are no conflicts. The run log records the
selection and number of screened, timed/untimed visits. An empty stop-filter
selection is an error rather than being reported as a clean schedule.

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
# screen every scheduled stop visit in the selected trips. Filters are a union.
STOP_ID_FILTER: list[str] = []
STOP_CODE_FILTER: list[str] = []

OUTPUT_FILENAME = "gtfs_direct_bay_conflicts.csv"
RUN_LOG_FILENAME = "gtfs_direct_bay_conflicts_runlog.txt"

# === END CONFIG ===

REQUIRED_GTFS_FILES = ("trips.txt", "stop_times.txt", "routes.txt", "stops.txt")
OPTIONAL_GTFS_FILES = ("calendar.txt", "calendar_dates.txt", "frequencies.txt")

OUTPUT_COLUMNS = [
    "Service Selection",
    "Time",
    "Stop ID",
    "Stop Code",
    "Stop Name",
    "Route 1",
    "Direction 1",
    "Trip 1",
    "Stop Sequence 1",
    "Arrival 1",
    "Departure 1",
    "Event 1",
    "Route 2",
    "Direction 2",
    "Trip 2",
    "Stop Sequence 2",
    "Arrival 2",
    "Departure 2",
    "Event 2",
]


def read_gtfs(path: str) -> dict[str, pd.DataFrame]:
    """Read the required/optional GTFS text tables from a folder or ZIP."""
    source = Path(path)
    names = REQUIRED_GTFS_FILES + OPTIONAL_GTFS_FILES
    if source.is_dir():
        contents = {
            name: (source / name).read_bytes() for name in names if (source / name).is_file()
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


def scheduled_second(value: str) -> int:
    """Return seconds since service-day midnight; preserve GTFS hours >= 24."""
    parts = str(value).strip().split(":")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Invalid GTFS stop time: {value!r}")
    hour, minute, second = map(int, parts)
    if minute >= 60 or second >= 60:
        raise ValueError(f"Invalid GTFS stop time: {value!r}")
    return hour * 3600 + minute * 60 + second


def scheduled_minute(value: str) -> int:
    """Floor a GTFS time to its scheduled service-day minute."""
    return scheduled_second(value) // 60


def stop_visit_events(
    data: dict[str, pd.DataFrame],
    service_ids: list[str],
    stop_ids: Optional[list[str]] = None,
    stop_codes: Optional[list[str]] = None,
) -> tuple[pd.DataFrame, int]:
    """Expand explicitly timed GTFS stop visits to occupied scheduled minutes.

    Both arrival and departure times define an inclusive hold. One known time
    counts at only its own minute. Fully untimed rows are excluded and counted,
    never interpolated. Multiple events belonging to a single trip never
    constitute a conflict with themselves.

    Returns:
        A (per-minute visits DataFrame, skipped untimed stop visit count) pair.
    """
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

    for col in ("stop_code", "stop_name"):
        if col not in stops:
            stops[col] = ""
    stop_times = stop_times.merge(
        stops[["stop_id", "stop_code", "stop_name"]],
        on="stop_id",
        how="left",
        validate="many_to_one",
        indicator=True,
    )
    if stop_times["_merge"].ne("both").any():
        raise ValueError("Selected stop_times reference stops absent from stops.txt.")
    stop_times = stop_times.drop(columns=["_merge"])
    if stop_ids or stop_codes:
        selected = pd.Series(False, index=stop_times.index)
        if stop_ids:
            selected |= stop_times["stop_id"].isin([str(value) for value in stop_ids])
        if stop_codes:
            selected |= stop_times["stop_code"].isin([str(value) for value in stop_codes])
        stop_times = stop_times[selected].copy()
        if stop_times.empty:
            raise ValueError("No stop visits match STOP_ID_FILTER or STOP_CODE_FILTER.")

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
    stop_times = stop_times.merge(
        trips[["trip_id", "route", "direction_id"]], on="trip_id", validate="many_to_one"
    )

    untimed = stop_times["arrival_time"].str.strip().eq("") & (
        stop_times["departure_time"].str.strip().eq("")
    )
    skipped = int(untimed.sum())
    if skipped:
        logging.warning(
            "Skipped %d untimed stop visit(s); no stop occupancy can be inferred.",
            skipped,
        )
    rows = []
    columns = [
        "trip_id",
        "stop_id",
        "stop_code",
        "stop_name",
        "stop_sequence",
        "arrival_time",
        "departure_time",
        "route",
        "direction_id",
    ]
    for (
        trip_id,
        stop_id,
        code,
        name,
        sequence,
        arrival,
        departure,
        route,
        direction,
    ) in stop_times.loc[~untimed, columns].itertuples(index=False, name=None):
        arrival = str(arrival).strip()
        departure = str(departure).strip()
        start = scheduled_second(arrival) if arrival else None
        end = scheduled_second(departure) if departure else None
        if start is not None and end is not None and end < start:
            raise ValueError(f"Trip {trip_id} stop_sequence {sequence} departs before it arrives.")
        first_minute = scheduled_minute(arrival or departure)
        last_minute = scheduled_minute(departure or arrival)
        for minute in range(first_minute, last_minute + 1):
            if start is None:
                event = "DEPARTURE"
            elif end is None:
                event = "ARRIVAL"
            elif first_minute == last_minute:
                event = "ARRIVAL/DEPARTURE"
            elif minute == first_minute:
                event = "ARRIVAL"
            elif minute == last_minute:
                event = "DEPARTURE"
            else:
                event = "DWELL"
            rows.append(
                {
                    "trip_id": trip_id,
                    "stop_id": stop_id,
                    "stop_code": code,
                    "stop_name": name,
                    "stop_sequence": sequence,
                    "arrival_time": arrival,
                    "departure_time": departure,
                    "route": route,
                    "direction_id": direction,
                    "minute": minute,
                    "event": event,
                }
            )

    events = pd.DataFrame(rows)
    if events.empty:
        raise ValueError("No explicitly timed stop visits remain in the selected stops.")
    return events, skipped


def detect_conflicts(events: pd.DataFrame, selection: str) -> pd.DataFrame:
    """Emit one pairwise row per distinct-trip conflict at one stop/minute."""
    rows = []
    shared = events.loc[events.duplicated(["stop_id", "minute"], keep=False)]
    for (stop_id, minute), group in shared.groupby(["stop_id", "minute"], sort=True):
        visits = []
        for trip_id, trip in group.groupby("trip_id", sort=True):
            first = trip.iloc[0]
            visits.append(
                (
                    str(trip_id),
                    str(first["route"]),
                    str(first["direction_id"]),
                    str(first["stop_sequence"]),
                    str(first["arrival_time"]),
                    str(first["departure_time"]),
                    "/".join(sorted(set(trip["event"]))),
                )
            )
        if len(visits) < 2:
            continue
        stop = group.iloc[0]
        minute_number = int(minute)
        for left, right in itertools.combinations(visits, 2):
            rows.append(
                {
                    "Service Selection": selection,
                    "Time": f"{minute_number // 60:02d}:{minute_number % 60:02d}",
                    "Stop ID": str(stop_id),
                    "Stop Code": str(stop["stop_code"]),
                    "Stop Name": str(stop["stop_name"]),
                    "Route 1": left[1],
                    "Direction 1": left[2],
                    "Trip 1": left[0],
                    "Stop Sequence 1": left[3],
                    "Arrival 1": left[4],
                    "Departure 1": left[5],
                    "Event 1": left[6],
                    "Route 2": right[1],
                    "Direction 2": right[2],
                    "Trip 2": right[0],
                    "Stop Sequence 2": right[3],
                    "Arrival 2": right[4],
                    "Departure 2": right[5],
                    "Event 2": right[6],
                }
            )
    return pd.DataFrame(rows, columns=OUTPUT_COLUMNS)


def run() -> pd.DataFrame:
    """Analyze the configured feed and write a plain CSV plus run log."""
    if GTFS_PATH.startswith("your_") or OUTPUT_FOLDER.startswith("your_"):
        raise ValueError("Configure GTFS_PATH and OUTPUT_FOLDER before running.")
    data = read_gtfs(GTFS_PATH)
    ids = select_service_ids(data, SERVICE_DATE, CALENDAR_SERVICE_IDS)
    events, skipped = stop_visit_events(data, ids, STOP_ID_FILTER, STOP_CODE_FILTER)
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
        "MODE=all explicitly timed stop visits, including scheduled arrival-departure holds\n"
        "BLOCKS=ignored; LAYOVERS=ignored; BAY_CAPACITY=one bus per stop_id\n"
        "TIME_RESOLUTION=minute (seconds floored; hours >= 24 preserved)\n"
        f"TIMED_STOP_MINUTES_SCREENED={len(events)}\n"
        f"UNTIMED_STOP_VISITS_SKIPPED={skipped}\n"
        f"CONFLICT_PAIRS={len(conflicts)}\n"
    )
    (out / RUN_LOG_FILENAME).write_text(details, encoding="utf-8")
    logging.info(
        "Screened %s stop-minutes (%s untimed visits skipped), found %s conflict pairs: %s",
        len(events),
        skipped,
        len(conflicts),
        report,
    )
    return conflicts


def main() -> int:
    """Run the configured check, returning 2 for placeholders and 1 for errors."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    if GTFS_PATH.startswith("your_") or OUTPUT_FOLDER.startswith("your_"):
        logging.warning("Configure GTFS_PATH and OUTPUT_FOLDER before running.")
        return 2
    try:
        run()
    except (ValueError, OSError, pd.errors.ParserError) as exc:
        logging.error("Direct bay conflict check failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
