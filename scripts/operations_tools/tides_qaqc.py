"""Check TIDES data coverage before interpreting operational reports.

Inputs
------
Revenue trips and optional stop visits, optional fixed-schedule GTFS feeds,
and optional rejected visits from CLEVER. A trip match audit can stand in for
the trip table for a schedule-only review. Never use a missing row as proof
that a trip was canceled.

Outputs
-------
analysis_readiness.csv summarizes evidence by route. Detail tables identify
dates, blocks, directions, hours, vehicles, unmatched rows and shared slots.
route_month.csv shows trip and visit coverage for each route and calendar month.
Set both dates to include months missing from every route. Without GTFS, a month
with no records is flagged but may have had no service, and other months read
NOT_COMPARED.
With GTFS and visits, avl_coverage.csv screens each service day for missing
actual observations by route, GTFS timepoint and scheduled timepoint hour.
The run log records the period, input paths, thresholds and counting rules.

Limitations
-----------
Uses service-local times as written. Requires feed coverage for the requested
period for schedule comparisons. The AVL screen uses explicit GTFS timepoints
only. Use --check-stop-ids with native GTFS IDs. Otherwise a unique scheduled
time can also link a vendor timepoint. Unmatched observations can look like gaps.
This is a planning diagnostic, not a certification of schema compliance.

Typical usage
-------------
Set DATA_FOLDER to a completed pilot run or a folder with CSV or Parquet trip records.
A folder of monthly files such as trips_performed_2026-01.parquet is read as one table.
Paste into a notebook cell or use --help at the command line. To examine an
incomplete export, set both dates and the expected route IDs explicitly.
For one day, use --service-date 2026-01-05 with --data-folder and --gtfs.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import logging
import math
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, List, NamedTuple, Optional, Sequence

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
DATA_FOLDER = r""  # A run_... folder, its clever folder or a TIDES folder.
TRIPS_PERFORMED = r""  # Optional explicit file paths override discovery.
STOP_VISITS = r""
GTFS = r""  # ZIP, extracted feed or dated signup CSV. Optional for native TIDES.
UNMATCHED_VISITS = r""
CROSSWALK = r""  # Optional crosswalk for blank-vehicle hashes.
OUTPUT_DIR = r""  # Blank creates a new timestamped folder beside the inputs.
SERVICE_DATE = ""  # One service day, YYYY-MM-DD. Leave the range below blank.
START_DATE = ""  # Inclusive YYYY-MM-DD. Set both or neither.
END_DATE = ""
ROUTES = ()  # Strings, exact route_id. Empty includes all routes in scope.
NO_EVENTS = ()  # Route IDs with intentional event omissions.
CHECK_STOP_IDS = False  # Enable only when visits use GTFS stop_id values.
MIN_COVERAGE = 90.0  # Review threshold in percent. Set local policy here.
MIN_AVL_EXPECTED = 5  # Smaller groups are labeled separately unless completely unobserved.
MIN_DAYS = 2  # Minimum observed dates per analysis and route.
# === END CONFIG ===

LOG = logging.getLogger("tides_qaqc")
Row = dict[str, str]
Key = tuple[str, str]
WEEK = "monday tuesday wednesday thursday friday saturday sunday".split()
MONTHLY_TABLES = ("trips_performed", "stop_visits")
TIME_FIELDS = (
    "schedule_arrival_time",
    "schedule_departure_time",
    "actual_arrival_time",
    "actual_departure_time",
)


class Point(NamedTuple):
    """A scheduled timepoint, with local service seconds and the source's sequence."""

    seq: int
    stop_id: str
    clock: int | None


class Slot(NamedTuple):
    """One scheduled trip definition in a GTFS feed."""

    route: str
    service: str
    block: str
    direction: str
    start: str
    points: tuple[Point, ...]
    stops: frozenset[str]


class Visit(NamedTuple):
    """Only the evidence needed to evaluate a stop visit."""

    seq: int
    arrival: int | None
    departure: int | None
    scored: bool
    apc: bool
    issues: tuple[str, ...]
    observation: Point | None = None


def rows(handle: Any, name: str, required: str = "") -> Iterator[Row]:
    """Read identifiers as text and reject ragged rows and duplicate headers."""
    reader = csv.DictReader(handle)
    fields = reader.fieldnames or []
    missing = set(required.split()) - set(fields)
    if not fields or missing or len(set(fields)) != len(fields):
        raise ValueError(f"{name} has invalid headings. Missing fields {sorted(missing)}")
    for row in reader:
        if None in row or None in row.values():
            raise ValueError(f"Check column count in {name} at line {reader.line_num}")
        yield {k: v.strip() for k, v in row.items()}


def _parquet_rows(
    path: Path, required: str = "", fields: set[str] | None = None, header: bool = False
) -> Iterator[dict[str, str]]:
    """Stream one row group at a time with the same text and blank rules as CSV."""
    try:
        from importlib import import_module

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
            missing = set(required.split()) - set(names)
            if not names or not all(names) or len(names) != len(set(names)) or missing:
                raise ValueError(f"Invalid headings or missing fields {sorted(missing)}")
            if header:
                yield dict.fromkeys(names, "")
                return
            selected = [c for c in names if fields is None or c in fields]
            for i in range(reader.num_row_groups):
                batch = reader.read_row_group(i, columns=selected)
                if any(field.type != pa.string() for field in batch.schema):
                    batch = batch.cast(pa.schema([(c, pa.string()) for c in batch.column_names]))
                keys = batch.column_names
                for part in batch.to_batches():
                    arrays = [col.to_numpy(zero_copy_only=False) for col in part.columns]
                    for row in zip(*arrays):
                        yield {k: v.strip() if v is not None else "" for k, v in zip(keys, row)}
    except Exception as exc:
        raise ValueError(f"Could not read Parquet table {path}: {exc}") from exc


def _table_files(path: Path, stem: str, *, optional: bool = False) -> list[Path]:
    """Return a table file, or a folder's files whose names contain the table name."""
    if not path.is_dir():
        return [path]
    files = sorted(
        p
        for p in path.iterdir()
        if p.is_file() and stem in p.name.casefold() and p.suffix.casefold() in {".csv", ".parquet"}
    )
    if not files and not optional:
        raise ValueError(f"No {stem} CSV or Parquet file in {path}")
    if len({p.suffix.casefold() for p in files}) > 1:
        raise ValueError(
            f"Multiple {stem} formats in {path}. Both CSV and Parquet match. Keep one format."
        )
    return files


def _table_path(base: Path, stem: str) -> Path:
    """Use the same folder matches as explicit inputs, keeping diagnostics single-file."""
    if stem in MONTHLY_TABLES:
        files = _table_files(base, stem, optional=True)
        if len(files) > 1:
            return base
        return files[0] if files else base / (stem + ".csv")
    choices = [
        p
        for p in base.iterdir()
        if p.is_file() and p.stem.casefold() == stem and p.suffix.casefold() in {".csv", ".parquet"}
    ]
    if len(choices) > 1:
        raise ValueError(f"Multiple {stem} files in {base}. Specify the file explicitly.")
    return choices[0] if choices else base / (stem + ".csv")


def read(path: Path, required: str = "") -> Iterator[Row]:
    """Open a CSV or GTFS text table, accepting an optional BOM."""
    if path.suffix.casefold() == ".parquet":
        yield from _parquet_rows(path, required)
        return
    with path.open(encoding="utf-8-sig", newline="") as handle:
        yield from rows(handle, path.name, required)


def read_table(path: Path, stem: str, required: str) -> Iterator[Row]:
    """Stream a table from one file or a folder, reporting dates found in several files."""
    first_seen: dict[str, Path] = {}
    shared = set()
    files = _table_files(path, stem)
    for file in files:
        for row in read(file, required):
            d = day(row["service_date"])
            if first_seen.setdefault(d, file) != file:
                shared.add(d)
            yield row
    if len(files) > 1:
        LOG.info("Read %d %s files from %s", len(files), stem, path)
    if shared:
        LOG.warning(
            "%d service dates appear in more than one %s file. Trips repeated across files "
            "are reported as ambiguous.",
            len(shared),
            stem,
        )


def table(gtfs: Path, name: str, required: str, optional: bool = False) -> Iterator[Row]:
    """Read one table from a folder or a zip with one feed and optional prefix."""
    if gtfs.is_dir():
        if not optional or (gtfs / name).is_file():
            yield from read(gtfs / name, required)
        return
    with zipfile.ZipFile(gtfs) as archive:
        files = [
            f for f in archive.namelist() if Path(f).name == name and "__MACOSX" not in f.split("/")
        ]
        if not files and optional:
            return
        if len(files) != 1:
            raise ValueError(f"Expected exactly one {name} in {gtfs}")
        with archive.open(files[0]) as raw:
            with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as handle:
                yield from rows(handle, name, required)


@lru_cache(maxsize=4096)
def day(value: str) -> str:
    """Normalize GTFS, ISO and US dates to service dates."""
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"Invalid service date {value!r}")


def seconds(value: str, service: str) -> int | None:
    """Read local ISO stamps or service clocks, including hours past 24."""
    if not value:
        return None
    try:
        if "T" in value or " " in value:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
            return int((stamp - datetime.fromisoformat(service)).total_seconds())
        parts = value.split(":")
        if len(parts) not in (2, 3):
            return None
        h, m = map(int, parts[:2])
        s = int(float(parts[2])) if len(parts) == 3 else 0
        return h * 3600 + m * 60 + s if h >= 0 and 0 <= m < 60 and 0 <= s < 60 else None
    except (ValueError, OverflowError):
        return None


def calendar(gtfs: Path, dates: list[str]) -> dict[str, set[str]]:
    """Expand service calendars and apply additions and removals exactly once."""
    active = {d: set() for d in dates}
    bounds = []
    seen = set()
    for row in table(
        gtfs, "calendar.txt", "service_id start_date end_date " + " ".join(WEEK), True
    ):
        start, end = day(row["start_date"]), day(row["end_date"])
        sid = row["service_id"]
        if start > end or sid in seen or any(row[w] not in ("0", "1") for w in WEEK):
            raise ValueError(f"Check calendar.txt for service {sid}")
        seen.add(sid)
        bounds.extend([start, end])
        for d in dates:
            if start <= d <= end and row[WEEK[date.fromisoformat(d).weekday()]] == "1":
                active[d].add(sid)
    exceptions = set()
    for row in table(gtfs, "calendar_dates.txt", "service_id date exception_type", True):
        d, sid, code = day(row["date"]), row["service_id"], row["exception_type"]
        if (d, sid) in exceptions or code not in ("1", "2"):
            raise ValueError(f"Invalid calendar exception for {sid} on {d}")
        exceptions.add((d, sid))
        bounds.append(d)
        if d in active:
            if code == "1":
                active[d].add(sid)
            else:
                active[d].discard(sid)
    if not bounds or min(bounds) > dates[0] or max(bounds) < dates[-1]:
        raise ValueError("GTFS does not span the period. Supply the governing feed or omit GTFS.")
    return active


def load_schedule(gtfs: Path, routes: set[str], dates: list[str]) -> dict[Key, Slot]:
    """Apply the CLEVER converter's inclusive signup windows before loading GTFS.

    A service date must have exactly one feed. Each feed's calendar decides
    which trips should run, including exceptions and trips after midnight.
    """
    if gtfs.is_dir() or gtfs.suffix.casefold() != ".csv":
        return load_feed(gtfs, routes, dates)
    windows = sorted(read(gtfs, "signup start_date end_date gtfs"), key=lambda r: r["start_date"])
    seen: set[str] = set()
    remaining = set(dates)
    previous = ""
    selected: dict[Path, list[str]] = defaultdict(list)
    for row in windows:
        label = row["signup"]
        if not label or label in seen or not row["gtfs"]:
            raise ValueError("Each signup needs a unique name and a GTFS path.")
        seen.add(label)
        start, end = row["start_date"], row["end_date"]
        if day(start) != start or day(end) != end:
            raise ValueError("Use YYYY-MM-DD for GTFS signup dates.")
        if start > end or start <= previous:
            raise ValueError(f"Reversed or overlapping signup dates at {label}")
        previous = end
        chosen = [d for d in dates if start <= d <= end]
        if chosen:
            selected[gtfs.parent / row["gtfs"]].extend(chosen)
            remaining.difference_update(chosen)
            LOG.info("GTFS signup %s covers %s through %s", label, chosen[0], chosen[-1])
    if remaining:
        raise ValueError(f"No GTFS signup covers service date {min(remaining)}")
    slots: dict[Key, Slot] = {}
    for path, subset in selected.items():
        slots.update(load_feed(path, routes, subset))
    return slots


def load_feed(gtfs: Path, routes: set[str], dates: list[str]) -> dict[Key, Slot]:
    """Index actual date and trip pairs, counting only explicit GTFS timepoints."""
    active = calendar(gtfs, dates)
    trips = {}
    stops = defaultdict(set)
    for row in table(gtfs, "trips.txt", "route_id service_id trip_id"):
        if routes and row["route_id"] not in routes:
            continue
        tid = row["trip_id"]
        if not tid or tid in trips:
            raise ValueError(f"Blank or repeated GTFS trip_id {tid!r}")
        trips[tid] = row
    if any(r["trip_id"] in trips for r in table(gtfs, "frequencies.txt", "trip_id", True)):
        raise ValueError(
            "Frequency service requires expanded departures. Omit GTFS to check TIDES."
        )
    first: dict[str, tuple[int, str]] = {}
    points: dict[str, list[Point]] = defaultdict(list)
    for row in table(gtfs, "stop_times.txt", "trip_id stop_sequence departure_time"):
        tid = row["trip_id"]
        if tid in trips:
            if row.get("stop_id"):
                stops[tid].add(row["stop_id"])
            seq = int(row["stop_sequence"])
            clock = row["departure_time"] or row.get("arrival_time", "")
            if tid not in first or first[tid][0] > seq:
                first[tid] = (seq, clock)
            if row.get("timepoint") == "1":
                points[tid].append(Point(seq, row.get("stop_id", ""), seconds(clock, dates[0])))
    slots = {}
    for tid, row in trips.items():
        sid = row["service_id"]
        if tid not in first:
            raise ValueError(f"No stop_times for {tid}")
        slot = Slot(
            row["route_id"],
            sid,
            row.get("block_id", ""),
            row.get("direction_id", ""),
            first[tid][1],
            tuple(sorted(points[tid], key=lambda p: p.seq)),
            frozenset(stops[tid]),
        )
        for d in dates:
            if sid in active[d]:
                slots[d, tid] = slot
    return slots


def numeric(value: str) -> bool:
    """Accept finite nonnegative counts, including genuine zeros."""
    try:
        return math.isfinite(float(value)) and float(value) >= 0
    except ValueError:
        return False


def parse_visit(r: Row, d: str) -> Visit:
    """Keep scoring, running time and passenger-count evidence independent."""
    issues = []
    try:
        seq = int(r["trip_stop_sequence"])
        if seq < 0:
            raise ValueError
    except ValueError:
        seq = -1
        issues.append("invalid_sequence")
    sa, sd, a, b = stamps = [seconds(r.get(f, ""), d) for f in TIME_FIELDS]
    if any(r.get(f) and t is None for f, t in zip(TIME_FIELDS, stamps)):
        issues.append("invalid_visit_time")
    if a is not None and b is not None and b < a:
        issues.append("negative_dwell")
    tp = r.get("timepoint", "true").lower() in ("1", "1.0", "true", "yes", "t")
    rel = (r.get("schedule_relationship") or "Scheduled").lower()
    scored = (
        tp
        and rel == "scheduled"
        and ((sd is not None and b is not None) or (sa is not None and a is not None))
    )
    apc = True
    for metric in ("boarding", "alighting"):
        values = [
            v
            for k, v in r.items()
            if k.startswith(metric + "_") and k[len(metric) + 1 :].isdigit() and v
        ]
        if any(not numeric(v) for v in values):
            issues.append("invalid_apc")
        apc = apc and bool(values) and all(numeric(v) for v in values)
    if rel in ("skipped", "canceled", "cancelled"):
        return Visit(seq, None, None, False, False, tuple(issues))
    observation = None
    if tp and rel == "scheduled" and seq >= 0 and (a is not None or b is not None):
        order = r.get("scheduled_stop_sequence", "")
        observation = Point(
            int(order) if order.isdecimal() else -1,
            r.get("stop_id", ""),
            sd if sd is not None else sa,
        )
    return Visit(seq, a, b, scored, apc, tuple(issues), observation)


def visit_summary(events: list[Visit]) -> tuple[int, bool, int, set[str]]:
    """Flag order problems and require a later arrival after an observed departure."""
    flags = {item for v in events for item in v.issues}
    counts = Counter(v.seq for v in events)
    if any(n > 1 for n in counts.values()):
        flags.add("duplicate_sequence")
    if counts and max(counts) - min(counts) + 1 != len(counts):
        flags.add("sequence_gap")
    previous = None
    runtime = False
    scored = apc = 0
    for v in sorted(events, key=lambda x: x.seq):
        if v.seq < 0 or counts[v.seq] != 1:
            continue
        scored += int(v.scored)
        apc += int(v.apc)
        if previous is not None and v.arrival is not None:
            if v.arrival < previous:
                flags.add("negative_runtime")
            elif v.arrival > previous:
                runtime = True
        if v.departure is not None:
            previous = v.departure
    return (
        scored,
        runtime and not flags.intersection({"negative_runtime", "negative_dwell"}),
        apc,
        flags,
    )


def percent(n: int, total: int) -> float | str:
    """Leave an undefined denominator blank."""
    return round(100 * n / total, 2) if total else ""


def write(out: Path, name: str, fields: str, records: Any) -> None:
    """Create a new report without overwriting a prior file."""
    with (out / f"{name}.csv").open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields.split())
        writer.writerows(records)


def rejected_visits(
    args: argparse.Namespace, slots: dict[Key, Slot], hits: dict[Key, list[Row]], out: Path
) -> Counter:
    """Attribute CLEVER rejects only after checking the token and scheduled time."""
    counts: Counter = Counter()
    summary: Counter = Counter()
    if args.unmatched_visits:
        ids: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        if args.crosswalk and slots:
            token = defaultdict(set)
            for r in read(Path(args.crosswalk), "route tsde_trip_id gtfs_trip_id"):
                token[r["route"], r["gtfs_trip_id"]].add(r["tsde_trip_id"])
            for (d, tid), slot in slots.items():
                for source in token[slot.route, tid]:
                    raw = f"{d}||{source}||".encode()
                    perf = "perf_" + hashlib.sha1(raw).hexdigest()[:16]
                    ids[d, slot.route, perf].add(tid)
        for r in read(Path(args.unmatched_visits), "service_date trip_id_performed"):
            d, route = day(r["service_date"]), r.get("route_id", "")
            if not args.start_date <= d <= args.end_date or (
                args.routes and route and route not in args.routes
            ):
                continue
            candidates = ids.get((d, route, r["trip_id_performed"]), set())
            tid = block = ""
            status = "unresolved"
            if len(candidates) == 1 and not r.get("vehicle_id"):
                candidate = next(iter(candidates))
                slot = slots[d, candidate]
                seq = r.get("scheduled_stop_sequence", "")
                clock = seconds(r.get("schedule_departure_time", ""), d)
                if (
                    seq.isdigit()
                    and 1 <= int(seq) <= len(slot.points)
                    and clock is not None
                    and clock == slot.points[int(seq) - 1].clock
                ):
                    tid, block = candidate, slot.block
                    status = "trip_recorded" if hits.get((d, tid)) else "no_trip_record"
            actual = any(r.get(k) for k in TIME_FIELDS[2:])
            summary[route, d, block, tid, status, bool(r.get("vehicle_id")), actual] += 1
            counts[route] += 1
    write(
        out,
        "rejected_visits",
        "route_id service_date block_id trip_id link_status vehicle_present actual_present rows",
        ((*key, count) for key, count in sorted(summary.items())),
    )
    return counts


def match_point(slot: Slot, observation: Point, check_stop_ids: bool) -> Point | None:
    """Resolve one actual visit without relying on its actual time or position in the file."""
    stop = observation.stop_id
    candidates = [p for p in slot.points if stop and p.stop_id == stop]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates and (check_stop_ids or stop in slot.stops):
        return None
    # On a loop a vendor timepoint order can equal another call's GTFS
    # sequence. Prefer the scheduled clock, as in clever_to_tides.
    if observation.clock is not None:
        timed = [p for p in (candidates or slot.points) if p.clock == observation.clock]
        if len(timed) == 1:
            return timed[0]
        if candidates and timed:
            candidates = timed
    by_order = [p for p in candidates if p.seq == observation.seq]
    return by_order[0] if len(by_order) == 1 else None


def observed_points(
    slot: Slot, visits: list[Visit], check_stop_ids: bool
) -> tuple[set[Point], int]:
    """Count duplicate rows once and discard conflicting matches on a performed sequence."""
    matches: dict[int, set[Point]] = defaultdict(set)
    unmatched = 0
    for visit in visits:
        if visit.observation is None:
            continue
        point = match_point(slot, visit.observation, check_stop_ids)
        if point is None:
            unmatched += 1
        else:
            matches[visit.seq].add(point)
    unique = {p for points in matches.values() if len(points) == 1 for p in points}
    return unique, unmatched


def avl_coverage(
    args: argparse.Namespace,
    slots: dict[Key, Slot],
    hits: dict[Key, list[Row]],
    events: dict[Key, list[Visit]],
    out: Path,
) -> None:
    """Screen actual observations against scheduled calls, including wholly missing trips.

    Count one observation per GTFS call, even with multiple vehicles. Keep
    cancellations visible but outside the expected count. Only a linked actual
    arrival or departure counts, regardless of whether OTP can be scored.
    """
    groups: dict[tuple[str, ...], Counter] = defaultdict(Counter)
    unmatched = 0
    for key, slot in slots.items():
        d, _ = key
        route = slot.route
        if route in args.no_events or not slot.points:
            continue
        records = hits.get(key, [])
        canceled = bool(records) and all(r["_cancel"] == "yes" for r in records)
        seen: set[Point] = set()
        for r in records:
            if (r.get("schedule_relationship") or "scheduled").lower() != "scheduled":
                continue
            visits = events.get((d, r["trip_id_performed"]), [])
            matches, missed = observed_points(slot, visits, args.check_stop_ids)
            seen.update(matches)
            unmatched += missed
        for point in slot.points:
            keys = [("route", route, "", "")]
            if point.stop_id:
                keys.append(("timepoint", "", point.stop_id, ""))
                keys.append(("route_timepoint", route, point.stop_id, ""))
            if point.clock is not None:
                hour = f"{point.clock // 3600:02d}"
                keys.append(("hour", "", "", hour))
                keys.append(("route_hour", route, "", hour))
            for group in keys:
                c = groups[(d, *group)]
                c["scheduled"] += 1
                c["canceled"] += int(canceled)
                c["observed"] += int(point in seen)
                c["no_trip_record"] += int(not records)

    if unmatched:
        LOG.warning(
            "%d actual timepoint visits could not be matched. Check stop IDs and "
            "scheduled clocks before interpreting AVL gaps.",
            unmatched,
        )
    if not groups:
        LOG.warning("No AVL comparisons. Check GTFS timepoint=1, selected routes and --no-events.")
    rows = []
    flagged = 0
    for group, c in sorted(groups.items()):
        expected = c["scheduled"] - c["canceled"]
        observed = c["observed"]
        if not expected:
            flag = "NO_EXPECTED"
        elif not observed:
            flag = "NO_OBSERVATIONS"
        elif expected < args.min_avl_expected:
            flag = "SMALL_SAMPLE"
        elif 100 * observed < args.min_coverage * expected:
            flag = "LOW_COVERAGE"
        else:
            flag = "OK"
        if flag in ("LOW_COVERAGE", "NO_OBSERVATIONS"):
            flagged += 1
        rows.append(
            (
                *group,
                c["scheduled"],
                c["canceled"],
                expected,
                observed,
                expected - observed,
                c["no_trip_record"],
                percent(observed, expected),
                flag,
            )
        )
    write(
        out,
        "avl_coverage",
        "service_date level route_id stop_id scheduled_hour scheduled canceled expected "
        "observed missing no_trip_record coverage_pct avl_flag",
        rows,
    )
    if flagged:
        LOG.warning("%d groups need AVL coverage review. See avl_coverage.csv.", flagged)


def schedule_reports(
    args: argparse.Namespace,
    slots: dict[Key, Slot],
    hits: dict[Key, list[Row]],
    scores: dict[Key, int],
    out: Path,
) -> dict[str, Counter]:
    """Count distinct scheduled departures and isolate fully unobserved blocks."""
    names = {
        "route_date": "route_id service_date",
        "block_date": "route_id service_date block_id",
        "direction_date": "route_id service_date direction_id",
        "hour_date": "route_id service_date scheduled_hour",
    }
    groups: dict[str, Any] = {name: defaultdict(Counter) for name in names}
    totals: dict[str, Counter] = defaultdict(Counter)
    exceptions = []
    for (d, tid), slot in sorted(slots.items()):
        route = slot.route
        records = hits.get((d, tid), [])
        n = len(records)
        canceled = sum(r["_cancel"] == "yes" for r in records)
        observed = max((scores.get((d, r["trip_id_performed"]), 0) for r in records), default=0)
        expected = len(slot.points)
        issues = []
        if not n:
            issues.append("no_record")
        if canceled:
            issues.append("explicit_cancellation")
        if n > 1:
            issues.append("shared_slot")
        if canceled and canceled < n:
            issues.append("conflicting_status")
            totals[route]["errors"] += 1
        compare = args.stop_visits and route not in args.no_events and n > canceled
        if compare and not observed:
            issues.append("no_scorable_timepoint")
        elif compare and expected and observed != expected:
            issues.append("timepoint_count_differs")
        if issues:
            exceptions.append(
                (
                    route,
                    d,
                    slot.block,
                    tid,
                    slot.direction,
                    slot.start,
                    n,
                    expected or "",
                    observed if compare else "",
                    "|".join(issues),
                )
            )
        counts = dict(
            scheduled=1,
            recorded=int(n > 0),
            missing=int(not n),
            canceled=int(canceled > 0),
            shared=int(n > 1),
            with_score=int(observed > 0),
            expected=expected if not canceled else 0,
            comparable=min(expected, observed) if not canceled else 0,
        )
        totals[route].update(counts)
        keys = {
            "route_date": (route, d),
            "direction_date": (route, d, slot.direction),
            "hour_date": (route, d, slot.start.partition(":")[0]),
        }
        if slot.block:
            keys["block_date"] = (route, d, slot.block)
        for name, key in keys.items():
            groups[name][key].update(counts)
    for name, fields in names.items():
        detail = []
        for key, c in sorted(groups[name].items()):
            route = key[0]
            pct = percent(c["recorded"], c["scheduled"])
            flag = "OK"
            if not c["recorded"]:
                flag = "NO_RECORDS"
            elif c["recorded"] * 100 < args.min_coverage * c["scheduled"]:
                flag = "LOW_COVERAGE"
            if name == "block_date" and flag == "NO_RECORDS":
                totals[route]["empty_blocks"] += 1
            if name == "route_date" and flag != "OK":
                totals[route]["low_days"] += 1
            show = args.stop_visits and route not in args.no_events
            available = c["scheduled"] - c["canceled"]
            otp_share = percent(c["with_score"], available) if show else ""
            if (
                name == "route_date"
                and show
                and available
                and (c["with_score"] * 100 < args.min_coverage * available)
            ):
                totals[route]["low_otp_days"] += 1
            detail.append(
                (
                    *key,
                    c["scheduled"],
                    c["recorded"],
                    c["missing"],
                    pct,
                    c["canceled"],
                    c["shared"],
                    c["with_score"] if show else "",
                    otp_share,
                    c["expected"] or "",
                    c["comparable"] if show and c["expected"] else "",
                    percent(c["comparable"], c["expected"]) if show else "",
                    flag,
                )
            )
        write(
            out,
            name,
            fields + " scheduled recorded missing coverage_pct canceled "
            "shared_slots slots_with_otp otp_slot_pct explicit_points scorable_capped "
            "point_count_pct schedule_flag",
            detail,
        )
    write(
        out,
        "schedule_exceptions",
        "route_id service_date block_id trip_id direction_id departure records "
        "explicit_timepoints scorable_best_record findings",
        exceptions,
    )
    return totals


def route_month(
    args: argparse.Namespace,
    dates: list[str],
    routes: set[str],
    slots: dict[Key, Slot],
    hits: dict[Key, list[Row]],
    data: list[Row],
    events: dict[Key, list[Visit]],
    scores: dict[Key, int],
    out: Path,
) -> dict[str, list[str]]:
    """Summarize every route and month in the period, including those without records.

    GTFS decides which months should have service. Without it, only a month with
    no records at all can be flagged, and it may simply have had no service.

    Returns:
        The months flagged NO_RECORDS for each route.
    """
    scope = Counter(d[:7] for d in dates)
    counts: dict[Key, Counter] = defaultdict(Counter)
    scheduled_days: dict[Key, set[str]] = defaultdict(set)
    record_days: dict[Key, set[str]] = defaultdict(set)
    for r in data:
        d = r["_day"]
        group = (r["route_id"], d[:7])
        record_days[group].add(d)
        c = counts[group]
        c["records"] += 1
        if r["_cancel"] != "yes":
            key = (d, r["trip_id_performed"])
            c["active"] += 1
            c["visited"] += int(key in events)
            c["otp"] += int(scores.get(key, 0) > 0)
    for (d, tid), slot in slots.items():
        group = (slot.route, d[:7])
        scheduled_days[group].add(d)
        counts[group]["scheduled"] += 1
        counts[group]["recorded"] += int((d, tid) in hits)
    missing: dict[str, list[str]] = defaultdict(list)
    detail = []
    for route in sorted(routes):
        for month in sorted(scope):
            group = (route, month)
            c, days = counts[group], record_days[group]
            gaps = len(scheduled_days[group] - days) if args.gtfs else scope[month] - len(days)
            if args.gtfs and not c["scheduled"]:
                flag = "NOT_SCHEDULED"
            elif not c["records"]:
                flag = "NO_RECORDS"
                missing[route].append(month)
            elif not args.gtfs:
                flag = "NOT_COMPARED"
            elif not c["recorded"]:
                flag = "UNMATCHED_RECORDS"
            elif c["recorded"] * 100 < args.min_coverage * c["scheduled"]:
                flag = "LOW_COVERAGE"
            elif gaps:
                flag = "MISSING_DAYS"
            else:
                flag = "OK"
            show = args.stop_visits and route not in args.no_events
            visit_flag = ""
            if show and c["active"]:
                visit_flag = "OK"
                if not c["visited"]:
                    visit_flag = "NO_VISITS"
                elif c["visited"] * 100 < args.min_coverage * c["active"]:
                    visit_flag = "LOW_COVERAGE"
            detail.append(
                (
                    *group,
                    scope[month],
                    len(scheduled_days[group]) if args.gtfs else "",
                    len(days),
                    gaps,
                    c["scheduled"] if args.gtfs else "",
                    c["recorded"] if args.gtfs else "",
                    c["scheduled"] - c["recorded"] if args.gtfs else "",
                    percent(c["recorded"], c["scheduled"]),
                    c["records"],
                    c["visited"] if show else "",
                    percent(c["visited"], c["active"]) if show else "",
                    c["otp"] if show else "",
                    percent(c["otp"], c["active"]) if show else "",
                    flag,
                    visit_flag,
                )
            )
    write(
        out,
        "route_month",
        "route_id month days_in_period scheduled_days days_with_records days_without_records "
        "scheduled recorded missing coverage_pct trip_records trips_with_visits "
        "trip_visit_pct trips_with_otp trip_otp_pct schedule_flag visit_flag",
        detail,
    )
    if missing:
        LOG.warning(
            "%d route-months have no trip records. See route_month.csv.",
            sum(len(months) for months in missing.values()),
        )
    return missing


def analyze(args: argparse.Namespace, out: Path) -> None:
    """Audit TIDES joins before counting eligible evidence at each level."""
    data = []
    skipped = set()
    required = "service_date route_id trip_id_performed"
    dates_seen = set()
    for r in read_table(Path(args.trips_performed), "trips_performed", required):
        d = day(r["service_date"])
        perf, route = r["trip_id_performed"], r["route_id"]
        if (r.get("trip_type") or "In service").lower() != "in service" or (
            args.routes and route not in args.routes
        ):
            skipped.add((d, perf))
            continue
        if args.start_date and not args.start_date <= d <= args.end_date:
            continue
        if not route:
            raise ValueError(f"Missing route_id for revenue trip {perf} on {d}")
        if "trip_id_scheduled" not in r and "gtfs_trip_id" not in r and args.gtfs:
            raise ValueError("Schedule comparisons require trip_id_scheduled or audit gtfs_trip_id")
        r["_day"] = d
        r["_tid"] = r.get("trip_id_scheduled", r.get("gtfs_trip_id", ""))
        canceled = r.get("schedule_relationship", "").lower() in ("canceled", "cancelled")
        r["_cancel"] = "yes" if canceled else "no"
        data.append(r)
        dates_seen.add(d)
    if not args.start_date:
        if not dates_seen:
            raise ValueError("No eligible records. Set both dates to check an empty period.")
        args.start_date, args.end_date = min(dates_seen), max(dates_seen)
        LOG.info("Period inferred from trips. Missing dates outside the export are unknown.")
    start = date.fromisoformat(args.start_date)
    days = (date.fromisoformat(args.end_date) - start).days + 1
    dates = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    slots = load_schedule(Path(args.gtfs), set(args.routes), dates) if args.gtfs else {}
    routes = set(args.routes) | {r["route_id"] for r in data} | {s.route for s in slots.values()}
    if not routes:
        raise ValueError("No in-scope routes. Check dates, route IDs and input files.")
    if args.gtfs and not slots:
        LOG.warning("No in-scope scheduled trips. Verify route IDs and service dates.")
    keys = Counter((r["_day"], r["trip_id_performed"]) for r in data)
    assignments = {(r["_day"], r["trip_id_performed"]): r.get("vehicle_id") for r in data}
    stop_sets = {}
    if args.check_stop_ids:
        if not args.gtfs or not args.stop_visits:
            raise ValueError("Stop ID checks require GTFS and visits.")
        for row in data:
            slot = slots.get((row["_day"], row["_tid"]))
            if slot:
                if not slot.stops:
                    raise ValueError("Check stop_id in GTFS stop_times.txt.")
                stop_sets[row["_day"], row["trip_id_performed"]] = slot.stops
    load_counts: Counter = Counter()
    events: dict[Key, list[Visit]] = defaultdict(list)
    orphan: Counter = Counter()
    if args.stop_visits:
        visit_fields = "service_date trip_id_performed trip_stop_sequence"
        for v in read_table(Path(args.stop_visits), "stop_visits", visit_fields):
            d, perf = day(v["service_date"]), v["trip_id_performed"]
            if not args.start_date <= d <= args.end_date:
                continue
            key = (d, perf)
            if key not in keys and key in skipped:
                continue
            if not perf or keys[key] != 1 or key in skipped:
                orphan[d, perf, "ambiguous" if keys[key] else "unlinked"] += 1
                continue
            visit = parse_visit(v, d)
            if assignments[key] and v.get("vehicle_id") and assignments[key] != v["vehicle_id"]:
                visit = visit._replace(issues=visit.issues + ("vehicle_conflict",))
            if key in stop_sets and v.get("stop_id") not in stop_sets[key]:
                visit = visit._replace(issues=visit.issues + ("stop_id_conflict",))
            if numeric(v.get("departure_load", "")):
                load_counts[key] += 1
            events[key].append(visit)
    write(
        out,
        "unlinked_visits",
        "service_date trip_id_performed reason rows",
        ((*k, v) for k, v in sorted(orphan.items())),
    )
    if orphan:
        LOG.warning(
            "%d unlinked or ambiguous visit rows. See unlinked_visits.csv.", sum(orphan.values())
        )
    # Do not hide unexpected observations just because an omission was planned.
    available = {r["route_id"] for r in data if (r["_day"], r["trip_id_performed"]) in events}
    args.no_events = sorted(set(args.no_events) - available)
    hits: dict[Key, list[Row]] = defaultdict(list)
    stats: dict[str, Counter] = defaultdict(Counter)
    samples = defaultdict(set)
    vehicle = defaultdict(Counter)
    exceptions = []
    scores = {}
    for r in data:
        d, route, perf = r["_day"], r["route_id"], r["trip_id_performed"]
        tid, bus = r["_tid"], r.get("vehicle_id", "")
        key = (d, perf)
        c = stats[route]
        c["rows"] += 1
        flags = set()
        slot = slots.get((d, tid))
        if args.gtfs:
            if not slot or slot.route != route:
                flags.add("unmatched_schedule")
                c["unmatched"] += 1
            else:
                hits[d, tid].append(r)
                if slot.direction and r.get("direction_id") and slot.direction != r["direction_id"]:
                    flags.add("direction_conflict")
                if slot.block and r.get("block_id") and slot.block != r["block_id"]:
                    flags.add("block_conflict")
        if not perf or keys[key] > 1 or key in skipped:
            flags.add("missing_or_ambiguous_trip_key")
            c["errors"] += 1
        visits = events.get(key, [])
        if r["_cancel"] == "yes":
            if visits:
                flags.add("visits_on_canceled_trip")
        else:
            c["trips"] += 1
            scorable, runtime, apc, errors = visit_summary(visits)
            flags.update(errors)
            scores[key] = scorable
            if not bus and not args.audit:
                flags.add("missing_vehicle")
            if args.stop_visits and route not in args.no_events and not visits:
                flags.add("no_visits")
            if visits and not scorable:
                flags.add("no_otp_pair")
            if visits and not runtime:
                flags.add("no_runtime_pair")
            if visits and slot and slot.points and scorable != len(slot.points):
                flags.add("timepoint_count_differs")
            if 0 < apc < len(visits):
                flags.add("partial_apc")
            a, b = [seconds(r.get(f, ""), d) for f in ("actual_trip_start", "actual_trip_end")]
            if a is not None and b is not None and b <= a:
                flags.add("nonpositive_trip_runtime")
                c["bad_runtime"] += 1
            if (r.get("actual_trip_start") and a is None) or (
                r.get("actual_trip_end") and b is None
            ):
                flags.add("invalid_trip_time")
                c["bad_runtime"] += 1
            trip_runtime = a is not None and b is not None and b > a
            measures = dict(
                otp=bool(scorable),
                runtime=runtime,
                apc=bool(apc),
                trip_runtime=trip_runtime,
                visited=bool(visits),
            )
            for metric, present in measures.items():
                if present:
                    samples[route, metric].add(d)
            metrics = {k: int(v) for k, v in measures.items()}
            metrics.update(visits=len(visits), scorable=scorable, apc_rows=apc)
            c.update(metrics)
            c["loads"] += load_counts[key]
            vehicle[route, bus].update(metrics)
            vehicle[route, bus]["trips"] += 1
            if flags & {"duplicate_sequence", "invalid_sequence"}:
                c["visit_errors"] += 1
            if flags & {
                "invalid_visit_time",
                "negative_dwell",
                "negative_runtime",
                "sequence_gap",
                "timepoint_count_differs",
                "stop_id_conflict",
                "vehicle_conflict",
                "direction_conflict",
                "block_conflict",
            }:
                c["review"] += 1
            if "invalid_apc" in flags:
                c["bad_apc"] += 1
        if flags:
            exceptions.append((route, d, perf, tid, bus, len(visits), "|".join(sorted(flags))))
    write(
        out,
        "trip_exceptions",
        "route_id service_date trip_id_performed trip_id_scheduled vehicle_id visits findings",
        exceptions,
    )
    write(
        out,
        "vehicle_coverage",
        "route_id vehicle_id trips with_visits with_otp with_runtime "
        "with_apc visits scorable_visits",
        (
            (
                *k,
                c["trips"],
                c["visited"],
                c["otp"],
                c["runtime"],
                c["apc"],
                c["visits"],
                c["scorable"],
            )
            for k, c in sorted(vehicle.items())
        ),
    )
    totals = schedule_reports(args, slots, hits, scores, out)
    months = route_month(args, dates, routes, slots, hits, data, events, scores, out)
    if args.gtfs and args.stop_visits:
        avl_coverage(args, slots, hits, events, out)
    rejects = rejected_visits(args, slots, hits, out)
    readiness(args, out, routes, totals, stats, samples, rejects, months)


def readiness(
    args: argparse.Namespace,
    out: Path,
    routes: set[str],
    totals: dict[str, Counter],
    stats: dict[str, Counter],
    samples: Any,
    rejects: Counter,
    months: dict[str, list[str]],
) -> None:
    """Separate data availability from execution success and missing schedules."""
    result = []
    sample_rows = []
    for route in sorted(routes):
        c, t = stats[route], totals[route]
        n = t["scheduled"]
        errors = c["errors"] + t["errors"]
        notes = []
        if not args.gtfs:
            notes.append("GTFS not supplied")
        elif not n:
            notes.append("no scheduled departures in scope")
        if t["empty_blocks"]:
            notes.append(f"{t['empty_blocks']} route-block days without records")
        if t["low_days"]:
            notes.append(f"{t['low_days']} low-coverage route days")
        if c["unmatched"]:
            notes.append(f"{c['unmatched']} unmapped trip records")
        if t["shared"]:
            notes.append(f"{t['shared']} shared departures")
        if errors:
            notes.append("ambiguous identifiers, sequence or status")
        if not c["rows"]:
            notes.append("no trip records")
        if not n:
            schedule = "UNAVAILABLE"
        elif errors:
            schedule = "ERROR"
        elif notes or 100 * t["recorded"] < n * args.min_coverage:
            schedule = "REVIEW"
        else:
            schedule = "PASS"
        if c["rows"] and months.get(route):
            notes.append("no records in " + ", ".join(months[route]))
        if t["low_otp_days"]:
            notes.append(f"{t['low_otp_days']} days with low OTP observation coverage")
        planned = route in args.no_events and not c["visits"]
        if planned:
            notes.append("events omitted by design")
        elif not args.stop_visits:
            notes.append("visit file not supplied")
        elif not c["visits"]:
            notes.append("no linked visits")
        if args.audit:
            notes.append("match audit only")
        if rejects[route]:
            notes.append(f"{rejects[route]} rejected visits")
        if c["visit_errors"]:
            notes.append("ambiguous visit sequences")
        if c["review"]:
            notes.append(f"{c['review']} trip records with quality flags")
        if c["visits"] and not c["apc_rows"]:
            notes.append("no usable APC pairs")
        states = []
        thin_days = set()
        sparse = []
        for metric in ("otp", "runtime", "trip_runtime", "apc"):
            observed = samples[route, metric]
            weekdays = Counter(date.fromisoformat(d).weekday() for d in observed)
            counts = [sum(weekdays[i] for i in range(5)), weekdays[5], weekdays[6]]
            thin = [
                k
                for k, count in zip(("weekday", "Saturday", "Sunday"), counts)
                if 0 < count < args.min_days
            ]
            low = c[metric] * 100 < c["trips"] * args.min_coverage
            thin_days.update(thin)
            if low and c[metric]:
                sparse.append(metric)
            problem = schedule == "REVIEW" or (args.gtfs and not n)
            if metric == "otp":
                problem = problem or t["low_otp_days"] > 0
            if metric in {"otp", "runtime"}:
                problem = problem or bool(c["review"] or rejects[route])
            if metric == "trip_runtime":
                problem = problem or c["bad_runtime"] > 0
            if metric == "apc":
                problem = problem or c["bad_apc"] > 0 or c["apc_rows"] != c["visits"]
            if metric != "trip_runtime" and planned:
                state = "UNAVAILABLE"
            elif metric != "trip_runtime" and c["visit_errors"]:
                state = "ERROR"
            elif errors and c["rows"] and (metric == "trip_runtime" or args.stop_visits):
                state = "ERROR"
            elif not c[metric]:
                state = "UNAVAILABLE"
            elif problem or low or thin or len(observed) < args.min_days:
                state = "REVIEW"
            else:
                state = "PASS"
            states.append(state)
            sample_rows.append(
                (
                    route,
                    metric,
                    c["trips"],
                    c[metric],
                    percent(c[metric], c["trips"]),
                    len(observed),
                    *counts,
                    "|".join(thin),
                    state,
                )
            )
        if thin_days:
            notes.append(f"fewer than {args.min_days} dates for {', '.join(sorted(thin_days))}")
        if sparse:
            notes.append("low usable trip share for " + ", ".join(sparse))
        if schedule in ("ERROR", "REVIEW") or set(states) & {"ERROR", "REVIEW"}:
            LOG.warning(
                "%s | %s/%s scheduled records | %s",
                route,
                t["recorded"],
                n,
                ". ".join(notes) or "Check sample size and usable trip shares",
            )
        result.append(
            (
                route,
                n if args.gtfs else "",
                t["recorded"] if args.gtfs else "",
                t["missing"] if args.gtfs else "",
                percent(t["recorded"], n),
                t["canceled"],
                t["shared"],
                c["unmatched"],
                t["empty_blocks"],
                schedule,
                *states,
                c["trips"],
                c["visits"] if args.stop_visits else "",
                c["scorable"] if args.stop_visits else "",
                c["apc_rows"] if args.stop_visits else "",
                c["loads"] if args.stop_visits else "",
                rejects[route] if args.unmatched_visits else "",
                ". ".join(notes),
            )
        )
    write(
        out,
        "analysis_readiness",
        "route_id scheduled recorded missing coverage_pct "
        "explicit_cancellations shared_slots unmapped_records empty_route_block_days "
        "schedule_status otp visit_runtime trip_runtime ridership trip_records "
        "linked_visits scorable_timepoints apc_pairs load_rows rejected_visits notes",
        result,
    )
    write(
        out,
        "sample_size",
        "route_id metric trip_records usable_records usable_pct "
        "observed_dates weekday_dates saturday_dates sunday_dates limited_day_types status",
        sample_rows,
    )


def settings(folder: Path, filename: str) -> Row:
    """Read plain key-value settings as data without executing them."""
    path = folder / "settings" / filename
    if not path.is_file():
        return {}
    return {
        k.strip(): v.strip()
        for line in path.read_text(encoding="utf-8-sig").splitlines()
        if not line.strip().startswith("#") and "=" in line
        for k, v in [line.split("=", 1)]
    }


def resolve(args: argparse.Namespace) -> Path:
    """Resolve a prior pilot run or explicit inputs without scanning unrelated runs."""
    if not args.data_folder and not args.trips_performed:
        raise ValueError("Set DATA_FOLDER to a pilot run or supply --trips-performed.")
    if args.service_date:
        if args.start_date or args.end_date:
            raise ValueError("Use --service-date alone or supply a start and end date.")
        args.start_date = args.end_date = args.service_date
    base = Path(args.data_folder or Path(args.trips_performed).parent).expanduser().resolve()
    if not base.is_dir():
        raise ValueError(f"Check the input folder {base}")
    if args.data_folder and (base / "settings").is_dir():
        if (base / "clever").is_dir():
            base = base / "clever"
        elif (base / "tides_parquet").is_dir():
            base = base / "tides_parquet"
    run = base.parent
    if (
        args.data_folder
        and base.name.lower() in {"clever", "tides_parquet"}
        and (run / "settings").is_dir()
    ):
        paths = settings(run, "input_paths.txt")
        period = settings(run, "run_settings.txt")
        args.gtfs = args.gtfs or paths.get("gtfs") or paths.get("gtfs_current")
        if not args.start_date and not args.end_date:
            args.start_date = period.get("period_start", "")
            args.end_date = period.get("period_end", "")
    if not args.trips_performed:
        args.trips_performed = str(_table_path(base, "trips_performed"))
    if args.data_folder:
        for k in ("stop_visits", "unmatched_visits"):
            if getattr(args, k):
                continue
            p = _table_path(base, k)
            if (
                k == "unmatched_visits"
                and not p.exists()
                and base.name == "tides_parquet"
                and (run / "settings").is_dir()
            ):
                p = run / "clever" / "unmatched_visits.csv"
            if not getattr(args, k) and p.exists():
                setattr(args, k, str(p))
    for field in ("trips_performed", "stop_visits", "unmatched_visits", "crosswalk", "gtfs"):
        value = getattr(args, field)
        if value:
            path = Path(value).expanduser().resolve()
            if not path.is_file() and not (field in ("gtfs", *MONTHLY_TABLES) and path.is_dir()):
                raise ValueError(f"Check {field} path {path}")
            setattr(args, field, str(path))
    trips = _table_files(Path(args.trips_performed), "trips_performed")[0]
    if trips.suffix.casefold() == ".parquet":
        columns = list(next(_parquet_rows(trips, header=True)))
    else:
        with trips.open(encoding="utf-8-sig", newline="") as handle:
            columns = next(csv.reader(handle), [])
    args.audit = "gtfs_trip_id" in columns and "trip_id_scheduled" not in columns
    if bool(args.start_date) != bool(args.end_date):
        raise ValueError("Set both start and end dates or neither.")
    if args.start_date:
        args.start_date, args.end_date = day(args.start_date), day(args.end_date)
        if args.start_date > args.end_date:
            raise ValueError("Start date is after end date.")
    if not 0 < args.min_coverage <= 100 or args.min_days < 1:
        raise ValueError("Coverage must be in (0,100] and minimum days at least one.")
    if args.min_avl_expected < 1:
        raise ValueError("Minimum expected AVL timepoint visits must be at least one.")
    name = datetime.now().strftime("tides_qaqc_%Y%m%d_%H%M%S_%f")
    out = Path(args.output_dir).expanduser().resolve() if args.output_dir else base.parent / name
    out.mkdir(exist_ok=True, parents=True)
    if any(p.name != "console.log" for p in out.iterdir()):
        raise ValueError(f"Choose a fresh or empty output directory. Already populated at {out}")
    return out


def build_arg_parser() -> argparse.ArgumentParser:
    """Mirror the notebook configuration at the command line."""
    parser = argparse.ArgumentParser(
        description="Audit TIDES coverage and analysis readiness.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    for flag, default, help_text in (
        ("data-folder", DATA_FOLDER, "Run folder or TIDES directory"),
        ("trips-performed", TRIPS_PERFORMED, "Trip CSV, Parquet, folder or converter match audit"),
        ("stop-visits", STOP_VISITS, "Visit CSV, Parquet or folder"),
        ("gtfs", GTFS, "GTFS ZIP, folder or signup CSV (signup,start_date,end_date,gtfs)"),
        ("unmatched-visits", UNMATCHED_VISITS, "Optional converter rejects"),
        ("crosswalk", CROSSWALK, "Optional trip crosswalk"),
        ("service-date", SERVICE_DATE, "One service date (YYYY-MM-DD) instead of a date range"),
        ("start-date", START_DATE, "First service date"),
        ("end-date", END_DATE, "Last service date"),
        ("output-dir", OUTPUT_DIR, "New or empty report directory"),
    ):
        parser.add_argument("--" + flag, default=default, help=help_text)
    parser.add_argument(
        "--check-stop-ids",
        action="store_true",
        default=CHECK_STOP_IDS,
        help="Check native GTFS stop_id membership",
    )
    parser.add_argument(
        "--no-check-stop-ids",
        dest="check_stop_ids",
        action="store_false",
        default=argparse.SUPPRESS,
        help="Disable --check-stop-ids.",
    )
    parser.add_argument("--routes", nargs="+", default=ROUTES, help="Exact route IDs")
    parser.add_argument("--no-events", nargs="+", default=NO_EVENTS, help="Planned event omissions")
    parser.add_argument(
        "--min-coverage", type=float, default=MIN_COVERAGE, help="Review below percent"
    )
    parser.add_argument(
        "--min-avl-expected",
        type=int,
        default=MIN_AVL_EXPECTED,
        help="Minimum expected timepoint visits for an AVL percentage flag. Always show zeroes.",
    )
    parser.add_argument("--min-days", type=int, default=MIN_DAYS, help="Minimum sample days")
    return parser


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


def write_run_log(args: argparse.Namespace, out: Path) -> None:
    """Capture source configuration and effective options for this run."""
    src = globals().get("__file__")
    text = ""
    if src and Path(src).is_file() and Path(src).name == "tides_qaqc.py":
        text = Path(src).read_text(encoding="utf-8")
    block = text.partition("# === BEGIN CONFIG ===")[2].partition("# === END CONFIG ===")[0]
    if not block:
        block = "\n".join(
            f"{k.upper()} = {globals()[k.upper()]!r}" for k in vars(args) if k.upper() in globals()
        )
    with (out / "analysis_readiness_runlog.txt").open("x", encoding="utf-8") as log:
        log.write(f"Run {datetime.now().astimezone().isoformat()}\nSource {src or 'notebook'}\n")
        log.write(f"# === BEGIN CONFIG ===\n{block}\n# === END CONFIG ===\nEffective settings\n")
        for k, v in vars(args).items():
            log.write(f"{k} = {v!r}\n")
        log.write(f"Reports in {out}\n")
        log.write(
            "A recorded slot includes explicit cancellations. Missing means unknown.\n"
            "Each scheduled trip counts once per date, including shared assignments.\n"
            "Block counts cover only the named route within the selected data.\n"
            "Usable shares use noncanceled trip records. Times use local wall clocks.\n"
            "AVL coverage counts distinct explicit GTFS timepoint calls with actual time "
            "against scheduled calls except confirmed trip cancellations. Each hour uses "
            "the scheduled timepoint clock. Zero observations always warrant review.\n"
            "PASS indicates available evidence for screening, not statistical precision.\n"
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Write planning diagnostics and distinguish bad settings from processing errors."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    parser = build_arg_parser()
    args = parser.parse_args(notebook_safe_argv(argv))
    try:
        out = resolve(args)
        analyze(args, out)
        write_run_log(args, out)
    except (ValueError, FileNotFoundError, zipfile.BadZipFile, csv.Error) as exc:
        LOG.error("Check inputs and settings. %s", exc)
        return 2
    except OSError as exc:
        LOG.error("Could not read inputs or write reports. %s", exc)
        return 1
    LOG.info("Successfully wrote TIDES diagnostics to %s", out)
    if "ipykernel" in sys.modules:
        sys.stdout.write(f"Readiness report saved in {out}\n")
        try:
            import pandas as pd
            from IPython.display import display  # ty: ignore[import-not-found]
        except ImportError:
            pass
        else:
            display(pd.read_csv(out / "analysis_readiness.csv", dtype={"route_id": str}))
    return 0


if __name__ == "__main__":
    if "ipykernel" in sys.modules:
        exit_code = main()
    else:
        raise SystemExit(main())
