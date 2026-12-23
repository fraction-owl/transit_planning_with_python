"""Audit a collection of GTFS Schedule feeds before choosing a historical sequence.

Inputs
------
A directory of ZIPs or extracted feeds for one system. In mixed collections,
select the full set of agency names in agency.txt. Optionally supply known
effective dates as a Python list, a UTF-8 .txt file with one YYYY-MM-DD per
line or a CSV with a start_date column. Text files may include blank lines,
# comments and inline notes such as "2024-06-15 # Summer schedule".
Set AS_OF to reproduce a historical review. Otherwise today's date is taken
from the agency time zone when available, or from the computer's clock.

Outputs
-------
A read-only review of duplicates, small revisions, scheduled service days,
possible release handoffs, gaps, conflicts and independent date evidence.
Start with the short list of filenames, disagreements and next steps in Jupyter
or the console. The full list is in report["disagreements"]. No downloads,
extractions, changes to source files or automatic exports occur.

Running in Jupyter or ArcGIS Pro
--------------------------------
Open gtfs_archive_audit.ipynb beside this file, or paste this entire script
into one notebook cell. For the pasted script, edit FOLDER in CONFIGURATION
and run the cell. For a mixed archive, set AGENCY_NAMES to the complete list
for one system. Leave the date inputs empty if effective dates are unknown.

Expand the inline tables or run these in separate cells after the audit:
    report["disagreements"]
    check_service_changes(report, dates=["2024-06-15"])

The second cell checks a new date without rescanning or changing the report.
To save the original review, choose a directory outside the feed folder:
    export_reports(report, Path.home() / "GTFS_audits")

Limitations
-----------
This reviews fixed-route schedules. Published dates may be padded. Neither
a calendar nor a comparison establishes what actually operated. A service
change may fall inside a feed or affect a single route. Verify boundaries
before entering any manual decisions. GTFS Flex requires separate review.

See Also:
    gtfs_service_change_dates.py for validation of a curated archive.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import html
import io
import itertools
import json
import logging
import os
import re
import stat
import statistics
import sys
import threading
import time
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, List, Optional, Sequence, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# CONFIGURATION
# === BEGIN CONFIG ===
FOLDER = None  # Set to a folder path, e.g. r"C:\Transit\GTFS"
AGENCY_NAMES: list[str] = []  # Auto-detect one system, or enter its complete list of agency names.
KNOWN_SERVICE_CHANGE_DATES: list[str] = []  # Optional list, e.g. ["2024-01-06", "2024-06-15"]
EXPECTED_PERIODS_FILE = None  # Optional .txt (one YYYY-MM-DD per line) or CSV (start_date).
TOLERANCE_DAYS = 7  # Show nearby starts in either direction. Zero gives exact matches only.
AS_OF = None  # Today in the system's time zone, or "YYYY-MM-DD" for a fixed cutoff.
NEAR_MATCH = 0.98
MIN_ROUTES = 1
PROGRESS_SECONDS = 30
USE_PRIOR_LOGS = False  # Optional GTFS collector and consolidation reports.
DECISIONS: dict = {}  # Content ID to inclusive ISO limits, or None to exclude that ID.
# Example only, replace the IDs with IDs from the report.
# DECISIONS = {"abcd1234abcd": None, "0123456789ab": ("2024-01-01", None)}
# === END CONFIG ===


# Reader and calendar
LOG = logging.getLogger("gtfs_archive_audit")
Row = dict[str, Any]
Report = dict[str, Any]
report: Report = {}
Problem = Callable[[Union[str, Path], Union[Exception, str]], None]


def _log(*values: object) -> None:
    LOG.info("%s", " ".join(map(str, values)))


_WEEK = "monday tuesday wednesday thursday friday saturday sunday".split()
_CORE = {"agency.txt", "routes.txt", "trips.txt", "stop_times.txt"}
_CAL = {"calendar.txt", "calendar_dates.txt"}
_INFO = {"feed_info.txt"}
_TABLES = {
    x + ".txt"
    for x in """
agency stops routes trips stop_times calendar calendar_dates fare_attributes fare_rules
timeframes rider_categories fare_media fare_products fare_leg_rules fare_leg_join_rules
fare_transfer_rules areas stop_areas networks route_networks shapes frequencies transfers
pathways levels location_groups location_group_stops booking_rules translations feed_info
attributions licenses
""".split()
} | {"locations.geojson"}
_PROJECT = re.compile(
    r"(?<![a-z])(?:pilot|test|draft|scenario|proposed|planned|planning|plan|remix|"
    r"blocked|unblocked|blocking|alternative|what.if|combined|copy.of|sample|simulation|"
    r"demo|sandbox|partial)(?![a-z])",
    re.I,
)
_DAY = timedelta(days=1)


class _Feed:
    """Hold the evidence derived from one distinct feed."""

    def __init__(self, source: str, digest: str, raw: dict[str, str]) -> None:
        """Prepare the in-memory index for the tables in a single feed."""
        self.source = source
        self.digest = digest
        self.raw = raw
        self.normalized: dict = dict()
        self.meta: dict = dict()
        self.issues: list = list()
        self.notes: list = list()
        self.date_checks: list[tuple[str, str]] = []
        self.routes: set = set()
        self.descriptions: dict[str, str] = dict()
        self.daily: dict = dict()
        self.profiles: dict = dict()
        self.all_trips: Counter = Counter()
        self.patterns: Counter = Counter()
        self.status: str = "Review"
        self.selected: bool = True
        self.system: tuple[str, ...] = ()
        self.zones: tuple[str, ...] = ()
        self.start: Optional[date] = None
        self.end: Optional[date] = None
        self.window: tuple = (None, None)

    @property
    def key(self) -> str:
        """Return the short content ID used in the report."""
        return self.digest[:12]


def _day(s: str) -> date:
    if not re.fullmatch(r"\d{8}", s):
        raise ValueError(f"Expected a YYYYMMDD service date, found {s!r}")
    return date(int(s[:4]), int(s[4:6]), int(s[6:]))


def _dates(first: date, last: date) -> Iterator[date]:
    return (first + timedelta(days=i) for i in range((last - first).days + 1))


def _b64(digest: bytes) -> str:
    return base64.b64encode(digest).decode("ascii")


def _fingerprint(files: dict, opener: Callable, current: Row) -> tuple[str, dict[str, str]]:
    # Same identity as the collector for standard GTFS tables, independent of ZIP layout.
    hashes = {}
    for name in sorted(files):
        current["table"] = name
        h = hashlib.sha256()
        with opener(files[name]) as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
        hashes[name] = _b64(h.digest())
    text = "|".join(f"{k}={v}" for k, v in hashes.items())
    return hashlib.sha256(text.encode()).hexdigest(), hashes


def _rows(
    feed: _Feed,
    files: dict,
    opener: Callable,
    current: Row,
    name: str,
    required: Sequence[str] = (),
) -> Iterator[dict[str, str]]:
    """Stream GTFS CSV. A second comparison key ignores row and column order."""
    if name not in files:
        return
    current["table"] = name
    with (
        opener(files[name]) as raw,
        io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text,
    ):
        reader = csv.reader(text, strict=True)
        header = [s.strip() for s in next(reader, [])]
        if len(set(header)) != len(header) or not header or "" in header:
            raise ValueError(f"{name} has missing or repeated column names")
        missing = set(required) - set(header)
        if missing:
            raise ValueError(f"{name} lacks {', '.join(sorted(missing))}")
        # Summing independent row hashes preserves multiplicities. This is only
        # a similarity aid. Exact duplicates always require the raw SHA-256 hashes.
        order = sorted(range(len(header)), key=header.__getitem__)
        count = total = 0
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                raise ValueError(
                    f"{name} row {reader.line_num} has {len(row)} fields, expected {len(header)}"
                )
            if feed.selected:
                canonical = repr([row[k] for k in order]).encode()
                total += int.from_bytes(hashlib.blake2b(canonical, digest_size=16).digest(), "big")
                count += 1
            yield dict(zip(header, row))
        if feed.selected:
            feed.normalized[name] = (tuple(sorted(header)), count, total)


def _service_days(rows: Callable, used: set[str], feed: _Feed) -> dict[date, tuple[str, ...]]:
    """Expand weekly service, then apply additions and removals for referenced services."""
    active = defaultdict(set)
    defined, ignored, changes = set(), set(), {}
    bounds = []
    for r in rows("calendar.txt", ["service_id", "start_date", "end_date"] + _WEEK):
        sid = r["service_id"]
        if sid not in used:
            ignored.add(sid)
            continue
        if sid in defined:
            raise ValueError(f"Repeated calendar service {sid}")
        defined.add(sid)
        a, b = _day(r["start_date"]), _day(r["end_date"])
        if a > b or (b - a).days > 36525:
            raise ValueError(f"Check calendar bounds for service {sid}")
        bounds.append((a, b))
        if any(r[w] not in ("0", "1") for w in _WEEK):
            raise ValueError(f"Invalid weekday flags for service {sid}")
        for d in _dates(a, b):
            if r[_WEEK[d.weekday()]] == "1":
                active[d].add(sid)
    for r in rows("calendar_dates.txt", ("service_id", "date", "exception_type")):
        sid = r["service_id"]
        if sid not in used:
            ignored.add(sid)
            continue
        d, kind = _day(r["date"]), r["exception_type"]
        if kind not in ("1", "2") or (sid, d) in changes:
            raise ValueError(f"Invalid or repeated exception for {sid} on {d}")
        changes[sid, d] = kind
        if kind == "1":
            active[d].add(sid)
        else:
            active[d].discard(sid)
    live = {d: tuple(sorted(ids)) for d, ids in sorted(active.items()) if ids}
    if not live:
        raise ValueError("No active service dates for the trips in this feed")
    first, last = min(live), max(live)
    if (last - first).days > 36525:
        raise ValueError("Implausible service span over 100 years")
    inactive = used - {s for ids in set(live.values()) for s in ids}
    if inactive:
        feed.notes.append(f"{len(inactive)} trip service IDs never run")
    if ignored:
        feed.notes.append(f"Ignored {len(ignored)} unused calendar IDs")
    # Check the two sources independently. Even a single leftover addition can
    # reactivate an old feed long after its weekly service has ended.
    for field, limit, index, extreme in (("start", feed.start, 0, min), ("end", feed.end, 1, max)):
        if not limit:
            continue
        edge = extreme((pair[index] for pair in bounds), default=limit)
        if extreme(edge, limit) != limit:
            feed.date_checks.append(
                (
                    f"feed_info.txt gives {limit} as the {field} date. "
                    f"calendar.txt reaches {edge}.",
                    f"Check {field}_date in calendar.txt against "
                    f"feed_{field}_date in feed_info.txt.",
                )
            )
        outside = sorted(
            (d, sid, kind) for (sid, d), kind in changes.items() if extreme(d, limit) != limit
        )
        if outside:
            d, sid, kind = outside[0]
            action = "adds" if kind == "1" else "removes"
            noun = "exception" if len(outside) == 1 else "exceptions"
            side = "before" if field == "start" else "after"
            feed.date_checks.append(
                (
                    f"calendar_dates.txt has {len(outside)} {noun} {side} the declared "
                    f"{field} date of {limit}. The first {action} service {sid} on {d}.",
                    "Check both additions and removals against the dates in feed_info.txt.",
                )
            )
    if (feed.start and first < feed.start) or (feed.end and last > feed.end):
        feed.notes.append("Scheduled trips extend outside the declared dates")
    elif (feed.start and first != feed.start) or (feed.end and last != feed.end):
        feed.notes.append("Declared dates include days beyond the first or last trip")
    feed.meta.update(
        FirstService=first.isoformat(),
        LastService=last.isoformat(),
        ActiveDays=len(live),
        DaysWithoutService=(last - first).days + 1 - len(live),
        Exceptions=len(changes),
    )
    return live


def _unique(rows: Iterable[Row], key: str) -> dict[str, Row]:
    result = {}
    for row in rows:
        value = row[key]
        if not value or value in result:
            raise ValueError(f"Empty or repeated {key} {value!r}")
        result[value] = row
    return result


@lru_cache(maxsize=120000)
def _seconds(value: str) -> Optional[int]:
    if not value:
        return None
    h, m, s = map(int, value.split(":"))
    if h < 0 or not 0 <= m < 60 or not 0 <= s < 60:
        raise ValueError(f"Invalid GTFS time {value}")
    return h * 3600 + m * 60 + s  # 25:00:00 belongs to the original service day.


def _token(value: object) -> bytes:
    return hashlib.blake2b(repr(value).encode(), digest_size=16).digest()


def _timetable(rows: Callable, feed: _Feed, trips: dict, labels: dict, days: dict) -> None:
    """Compare ordered calls and times without relying on generated trip/service IDs."""
    if "locations.geojson" in feed.raw:
        feed.issues.append("Flexible zones need a separate service comparison")
    stops = _unique(rows("stops.txt", ("stop_id",)), "stop_id")
    codes = Counter(s.get("stop_code") for s in stops.values())
    stop_keys = {}
    for sid, stop in stops.items():
        code = stop.get("stop_code")
        stop_keys[sid] = "code:" + code if code and codes[code] == 1 else "id:" + sid
    freq = defaultdict(list)
    for r in rows("frequencies.txt", ("trip_id", "start_time", "end_time", "headway_secs")):
        if r["trip_id"] not in trips:
            raise ValueError("Unknown trip ID in frequencies.txt")
        freq[r["trip_id"]].append(
            (
                _seconds(r["start_time"]),
                _seconds(r["end_time"]),
                int(r["headway_secs"]),
                r.get("exact_times") or "0",
            )
        )
    if freq:
        feed.notes.append("Frequency service counted by template with headways included")
    calls = defaultdict(list)
    for r in rows("stop_times.txt", ("trip_id", "stop_sequence", "arrival_time", "departure_time")):
        trip, stop = r["trip_id"], r.get("stop_id")
        if trip not in trips or stop not in stop_keys:
            raise ValueError(f"Unresolved stop or trip in stop_times.txt ({stop!r}, {trip!r})")
        calls[trip].append(
            (
                int(r["stop_sequence"]),
                stop_keys[stop],
                _seconds(r["arrival_time"]),
                _seconds(r["departure_time"]),
                r.get("pickup_type") or "0",
                r.get("drop_off_type") or "0",
                r.get("timepoint") or "1",
            )
        )
    service = defaultdict(Counter)
    for tid, (route, sid, direction) in trips.items():
        points = calls.pop(tid, [])
        points.sort(key=lambda p: p[0])
        if len(points) < 2 or any(a[0] == b[0] for a, b in zip(points, points[1:])):
            raise ValueError(f"Missing or ambiguous stop order for trip {tid}")
        name = labels[route]
        route_pattern = _token((direction, [p[1] for p in points]))
        feed.patterns[name, route_pattern] += 1
        signature = _token((direction, [p[1:] for p in points], sorted(freq.get(tid, []))))
        service[sid][name, signature] += 1
    for counts in service.values():
        feed.all_trips.update(counts)
    profile_ids = {}
    for ids in set(days.values()):
        counts = Counter()
        for sid in ids:
            counts.update(service[sid])
        profile = _token(sorted(counts.items()))
        feed.profiles[profile] = counts
        profile_ids[ids] = profile
    feed.daily = {d: profile_ids[ids] for d, ids in days.items()}
    feed.meta.update(Stops=len(stops), DayPatterns=len(feed.profiles))


def _parse(
    feed: _Feed, files: dict, opener: Callable, current: Row, target: tuple[str, ...]
) -> None:
    def rows(name: str, required: Sequence[str] = ()) -> Iterator[dict[str, str]]:
        return _rows(feed, files, opener, current, name, required)

    if not _CORE <= files.keys() or not _CAL.intersection(files):
        raise ValueError("Incomplete GTFS feed. Check the core files and service calendars")
    agency = list(rows("agency.txt", ("agency_name",)))
    if not agency:
        raise ValueError("No agency records")
    names = [a["agency_name"].strip() for a in agency]
    feed.meta["Agencies"] = " | ".join(names)
    feed.meta["AgencyURLs"] = " | ".join(a.get("agency_url", "") for a in agency)
    if not all(names):
        raise ValueError("Empty agency_name")
    feed.system = _agency_key(names)
    feed.zones = tuple(
        a.get("agency_timezone", "").strip() for a in agency if a.get("agency_timezone")
    )
    feed.meta["AgencyTimezones"] = " | ".join(sorted(set(feed.zones)))
    feed.selected = not target or target == feed.system
    if not feed.selected:
        if set(target).intersection(feed.system):
            feed.issues.append("Partial agency match. Check the full agency list before comparing.")
        else:
            feed.status = "Other agency"
    info = list(rows("feed_info.txt"))
    if len(info) > 1:
        feed.issues.append("Multiple feed_info rows")
    info = info[0] if info else {}
    feed.meta.update(
        Publisher=info.get("feed_publisher_name", ""),
        Version=info.get("feed_version", ""),
        DeclaredStart=info.get("feed_start_date", ""),
        DeclaredEnd=info.get("feed_end_date", ""),
    )
    for key, attr in (("DeclaredStart", "start"), ("DeclaredEnd", "end")):
        if feed.meta[key]:
            try:
                value = _day(feed.meta[key])
                setattr(feed, attr, value)
                feed.meta[key] = value.isoformat()
            except ValueError:
                feed.issues.append(f"Invalid {key} in feed_info")
    if feed.start and feed.end and feed.end < feed.start:
        feed.issues.append("Declared dates reversed")
    routes = _unique(rows("routes.txt", ("route_id",)), "route_id")
    agency_ids = {a.get("agency_id", "") for a in agency}
    if any(r.get("agency_id") and r["agency_id"] not in agency_ids for r in routes.values()):
        feed.issues.append("Unrecognized route agency ID")
    labels = {
        rid: (r.get("route_short_name") or r.get("route_long_name") or rid).strip()
        for rid, r in routes.items()
    }
    if len(agency) > 1:
        operators = {a.get("agency_id"): a["agency_name"].strip().casefold() for a in agency}
        if len(operators) != len(agency) or not all(operators):
            feed.issues.append("Missing or repeated agency_id in regional feed")
        for rid, r in routes.items():
            operator = operators.get(r.get("agency_id"))
            if not operator:
                feed.issues.append("Route without a clear agency in a regional feed")
                break
            labels[rid] = f"{operator} / {labels[rid]}"
    trips = {}
    for r in rows("trips.txt", ("trip_id", "route_id", "service_id")):
        tid, route, sid = r["trip_id"], r["route_id"], r["service_id"]
        if not tid or tid in trips or not sid or route not in routes:
            raise ValueError(f"Invalid trip, service or route reference for trip {tid!r}")
        trips[tid] = (route, sid, r.get("direction_id", ""))
    if not trips:
        raise ValueError("No trips")
    used_routes = {v[0] for v in trips.values()}
    for route_id in sorted(used_routes):
        description = routes[route_id].get("route_long_name", "").strip()
        if description and description != labels[route_id]:
            feed.descriptions[labels[route_id]] = description
    feed.routes = {labels[r] for r in used_routes}
    if len(used_routes) != len(feed.routes):
        feed.notes.append("Repeated route names. Route comparisons may combine variants")
    feed.meta.update(
        Routes=len(used_routes),
        ListedRoutes=len(routes),
        Trips=len(trips),
        RouteNames=", ".join(sorted(feed.routes)),
    )
    days = _service_days(rows, {v[1] for v in trips.values()}, feed)
    if not feed.selected:
        return  # Still keep agency, dates, raw file hashes and exact matches.
    _timetable(rows, feed, trips, labels, days)
    for name in sorted(files.keys() - feed.normalized.keys()):
        if name in _TABLES and name.endswith(".txt"):
            for _ in rows(name):
                pass


def _discover(
    root: Path, problem: Problem, dates_file: Optional[Path] = None
) -> Iterator[tuple[str, list, Callable]]:
    """Walk regular folders and ZIP subfolders without following junctions or extracting."""
    pending = [root]
    while pending:
        here = pending.pop()
        try:
            with os.scandir(here) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError as exc:
            problem(here, exc)
            continue
        loose = []
        for entry in entries:
            path = Path(entry.path)
            # A local list of changes is independent evidence, not part of a loose feed.
            if path == dates_file:
                continue
            try:
                if entry.is_symlink() or (
                    os.name == "nt"
                    and entry.stat(follow_symlinks=False).st_file_attributes
                    & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    problem(path, "Skipped link or reparse point")
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    if path.suffix.lower() in (".zip", ".gtfs"):
                        with zipfile.ZipFile(path) as archive:
                            groups = defaultdict(list)
                            for item in archive.infolist():
                                prefix, _, name = item.filename.replace("\\", "/").rpartition("/")
                                if "__macosx" in prefix.lower().split("/"):
                                    continue
                                if name.lower().endswith((".zip", ".gtfs")):
                                    problem(f"{path}!/{item.filename}", "Nested ZIP left unopened")
                                if name.lower().endswith((".txt", ".geojson")):
                                    groups[prefix].append((name.lower(), item))
                            found = False
                            for prefix, pairs in sorted(groups.items()):
                                if _CORE.intersection(k for k, _ in pairs):
                                    found = True
                                    origin = str(path) + (f"!/{prefix}/" if prefix else "")
                                    yield origin, pairs, archive.open
                            if not found:
                                problem(path, "No recognizable GTFS table group")
                    elif entry.name.lower().endswith((".txt", ".geojson")):
                        loose.append((entry.name.lower(), path))
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, EOFError) as exc:
                problem(path, exc)
        if _CORE.intersection(k for k, _ in loose):
            yield str(here), loose, lambda p: p.open("rb")


# Comparisons and timeline
def _matches(a: Counter, b: Counter) -> int:
    if len(a) > len(b):
        a, b = b, a
    return sum(min(n, b[k]) for k, n in a.items() if k in b)


def _dice(a: Counter, b: Counter) -> float:
    return 2 * _matches(a, b) / (sum(a.values()) + sum(b.values()))


def _compare(a: _Feed, b: _Feed, threshold: float, as_of: date) -> Row:
    """Score shared dates through as_of. A padded future never weights this score."""
    calendars = a.daily.keys() & b.daily.keys()
    shared = sorted(d for d in calendars if d <= as_of)
    future = [d for d in calendars if d > as_of]
    days_a = sum(d <= as_of for d in a.daily)
    days_b = sum(d <= as_of for d in b.daily)
    changed_days = [d for d in shared if a.daily[d] != b.daily[d]]
    by_profile = Counter((a.daily[d], b.daily[d]) for d in shared)
    n_a = n_b = matched = 0
    affected = set()
    for (i, j), days in by_profile.items():
        x, y = a.profiles[i], b.profiles[j]
        n_a += days * sum(x.values())
        n_b += days * sum(y.values())
        if i == j:
            matched += days * sum(x.values())
        else:
            matched += days * _matches(x, y)
            affected.update(k[0] for k in x if x[k] != y[k])
            affected.update(k[0] for k in y if k not in x)
    score = 2 * matched / (n_a + n_b) if shared else 0.0
    template_score = _dice(a.all_trips, b.all_trips)
    pattern_score = _dice(a.patterns, b.patterns)
    raw_diff = {n for n in a.raw.keys() | b.raw.keys() if a.raw.get(n) != b.raw.get(n)}
    changes = {
        n
        for n in raw_diff
        if n not in a.normalized or n not in b.normalized or a.normalized[n] != b.normalized[n]
    }
    if not days_a or not days_b:
        kind = "Future feed"
    elif not changes:
        kind = "Formatting or order only"
    elif changes <= _INFO:
        kind = "Feed metadata only"
    elif changes <= _INFO | _CAL:
        kind = "Calendar revision"
    elif shared and not changed_days:
        kind = "Timetable agrees on overlap"
    elif shared and score >= threshold:
        kind = "Near match" if len(shared) >= 7 else "Short overlap"
    elif not shared and template_score >= threshold:
        kind = "Similar trips, separate dates"
    elif pattern_score >= threshold:
        kind = "Similar stop patterns"
    elif shared:
        kind = "Different schedules"
    else:
        kind = "Separate dates"
    return dict(
        A=a.key,
        B=b.key,
        Comparison=kind,
        SharedDays=len(shared),
        SharedTripPct=round(100 * score, 4) if shared else "",
        ConflictDays=len(changed_days),
        FirstConflict=str(changed_days[0]) if changed_days else "",
        LastConflict=str(changed_days[-1]) if changed_days else "",
        FirstShared=str(shared[0]) if shared else "",
        LastShared=str(shared[-1]) if shared else "",
        OnlyDaysA=days_a - len(shared),
        OnlyDaysB=days_b - len(shared),
        AsOf=str(as_of),
        FutureSharedDays=len(future),
        FutureDifferenceDays=sum(a.daily[d] != b.daily[d] for d in future),
        FullCalendarSharedDays=len(calendars),
        UnmatchedTripDaysA=n_a - matched,
        UnmatchedTripDaysB=n_b - matched,
        ChangedRoutes=", ".join(sorted(affected)),
        RouteDetails=" | ".join(
            f"{route} {b.descriptions.get(route) or a.descriptions.get(route)}"
            for route in sorted(affected)
            if route in b.descriptions or route in a.descriptions
        ),
        RoutesOnlyA=", ".join(sorted(a.routes - b.routes)),
        RoutesOnlyB=", ".join(sorted(b.routes - a.routes)),
        ChangedTables=", ".join(sorted(changes)),
        ByteDifferences=", ".join(sorted(raw_diff)),
        TemplatePct=round(100 * template_score, 4),
        StopPatternPct=round(100 * pattern_score, 4),
    )


def _screen(feeds: list[_Feed], aliases: dict, minimum: int, decisions: dict, as_of: date) -> int:
    """Screen for plausible systemwide schedules. Never infer approval from a name."""
    counts = [f.meta["Routes"] for f in feeds if f.daily and min(f.daily) <= as_of]
    floor = max(minimum, round(0.65 * statistics.median(counts))) if counts else minimum
    unknown = set(decisions) - {f.key for f in feeds}
    if unknown:
        raise ValueError("Unrecognized decision IDs: " + ", ".join(sorted(unknown)))
    for f in feeds:
        if f.daily:
            hints = [
                _PROJECT.search(Path(p.split("!/", 1)[0]).name + " " + p.partition("!/")[2])
                for p in aliases[f.key]
            ]
            if hints and hints[0] and all(hints):
                f.issues.append(f"Project or scenario name ({hints[0].group()})")
            elif any(hints):
                f.notes.append("An identical copy also has a project name")
            if _PROJECT.search(" ".join(f.meta[k] for k in ("Agencies", "Version", "Publisher"))):
                f.issues.append("Agency, publisher or version suggests a project export")
            if f.meta["Routes"] < floor:
                f.issues.append(f"Possible subset, fewer than {floor} routes with trips")
            if len(f.daily) < 7:
                f.issues.append("Fewer than seven scheduled days")
            f.status = "Review" if f.issues else "Candidate"
        if f.key not in decisions:
            continue
        choice = decisions[f.key]
        if choice is None:
            f.status = "Excluded"
            continue
        if not f.daily or not isinstance(choice, (tuple, list)) or len(choice) != 2:
            raise ValueError(f"{f.key} needs a parsed GTFS timetable and two date limits")
        start = _iso(choice[0]) if choice[0] else min(f.daily)
        end = _iso(choice[1]) if choice[1] else max(f.daily)
        if not any(start <= d <= end for d in f.daily):
            raise ValueError(f"Manual window contains no scheduled service for {f.key}")
        f.window, f.status = (start, end), "Included"
    return floor


def _handoffs(feeds: list[_Feed], as_of: date, decisions: dict) -> list[Row]:
    """Suggest transitions for human review. Never trim the input calendars or resolve a tie."""
    starts = defaultdict(list)
    history = {}
    for f in feeds:
        if f.status not in ("Candidate", "Included") or not f.daily:
            continue
        start, end = f.window
        days = {
            d for d in f.daily if d <= as_of and (not start or start <= d) and (not end or d <= end)
        }
        if days:
            history[f.key] = days
            starts[min(days)].append(f)

    dates = sorted(starts)
    rows = []
    for i, first in enumerate(dates):
        following = dates[i + 1] if i + 1 < len(dates) else None
        successors = starts.get(following, [])
        for f in starts[first]:
            live = history[f.key]
            through = max(live)
            proposed, manual = "", ""
            if f.status == "Included" and decisions[f.key][1] and f.window[1] <= as_of:
                manual = str(f.window[1])
            if manual:
                reason = "Manual end limit"
            elif len(starts[first]) > 1:
                reason = "Same start. Resolve competing versions first."
            elif not successors or following is None:
                reason = (
                    "Open. No later candidate yet."
                    if max(f.daily) >= as_of
                    else "Unknown. Check for a missing successor."
                )
            elif len(successors) > 1:
                reason = "Several possible successors share a start."
            elif through < following:
                reason = "No overlap. Check the boundary for missing service."
            else:
                nxt = successors[0]
                overlap = live & history[nxt.key]
                if not overlap:
                    reason = "No shared service days. Check for complementary schedules."
                elif not any(f.daily[d] != nxt.daily[d] for d in overlap):
                    reason = "Timetables agree so far. Possible reissue."
                elif following not in live or f.daily[following] == nxt.daily[following]:
                    reason = "No change established at the next start. Check the first difference."
                elif nxt.status != "Included" and nxt.start and nxt.start != following:
                    reason = "Successor's declared and scheduled starts differ."
                elif max(history[nxt.key]) < through:
                    reason = "Shorter overlapping coverage. Check for temporary service."
                else:
                    proposed = str(following - _DAY)
                    reason = "Possible replacement. Verify the next start with a service notice."
            rows.append(
                dict(
                    ID=f.key,
                    Version=f.meta["Version"],
                    FirstScheduled=str(first),
                    ScheduledThrough=str(through),
                    ProposedEnd=proposed,
                    ManualEnd=manual,
                    NextStart=str(following or ""),
                    Successors=", ".join(s.meta["Version"] or s.key for s in successors),
                    NextIDs=", ".join(s.key for s in successors),
                    Assessment=reason,
                    AsOf=str(as_of),
                )
            )
    return rows


def _timeline(feeds: list[_Feed], as_of: date) -> tuple[list[Row], list[Row]]:
    """Keep gaps, conflicting days and future service visible. Never pick a winner by age."""
    eligible = [f for f in feeds if f.daily and f.status != "Excluded"]
    if not eligible:
        return [], []
    first = min(min(f.daily) for f in eligible)
    last = max(max(f.daily) for f in eligible)
    if (last - first).days > 36525:
        raise ValueError("Check extreme service years before constructing a 100+ year timeline")
    daily, periods = [], []
    current = None
    for d in _dates(first, last):
        live = [f for f in eligible if d in f.daily]
        candidates = [
            f
            for f in live
            if f.status == "Candidate"
            or (f.status == "Included" and f.window[0] <= d <= f.window[1])
        ]
        ids = ", ".join(f.key for f in candidates)
        review = ", ".join(f.key for f in live if f.status == "Review")
        outside = ", ".join(
            f.key for f in candidates if (f.start and d < f.start) or (f.end and d > f.end)
        )
        scope = "Future" if d > as_of else "History"
        disagree = len({f.daily[d] for f in candidates}) > 1
        state = (
            "Conflict"
            if disagree
            else "Agreement"
            if len(candidates) > 1
            else "Single candidate"
            if candidates
            else "Review only"
            if review
            else "Gap"
        )
        daily.append(
            dict(
                Date=str(d),
                Scope=scope,
                Result=state,
                Candidates=ids,
                ReviewOnly=review,
                OutsideDeclaration=outside,
            )
        )
        # Group by availability, not weekday. Report how many days actually diverge.
        key = (scope, ids, review if not ids else "", outside)
        if key != current:
            current = key
            periods.append(
                dict(
                    From=str(d),
                    To=str(d),
                    Scope=scope,
                    Result=state,
                    Candidates=ids,
                    ConflictDays=0,
                    FirstConflict="",
                    Days=0,
                    OutsideDeclaration=outside,
                    ReviewOnly=review if not ids else "",
                )
            )
        p = periods[-1]
        p["To"] = str(d)
        p["Days"] += 1
        if disagree:
            p["ConflictDays"] += 1
            p["FirstConflict"] = p["FirstConflict"] or str(d)
            p["Result"] = "Conflict"
    for p in periods:
        p["NextStep"] = {
            "Conflict": "Check release evidence before choosing a cutover",
            "Gap": "Find a missing release or confirm a no-service day",
            "Review only": "Check whether any flagged feed covers the full system",
            "Agreement": "Check non-timetable changes and source provenance",
            "Single candidate": "Confirm publication and scope",
        }[p["Result"]]
        if p["OutsideDeclaration"]:
            p["NextStep"] = "Reconcile service beyond the publisher's declared dates"
        if p["Scope"] == "Future":
            p["NextStep"] = "Keep separate from historical service"
    return periods, daily


# Public API
def _origin_clues(root: Path, feeds: list[_Feed], problem: Problem) -> dict[str, set[str]]:
    """Join original filenames by full digest only. No paths from a CSV are opened."""
    by_hash = {f.digest: f for f in feeds}
    sources = defaultdict(set)
    locations = [
        (root, "GTFS-collection-*.csv"),
        (Path.home() / "GTFS_logs", "GTFS-consolidation-*.csv"),
    ]
    for parent, pattern in locations:
        try:
            for path in sorted(parent.glob(pattern)):
                if path.is_symlink():
                    continue
                try:
                    with path.open(encoding="utf-8-sig", newline="") as stream:
                        for row in csv.DictReader(stream):
                            if row.get("Status") not in ("Move", "Duplicate", "Package", "Saved"):
                                continue
                            f = by_hash.get(row.get("FeedSHA256", ""))
                            if f and row.get("Source"):
                                sources[f.key].add(row["Source"])
                except (OSError, csv.Error, UnicodeError) as exc:
                    problem(path, exc)
        except OSError as exc:
            problem(parent, exc)
    return sources


def _hints(paths: list[str]) -> str:
    values = set()
    for path in paths:
        name = re.split(r"[\\/]", path.rstrip("/"))[-1]
        for y, m, d in re.findall(r"(?<!\d)((?:19|20)\d\d)[-_ .]?(\d\d)[-_ .]?(\d\d)(?!\d)", name):
            try:
                values.add(str(_day(y + m + d)))
            except ValueError:
                pass
    return ", ".join(sorted(values))


def _iso(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value.strip()):
        return date.fromisoformat(value.strip())
    raise ValueError(f"Use YYYY-MM-DD for dates, got {value!r}")


def _text_dates(path: Path) -> dict[date, dict[str, str]]:
    """Read one ISO date per line, combining notes for changes on the same day."""
    notes: dict[date, list[str]] = {}
    with path.open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, start=1):
            value, _, note = line.partition("#")
            value = value.strip()
            if not value:
                continue
            try:
                day = _iso(value)
            except ValueError as exc:
                raise ValueError(
                    f"{path}, line {number}: expected one YYYY-MM-DD date, got {value!r}"
                ) from exc
            day_notes = notes.setdefault(day, [])
            note = note.strip()
            if note and note not in day_notes:
                day_notes.append(note)
    if not notes:
        raise ValueError(f"No dates in {path}. Enter one YYYY-MM-DD per line.")
    return {day: {"note": " | ".join(parts)} for day, parts in notes.items()}


def _date_inputs(
    dates: Iterable[Union[str, date]], path: Optional[Union[str, Path]], tolerance: int
) -> dict[date, dict[str, str]]:
    if isinstance(dates, str):
        raise ValueError("Supply a list of dates, even for one date")
    if type(tolerance) is not int or tolerance < 0:
        raise ValueError("Tolerance must be a nonnegative whole number of days")
    entries = {_iso(d): {} for d in dates}
    if path and Path(path).suffix.lower() == ".txt":
        entries.update(_text_dates(Path(path).expanduser()))
    elif path:
        with Path(path).expanduser().open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if "start_date" not in (reader.fieldnames or []):
                raise ValueError("Expected periods CSV needs a start_date column")
            seen = set()
            for row in reader:
                when = _iso(row["start_date"])
                if when in seen:
                    raise ValueError(f"Repeated CSV start_date {when} on line {reader.line_num}")
                seen.add(when)
                entries[when] = {
                    key: (row.get(key) or "").strip() for key in ("note", "source", "feed_version")
                }
            if not seen:
                raise ValueError("No start dates in the expected periods CSV")
    return dict(sorted(entries.items()))


def _changes(report: Report, entries: dict[date, dict[str, str]], tolerance: int) -> list[Row]:
    cutoff = _iso(report["as_of"])
    usable = [
        r
        for r in report["inventory"]
        if r.get("DayPatterns") and r["Status"] in {"Candidate", "Included", "Review"}
    ]
    earliest = min((_iso(r["FirstService"]) for r in usable), default=None)
    result = []
    for change, details in entries.items():
        future = change > cutoff
        exact, near, flagged, versions, candidates = [], [], [], [], []
        for feed in usable:
            first = _iso(feed["FirstService"])
            if (first > cutoff) != future:
                continue
            label = f"{feed['File']} · {feed['ID']}"
            if feed.get("Version"):
                label += " (" + feed["Version"] + ")"
            if details.get("feed_version") == feed.get("Version") and feed.get("Version"):
                versions.append(label + " " + feed["Status"])
            offsets = []
            for key, name in (("FirstService", "trips"), ("DeclaredStart", "declared")):
                if not feed.get(key):
                    continue
                try:
                    when = _iso(feed[key])
                except ValueError:
                    continue  # Invalid declarations are flagged in the inventory.
                shift = (when - change).days
                if (when > cutoff) == future and abs(shift) <= tolerance:
                    offsets.append((shift, name))
            if not offsets:
                continue
            if feed["Status"] != "Review":
                candidates.append(feed["ID"])
            evidence = ", ".join(f"{name} {delta:+d}d" for delta, name in offsets)
            if feed["Status"] == "Review":
                bucket = flagged
            elif any(delta == 0 for delta, _ in offsets):
                bucket = exact
            else:
                bucket = near
            bucket.append(f"{label} · {evidence}")
        if future:
            finding = "Future date"
        elif report.get("selection_issue"):
            finding = "Check system selection"
        elif len(exact) + len(near) > 1:
            finding = "Competing starts"
        elif exact:
            finding = "Exact start"
        elif near:
            finding = "Nearby only"
        elif flagged:
            finding = "Review only"
        elif earliest and change < earliest:
            finding = "Before archive"
        else:
            finding = "No matching start"
        result.append(
            dict(
                Date=str(change),
                Scope="Future" if future else "History",
                Assessment=finding,
                CandidateIDs=", ".join(candidates),
                ExactStarts=" | ".join(exact),
                NearbyStarts=" | ".join(near),
                ReviewOnly=" | ".join(flagged),
                Note=details.get("note", ""),
                Source=details.get("source", ""),
                ExpectedVersion=details.get("feed_version", ""),
                VersionMatches=" | ".join(versions),
            )
        )
    return result


# File-level review
def _location(source: str, root: Path) -> str:
    """Keep the path relative to the scan, including any directory inside a ZIP."""
    path, marker, member = source.partition("!/")
    file = Path(path)
    try:
        label = str(file.relative_to(root)) if file != root else file.name
    except ValueError:
        label = path
    return label + marker + member


def _finding(
    check: str,
    evidence: str,
    step: str,
    a: Optional[Row] = None,
    b: Optional[Row] = None,
    *,
    first: str = "",
    last: str = "",
    days: Union[int, str] = "",
) -> Row:
    a, b = a or {}, b or {}
    return dict(
        Check=check,
        File=a.get("File", ""),
        OtherFile=b.get("File", ""),
        Evidence=evidence,
        NextStep=step,
        FirstDate=first,
        LastDate=last,
        Days=days,
        Source=a.get("Source", ""),
        OtherSource=b.get("Source", ""),
        ID=a.get("ID", ""),
        OtherID=b.get("ID", ""),
    )


def _route_example(a: _Feed, b: _Feed, first: date) -> str:
    """Highlight the largest route count change, or a changed trip with equal counts."""
    x, y = a.profiles[a.daily[first]], b.profiles[b.daily[first]]
    left, right = Counter(), Counter()
    changed = set()
    for (route, signature), n in x.items():
        left[route] += n
        if y[route, signature] != n:
            changed.add(route)
    for (route, signature), n in y.items():
        right[route] += n
        if (route, signature) not in x:
            changed.add(route)
    route = min(changed, key=lambda r: (-abs(left[r] - right[r]), r))
    name = b.descriptions.get(route) or a.descriptions.get(route)
    label = f"Route {route} ({name})" if name else f"Route {route}"
    if left[route] == right[route]:
        return f"{label} has different trip details despite equal counts."
    return f"{label} has {left[route]} trips in the first file and {right[route]} in the second."


def _schedule_checks(report: Report, feeds: list[_Feed], index: dict[str, Row]) -> list[Row]:
    """Count only unresolved historical conflicts, applying the same limits as the timeline."""
    active = defaultdict(set)
    for row in report["daily"]:
        if row["Scope"] == "History" and row["Result"] == "Conflict":
            for key in row["Candidates"].split(", "):
                active[key].add(_iso(row["Date"]))
    handoffs = {r["ID"]: r for r in report["handoffs"]}
    result = []
    for a, b in itertools.combinations((f for f in feeds if f.key in active), 2):
        dates = sorted(d for d in active[a.key] & active[b.key] if a.daily[d] != b.daily[d])
        if not dates:
            continue
        first, last = dates[0], dates[-1]
        summary = (
            f"Schedules differ on {first}."
            if first == last
            else f"Schedules differ on {len(dates):,} days from {first} to {last}. "
            "On the first of those days,"
        )
        h = handoffs[a.key]
        if h["FirstScheduled"] == handoffs[b.key]["FirstScheduled"]:
            step = "Same start. Check which version covers the full network."
        elif h["NextIDs"] == b.key and h["ProposedEnd"]:
            step = f"Verify the second start before ending the first feed on {h['ProposedEnd']}."
        else:
            step = "Check the service notice and compare the first differing trips."
        result.append(
            _finding(
                "Schedule conflict",
                f"{summary} {_route_example(a, b, first)}",
                step,
                index[a.key],
                index[b.key],
                first=str(first),
                last=str(last),
                days=len(dates),
            )
        )
    return result


def _coverage_checks(report: Report, index: dict[str, Row]) -> list[Row]:
    """Group recurring uncovered days between the same neighbors into one check."""
    groups = defaultdict(list)
    previous = ""
    missing = []
    for row in report["daily"]:
        if row["Scope"] != "History":
            break
        if not row["Candidates"]:
            if row["Result"] == "Gap":
                missing.append(row["Date"])
            continue
        current = row["Candidates"]
        if previous and missing:
            groups[previous, current].extend(missing)
        previous, missing = current, []
    result = []
    for (left, right), dates in groups.items():
        a = index[left.split(", ")[0]]
        b = index[right.split(", ")[0]]
        result.append(
            _finding(
                "Coverage gap",
                f"No candidate on {dates[0]}."
                if len(dates) == 1
                else f"No candidate on {len(dates):,} days from {dates[0]} to {dates[-1]}.",
                "Check the surrounding calendars. Some days may have no scheduled service.",
                a,
                b if b != a else None,
                first=dates[0],
                last=dates[-1],
                days=len(dates),
            )
        )
    return result


def _disagreements(report: Report, feeds: list[_Feed], aliases: dict) -> list[Row]:
    """Put concrete input problems ahead of decisions that require external evidence."""
    root = Path(report["folder"])
    index = {r["ID"]: r for r in report["inventory"]}
    sources = {r["Source"]: r for r in report["inventory"]}
    checks = []
    for issue in report["issues"]:
        path = issue["Source"]
        checks.append(
            _finding(
                "Read issue",
                issue["Reason"],
                "Check the file or access permissions and rerun.",
                sources.get(path) or dict(File=_location(path, root), Source=path),
            )
        )
    if report["selection_issue"]:
        return checks
    packaging = []
    for f in feeds:
        if not f.daily or f.status == "Excluded":
            continue
        for evidence, step in f.date_checks:
            checks.append(_finding("Date mismatch", evidence, step, index[f.key]))
        for path in aliases[f.key]:
            if "!/" in path:
                packaging.append(
                    _finding(
                        "ZIP structure",
                        "The GTFS tables are inside a subfolder.",
                        "Put the table files at the ZIP root for import.",
                        dict(File=_location(path, root), Source=path, ID=f.key),
                    )
                )
        if f.status == "Review":
            checks.append(
                _finding(
                    "Review feed",
                    " · ".join(f.issues),
                    "Verify the operator and network coverage before including this feed.",
                    index[f.key],
                )
            )
    live = {row["Date"]: row["Candidates"] for row in report["daily"]}
    for change in report["service_changes"]:
        kind = change["Assessment"]
        if kind not in ("Nearby only", "Competing starts", "No matching start"):
            continue
        when = change["Date"]
        matches = [index[key] for key in change["CandidateIDs"].split(", ") if key]
        if not matches:
            covering = [index[key] for key in live.get(when, "").split(", ") if key]
            if any(row["WindowFrom"] == when for row in covering):
                continue
            checks.append(
                _finding(
                    "Service change",
                    f"No matching feed start for {when}.",
                    "Check whether an existing timetable already includes this change.",
                    *covering[:2],
                    first=when,
                )
            )
        for row in matches:
            if row["WindowFrom"] == when:
                continue
            checks.append(
                _finding(
                    "Service change",
                    f"Known change on {when}. First scheduled day {row['FirstService']}."
                    + (" Several files start near this date." if len(matches) > 1 else ""),
                    "Verify the effective date against a notice and the first affected trips.",
                    row,
                    first=when,
                )
            )
    checks.extend(_schedule_checks(report, feeds, index))
    checks.extend(_coverage_checks(report, index))
    checks.extend(packaging)
    return checks


def check_service_changes(
    report: Report,
    dates: Iterable[Union[str, date]] = (),
    *,
    expected_periods: Optional[Union[str, Path]] = None,
    tolerance_days: int = 7,
) -> list[Row]:
    """Check different date inputs against a completed audit without rereading any feeds."""
    return _changes(report, _date_inputs(dates, expected_periods, tolerance_days), tolerance_days)


def _agency_key(names: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({" ".join(name.casefold().split()) for name in names}))


def _cutoff(as_of: Optional[Union[str, date]], feeds: list[_Feed]) -> tuple[date, str]:
    if as_of:
        return _iso(as_of), "user-specified date"
    zones = {zone for feed in feeds if feed.daily for zone in feed.zones}
    if len(zones) == 1:
        zone = zones.pop()
        try:
            return datetime.now(ZoneInfo(zone)).date(), zone
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return date.today(), "local clock (no single usable agency time zone)"


def audit_gtfs(
    folder: Union[str, Path],
    *,
    agency_names: Iterable[str] = (),
    as_of: Optional[Union[str, date]] = None,
    minimum_routes: int = 1,
    near_match: float = 0.98,
    decisions: Optional[dict] = None,
    known_service_change_dates: Iterable[Union[str, date]] = (),
    expected_periods: Optional[Union[str, Path]] = None,
    tolerance_days: int = 7,
    progress_seconds: float = 30,
    use_prior_logs: bool = False,
    verbose: bool = True,
) -> Report:
    """Return tables in memory. No files are created or modified by this function."""
    if os.name != "nt" and str(folder).startswith("\\\\"):
        raise OSError(
            "Run on a Windows kernel with access to the share or set FOLDER to its mount."
        )
    root = Path(folder).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    if not (0 < near_match <= 1 and minimum_routes >= 0 and 0 < progress_seconds <= 86400):
        raise ValueError("Check the route, similarity and progress settings")
    if isinstance(agency_names, str):
        agency_names = [agency_names]
    target = _agency_key(agency_names)
    if "" in target or (decisions is not None and not isinstance(decisions, dict)):
        raise ValueError("Check agency names and the decisions dictionary")
    dates_file = Path(expected_periods).expanduser().resolve() if expected_periods else None
    entries = _date_inputs(known_service_change_dates, dates_file, tolerance_days)
    if as_of is not None:
        as_of = _iso(as_of)
    current: Row = dict(file="Discovering files", table="", count=0)
    start = time.monotonic()
    stop = threading.Event()
    by_id, problems, duplicates = {}, [], []
    aliases = defaultdict(list)

    def problem(source: Union[str, Path], exc: Union[Exception, str]) -> None:
        problems.append(dict(Source=str(source), Reason=str(exc) or type(exc).__name__))

    def heartbeat() -> None:
        while not stop.wait(progress_seconds):
            elapsed = timedelta(seconds=int(time.monotonic() - start))
            _log(f"{elapsed} | {current['count']} checked | {current['file']} | {current['table']}")

    worker = threading.Thread(target=heartbeat, name="GTFS audit progress", daemon=True)
    if verbose:
        LOG.setLevel(logging.INFO)
        _log(f"Read-only GTFS audit | {root}")
        worker.start()
    try:
        for origin, pairs, opener in _discover(root, problem, dates_file):
            current.update(file=origin, table="")
            files = dict(pairs)
            try:
                if len(files) != len(pairs):
                    raise ValueError("Repeated table filename in one directory")
                digest, raw = _fingerprint(files, opener, current)
                f = _Feed(origin, digest, raw)
                if f.key in by_id and by_id[f.key].digest != digest:
                    raise ValueError("Content ID collision. Check both SHA-256 values")
                aliases[f.key].append(origin)
                if f.key in by_id:
                    duplicates.append(
                        dict(ID=f.key, First=by_id[f.key].source, Copy=origin, SHA256=digest)
                    )
                    continue
                by_id[f.key] = f
                extra = sorted(files.keys() - _TABLES)
                if extra:
                    f.notes.append("Additional files included in identity: " + ", ".join(extra))
                try:
                    _parse(f, files, opener, current, target)
                except Exception as exc:
                    f.daily.clear()
                    f.status = "Error"
                    f.issues.append(f"{current['table']}: {exc}")
                    problem(origin, f.issues[-1])
            except Exception as exc:
                problem(origin, exc)
            finally:
                current["count"] += 1

        feeds = sorted(by_id.values(), key=lambda f: (f.meta.get("FirstService", "~"), f.key))
        systems = {f.system: f.meta["Agencies"] for f in feeds if f.system}
        selected = target or (next(iter(systems)) if len(systems) == 1 else ())
        selection_issue = ""
        if not selected and len(systems) > 1:
            selection_issue = (
                "Multiple systems found. Select the complete AGENCY_NAMES list "
                "for one system and rerun. See the inventory for names."
            )
        elif target and target not in systems:
            selection_issue = (
                "No exact agency set matched. Check AGENCY_NAMES against the inventory."
            )
        if selection_issue:
            for f in feeds:
                if f.daily:
                    f.daily.clear()
                    f.meta.pop("DayPatterns", None)
                    f.notes.append("Select one system to compare")
        as_of, clock = _cutoff(as_of, feeds)
        current.update(file="Joining source names", table="")
        origins = _origin_clues(root, feeds, problem) if use_prior_logs else defaultdict(set)
        floor = _screen(feeds, aliases, minimum_routes, decisions or {}, as_of)
        handoffs = _handoffs(feeds, as_of, decisions or {})
        inventory, provenance, comparisons = [], [], []
        for f in feeds:
            prior = sorted(origins[f.key])
            provenance.extend(dict(ID=f.key, OriginalPath=p) for p in prior)
            hints = _hints(aliases[f.key] + prior)
            if "," in hints:
                f.notes.append("Different filename dates for identical table content")
            if f.daily:
                past = [d for d in f.daily if d <= as_of]
                f.meta.update(
                    ScheduledThrough=str(max(past)) if past else "",
                    HistoricalDays=len(past),
                    FutureDays=len(f.daily) - len(past),
                )
            notes = " | ".join(f.issues + f.notes)
            inventory.append(
                dict(
                    ID=f.key,
                    Status=f.status,
                    File=_location(f.source, root),
                    Copies=len(aliases[f.key]),
                    **f.meta,
                    FilenameDates=hints,
                    Notes=notes,
                    WindowFrom=str(f.window[0] or ""),
                    WindowTo=str(f.window[1] or ""),
                    Source=f.source,
                    SHA256=f.digest,
                )
            )
        names = {r["ID"]: r["File"] for r in inventory}
        for row in handoffs:
            row["File"] = names[row["ID"]]
            row["NextFiles"] = " | ".join(names[k] for k in row["NextIDs"].split(", ") if k)
        comparable = [f for f in feeds if f.daily]
        for a, b in itertools.combinations(comparable, 2):
            current.update(file="Comparing GTFS schedules", table=f"{a.key} and {b.key}")
            pair = _compare(a, b, near_match, as_of)
            pair.update(FileA=names[a.key], FileB=names[b.key])
            comparisons.append(pair)
        comparisons.sort(
            key=lambda r: (
                r["Comparison"] in ("Different schedules", "Separate dates"),
                -(r["SharedTripPct"] or 0),
                -r["SharedDays"],
            )
        )
        periods, daily = _timeline(feeds, as_of)
    finally:
        stop.set()
        if verbose:
            worker.join()
    report = dict(
        folder=str(root),
        system=systems.get(selected, "GTFS"),
        clock=clock,
        selection_issue=selection_issue,
        tolerance_days=tolerance_days,
        as_of=str(as_of),
        route_floor=floor,
        near_match=near_match,
        examined=current["count"],
        inventory=inventory,
        duplicates=duplicates,
        comparisons=comparisons,
        handoffs=handoffs,
        timeline=periods,
        daily=daily,
        issues=problems,
        provenance=provenance,
    )
    report["service_changes"] = _changes(report, entries, tolerance_days)
    for row in handoffs:
        if entries and row["NextStart"]:
            day = _iso(row["NextStart"])
            matches = [
                str(d) for d in entries if d <= as_of and abs((day - d).days) <= tolerance_days
            ]
            row["KnownChange"] = ", ".join(matches) or "Unlisted"
            if matches and str(day) not in matches and row["ProposedEnd"]:
                # The new feed might start early or late. Keep both calendars intact.
                row["ProposedEnd"] = ""
                row["Assessment"] = (
                    "New feed starts near a different change date. Check the first affected trips."
                )
        else:
            row["KnownChange"] = ""
    report["disagreements"] = _disagreements(report, feeds, aliases)
    if verbose:
        print_summary(report)
    return report


def print_summary(report: Report) -> None:
    """Log results through the analysis cutoff."""
    _log(f"History through {report['as_of']} ({report['clock']}). Future dates shown separately.")
    counts = Counter(r["Status"] for r in report["inventory"])
    history = [r for r in report["daily"] if r["Scope"] == "History"]
    covered = [r for r in history if r["Candidates"]]
    _log(
        f"{report['examined']} checked | {len(report['inventory'])} distinct table sets | "
        f"{len(report['duplicates'])} exact copies | {len(report['issues'])} read/parse issues"
    )
    _log(" | ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "No feeds identified")
    if covered:
        _log(
            f"Provisional historical span {covered[0]['Date']} through {covered[-1]['Date']} "
            f"({len(covered):,} days with candidates)"
        )
        by_result = Counter(r["Result"] for r in history)
        _log(
            " | ".join(f"{k} on {n:,} {'day' if n == 1 else 'days'}" for k, n in by_result.items())
        )
    else:
        _log("No historical candidate days. Check the agency names, flags and read errors.")
    _log(f"{len(report['disagreements'])} checks to review. Source files unchanged.")


def _review_line(row: Row) -> str:
    names = " vs ".join(filter(None, (row["File"], row["OtherFile"])))
    return " | ".join(filter(None, (row["Check"], names, row["Evidence"], row["NextStep"])))


def _print_checks(report: Report, details: bool) -> None:
    rows = report["disagreements"]
    for row in rows if details else rows[:_PREVIEW]:
        _log(_review_line(row))
    if not details and len(rows) > _PREVIEW:
        hint = (
            'See report["disagreements"].'
            if "ipykernel" in sys.modules
            else "Use --details or --export DIR."
        )
        _log(f"{len(rows) - _PREVIEW} more checks. {hint}")
    if details:
        _print_details(report)


def _print_details(report: Report) -> None:
    _log("\nInventory | ID, file, agency, status, version, scheduled dates, declared dates")
    for r in report["inventory"]:
        _log(
            r["ID"],
            r["File"],
            r.get("Agencies", ""),
            r["Status"],
            r.get("Version") or "–",
            r.get("FirstService", "–"),
            r.get("LastService", "–"),
            "|",
            r.get("DeclaredStart") or "–",
            r.get("DeclaredEnd") or "–",
            r["Notes"],
        )
    for r in report["issues"]:
        _log("Check", r["Source"], r["Reason"])
    for r in report["duplicates"]:
        _log("Exact copy", r["Copy"], "=", r["First"])
    for row in report["service_changes"]:
        _log(
            row["Date"],
            row["Assessment"],
            row["ExactStarts"],
            row["NearbyStarts"],
            row["ReviewOnly"],
            row["Note"],
        )
    _log("\nPossible handoffs | dates require independent confirmation")
    for r in report["handoffs"]:
        _log(
            r["ID"],
            r["File"],
            r["FirstScheduled"],
            "| proposed end",
            r["ProposedEnd"] or "–",
            "|",
            r["Assessment"],
        )
    _log("\nSchedule comparisons | shared service days through", report["as_of"])
    for r in report["comparisons"]:
        if r["Comparison"] != "Separate dates":
            pct = str(r["SharedTripPct"]) + "%" if r["SharedDays"] else "no overlap"
            _log(
                r["A"],
                r["B"],
                r["Comparison"],
                pct,
                "| conflicts",
                r["ConflictDays"],
                "|",
                r["ChangedTables"] or "same normalized tables",
            )
    _log("\nHistorical schedule evidence | inclusive dates")
    for r in report["timeline"]:
        if r["Scope"] != "History":
            continue
        _log(
            r["From"],
            r["To"],
            r["Scope"],
            r["Result"],
            r["Candidates"] or r["ReviewOnly"] or "–",
            "|",
            r["NextStep"],
        )


# Report view
_PREVIEW = 5
_STYLE = """
.fxa {font:14px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;color:#192f38;
      background:#fff;max-width:1260px;margin:auto;padding:20px;box-sizing:border-box}
.fxa * {box-sizing:border-box}
.fxa h1,.fxa h2,.fxa p {margin:0 0 8px;color:inherit;line-height:1.35}
.fxa h1 {font-size:28px;font-weight:680;letter-spacing:-.5px}
.fxa h2 {font-size:19px;font-weight:650;margin-top:26px}
.fxa .hero {background:#103f42;color:white;padding:25px 28px;border-radius:10px}
.fxa .eyebrow {font-size:11px;letter-spacing:1.8px;text-transform:uppercase;color:#a3e1cc;
    font-weight:650}
.fxa .numbers {display:flex;flex-wrap:wrap;gap:10px 34px;margin-top:19px;color:#ceebe5}
.fxa .numbers b {font-size:23px;display:block;font-weight:650;color:white}
.fxa .note {color:#47606a;font-size:13px;margin-bottom:12px}
.fxa .warn {background:#fff3dd;border-left:4px solid #c57928;padding:12px 16px;margin-top:16px}
.fxa .scroller {overflow:auto;max-height:460px;border:1px solid #d8e4e5;border-radius:6px}
.fxa table {width:100%;font-size:13px;line-height:1.4;text-align:left;
    border-collapse:collapse;margin:0}
.fxa th,.fxa td {padding:9px 11px;text-align:left;vertical-align:top;
    border-bottom:1px solid #e1e9e9;
                color:#203a42;white-space:nowrap;background:#fff;font-variant-numeric:tabular-nums}
.fxa tr:nth-child(even) td {background:#f7fafa}
.fxa th {position:sticky;top:0;z-index:1;background:#e9f3f1;color:#294d4a;font-size:12px}
.fxa td.wrap {white-space:normal;min-width:175px;max-width:340px;overflow-wrap:anywhere}
.fxa td.key {font-family:ui-monospace,monospace;font-size:12px}
.fxa .tag {display:inline-block;padding:2px 7px;font-weight:600;border-radius:4px;
    background:#e3f2ed;color:#07624d}
.fxa .tag.check {background:#ffebd8;color:#964400}
.fxa .tag.muted {background:#edf0f4;color:#526478}
.fxa details {border-top:1px solid #d8e4e5;padding:13px 0}
.fxa summary {cursor:pointer;font-size:15px;font-weight:600;color:#075c57;margin:0 0 8px}
.fxa strong {color:inherit}
.fxa .chart {border:1px solid #d8e4e5;border-radius:6px;padding:16px 12px;overflow:auto;
    max-height:375px}
.fxa .axis,.fxa .track {margin-left:188px;min-width:250px;display:flex;
    justify-content:space-between;font-size:12px}
.fxa .track {position:relative;background:#eff3f3;height:16px;margin-top:8px}
.fxa .track label {position:absolute;left:-184px;width:180px;top:-2px;color:#284c50;overflow:hidden;
                  font:12px/20px ui-monospace,monospace;white-space:nowrap}
.fxa .track span {position:absolute;height:100%;background:#208b79;border-radius:2px;min-width:1px}
.fxa .track span.review {background:#c98236}
.fxa .track i {position:absolute;border-right:2px solid #142d37;height:22px;top:-3px}
.fxa .track em {position:absolute;background:#fff8;top:0;bottom:0;right:0}
.fxa li {margin:6px 0}
.fxa .checkrow {display:grid;grid-template-columns:minmax(0,35%) minmax(0,1fr);
    gap:8px 20px;padding:14px 0;border-top:1px solid #d8e4e5;overflow-wrap:anywhere}
.fxa .checkrow b {display:block;color:#163e4d;font-size:14px;line-height:1.4}
.fxa .checkrow .tag {margin-bottom:6px;font-size:12px}
.fxa .checkrow .step {margin:4px 0 0;color:#08645b;font-weight:550}
.fxa .checkrow p {margin:0}
.fxa .ok {padding:12px 0;color:#116852}
@media (max-width:720px) {.fxa .checkrow {grid-template-columns:1fr}}
"""


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _table(rows: list[Row], columns: dict[str, str]) -> str:
    if not rows:
        return '<p class="note">No entries.</p>'
    text = ['<div class="scroller"><table><thead><tr>']
    text.extend(f"<th>{_esc(label)}</th>" for label in columns.values())
    text.append("</tr></thead><tbody>")
    for row in rows:
        text.append("<tr>")
        for key in columns:
            value = row.get(key, "")
            content = _esc(value) if value != "" else "–"
            cls = "key" if key in ("ID", "A", "B") else ""
            if key in ("Result", "Status"):
                color = (
                    "check"
                    if value in ("Conflict", "Review", "Gap", "Review only", "Error")
                    else "muted"
                    if value in ("Excluded", "Other agency")
                    else ""
                )
                content = f'<span class="tag {color}">{content}</span>'
            elif key in (
                "Candidates",
                "ReviewOnly",
                "ReviewIDs",
                "ChangedRoutes",
                "RouteDetails",
                "ChangedTables",
                "Assessment",
                "Successors",
                "ExactStarts",
                "NearbyStarts",
                "Note",
                "KnownChange",
                "NextStep",
                "Source",
                "Reason",
                "File",
                "FileA",
                "FileB",
                "NextFiles",
                "Notes",
                "Copy",
                "First",
                "OriginalPath",
                "FilenameDates",
                "OutsideDeclaration",
            ):
                cls = "wrap"
            text.append(f'<td class="{cls}">{content}</td>')
        text.append("</tr>")
    text.append("</tbody></table></div>")
    return "".join(text)


def _chart(report: Report) -> str:
    rows = [
        r for r in report["inventory"] if r.get("ScheduledThrough") and r["Status"] != "Excluded"
    ]
    if not rows or not report["daily"]:
        return ""
    start = date.fromisoformat(report["daily"][0]["Date"])
    end = min(date.fromisoformat(report["daily"][-1]["Date"]), date.fromisoformat(report["as_of"]))
    span = (end - start).days + 1
    if span <= 0:
        return ""
    parts = ['<div class="chart">', f'<div class="axis"><b>{start}</b><b>{end}</b></div>']
    for r in rows:
        a = max(
            date.fromisoformat(r["FirstService"]),
            date.fromisoformat(r["WindowFrom"] or r["FirstService"]),
        )
        b = min(
            date.fromisoformat(r["ScheduledThrough"]),
            date.fromisoformat(r["WindowTo"] or r["LastService"]),
        )
        if a > b:
            continue
        left, width = (a - start).days * 100 / span, ((b - a).days + 1) * 100 / span
        style = "review" if r["Status"] == "Review" else ""
        caption = (r["Version"] or r["ID"]) + " · " + r["ID"][:6]
        parts.append(
            f'<div class="track" title="{_esc(r["File"])} | {a} – {b}">'
            f'<label>{_esc(caption)}</label><span class="{style}" '
            f'style="left:{left:.5f}%;width:{width:.5f}%"></span>'
        )
        parts.append("</div>")
    return (
        "<h2>Historical calendar coverage</h2>"
        '<p class="note">Green marks candidates and orange marks feeds requiring review. '
        "Bars stop at the audit date or earlier. Old schedules can overlap new ones. "
        "Only manual decisions narrow the evidence shown here.</p>" + "".join(parts) + "</div>"
    )


def _check_rows(rows: list[Row]) -> str:
    parts = []
    for row in rows:
        names = ""
        for name in (row["File"], row["OtherFile"]):
            if name:
                path, _, member = name.partition("!/")
                names += f'<b title="{_esc(name)}">{_esc(path)}</b>'
                if member and row["Check"] == "ZIP structure":
                    names += f"<small>Inside {_esc(member)}</small>"
        parts.append(
            '<div class="checkrow"><div>'
            f'<span class="tag check">{_esc(row["Check"])}</span>{names}</div>'
            f"<div><p>{_esc(row['Evidence'])}</p>"
            f'<p class="step">{_esc(row["NextStep"])}</p></div></div>'
        )
    return "".join(parts)


def render_report(report: Report) -> str:
    """Produce a self-contained HTML fragment for Jupyter or a local browser."""
    inv = report["inventory"]
    historical = [r for r in report["daily"] if r["Scope"] == "History"]
    timeline = [r for r in report["timeline"] if r["Scope"] == "History"]
    future = [r for r in report["timeline"] if r["Scope"] == "Future"]
    covered = [r for r in historical if r["Candidates"]]
    conflicts = [r for r in historical if r["Result"] == "Conflict"]
    gaps = [r for r in historical if not r["Candidates"]]
    pairs = [r for r in report["comparisons"] if r["Comparison"] != "Future feed"]
    near = [
        r
        for r in pairs
        if r["Comparison"] not in ("Different schedules", "Separate dates", "Similar stop patterns")
    ]
    checks = report["disagreements"]
    stats = [
        (len(checks), "checks to review"),
        (report["examined"], "feeds checked"),
        (len(report["duplicates"]), "exact copies"),
        (len(conflicts), "days with differing schedules"),
        (len(gaps), "days without a candidate"),
    ]
    handoff_cols = dict(
        File="File",
        Version="Version",
        ID="Content ID",
        FirstScheduled="First day",
        ProposedEnd="Suggested end",
        ManualEnd="Manual end",
        NextStart="Next start",
        NextFiles="Next files",
        KnownChange="Nearby change dates",
        Assessment="What to verify",
    )
    period_cols = dict(
        From="From",
        To="Through",
        Result="Assessment",
        Candidates="Content IDs",
        ConflictDays="Days different",
        FirstConflict="First difference",
        NextStep="Action",
        ReviewOnly="Flagged alternatives",
        OutsideDeclaration="Outside declaration",
    )
    pair_cols = dict(
        FileA="First file",
        FileB="Second file",
        Comparison="Comparison",
        SharedDays="Shared days",
        SharedTripPct="Trips matched %",
        ConflictDays="Days different",
        FirstConflict="First difference",
        FutureSharedDays="Future overlap",
        ChangedTables="Changed tables",
        ChangedRoutes="Affected routes",
        RouteDetails="Route names",
        OnlyDaysA="Days only A",
        OnlyDaysB="Days only B",
        A="ID A",
        B="ID B",
    )
    inventory_cols = dict(
        File="File",
        ID="Content ID",
        Version="Version",
        Status="Assessment",
        FirstService="First scheduled",
        ScheduledThrough="Through cutoff",
        LastService="Calendar horizon",
        FutureDays="Future days",
        Routes="Routes",
        Notes="Checks",
        Agencies="Agency",
        Publisher="Publisher",
        DeclaredStart="Declared start",
        DeclaredEnd="Declared end",
        FilenameDates="Name clues",
        Trips="Trips",
        ActiveDays="Active days",
        Copies="Copies",
    )
    sections = [
        "<style>" + _STYLE + '</style><div class="fxa"><div class="hero">',
        f'<p class="eyebrow">Schedule archive &nbsp; / &nbsp; As of {_esc(report["as_of"])}</p>',
        f"<h1>{_esc(report['system'])} service history</h1>",
        "<p>Scheduled service only. Verify release dates and actual operations independently.</p>",
        '<div class="numbers">',
    ]
    sections.extend(f"<div><b>{value:,}</b>{label}</div>" for value, label in stats)
    sections.append("</div></div>")
    if report["selection_issue"]:
        sections.append(f'<div class="warn">{_esc(report["selection_issue"])}</div>')
    elif not covered:
        sections.append(
            '<div class="warn">No historical candidate days. Check the inventory, '
            "agency selection and cutoff.</div>"
        )
    if checks:
        sections.append("<h2>What needs attention</h2>")
        sections.append(_check_rows(checks[:_PREVIEW]))
        if len(checks) > _PREVIEW:
            sections.append(
                f"<details><summary>Show {len(checks) - _PREVIEW} more checks</summary>"
                f"{_check_rows(checks[_PREVIEW:])}</details>"
            )
    elif covered:
        sections.append(
            '<p class="ok">No file or schedule disagreements flagged. '
            "Confirm the service periods against your records.</p>"
        )
    if covered:
        sections.append(
            f'<p class="note">{len(covered):,} days with candidates from {covered[0]["Date"]} '
            f"through {covered[-1]['Date']}. Source files unchanged.</p>"
        )
    sections.append("<h2>Supporting evidence</h2>")
    sections.append(
        f"<details><summary>Feed inventory ({len(inv)})</summary>"
        + _table(inv, inventory_cols)
        + "</details>"
    )
    if report.get("service_changes"):
        sections.extend(
            [
                "<details><summary>Known service changes</summary>",
                f'<p class="note">Compare each date with raw first trips and declared starts '
                f"within ±{report['tolerance_days']} days. Negative offsets indicate early starts. "
                "Each ID counts once. Dates are clues only. An earlier feed may already "
                "contain the change. Verify trips before accepting a handoff.</p>",
                _table(
                    report["service_changes"],
                    dict(
                        Date="Effective date",
                        Assessment="Evidence",
                        ExactStarts="Exact starts",
                        NearbyStarts="Nearby starts",
                        ReviewOnly="Flagged starts",
                        Note="Change to check",
                        ExpectedVersion="Expected version",
                        VersionMatches="Version matches",
                    ),
                ),
                "</details>",
            ]
        )
    sections.extend(
        [
            "<details><summary>Possible release handoffs</summary>",
            '<p class="note">Calendar ends may be padded while the next change is unknown. '
            "A suggested end is the day before a plausible successor starts. Verify it before "
            "entering a manual limit. The latest version has no inferred retirement date.</p>",
            _table(report["handoffs"], handoff_cols),
            "</details><details><summary>Timeline and coverage</summary>",
            _chart(report),
            '<p class="note">Conflicting feeds differ on at least one '
            "shared day. Old schedules can overlap new ones. Verify which timetable ran. "
            "A gap may be a no-service day.</p>",
            _table(timeline, period_cols),
            "</details><details><summary>Possible revisions and close matches</summary>",
            '<p class="note">Scores use shared days through the cutoff, including '
            "flagged feeds, before manual limits. Future overlap is counted separately. "
            "The changed table list compares the entire files.</p>",
            _table(near, pair_cols),
            "</details>",
        ]
    )
    for label, rows, columns in [
        (
            "Exact copies",
            report["duplicates"],
            dict(ID="Content ID", First="First seen", Copy="Same table bytes"),
        ),
        ("Historical schedule comparisons", pairs, pair_cols),
        ("Future calendar coverage", future, period_cols),
        ("Read and parsing issues", report["issues"], dict(Source="Source", Reason="Reason")),
        (
            "Original locations from matching logs",
            report["provenance"],
            dict(ID="Content ID", OriginalPath="Source"),
        ),
    ]:
        sections.append(
            f"<details><summary>{label} ({len(rows)})</summary>{_table(rows, columns)}</details>"
        )
    sections.append(f"""<details><summary>How to resolve the sequence</summary><ol>
    <li>Check agency, publisher, version and route count. Confirm that a candidate represents
    the full network. Check project exports against a dated release before including them.</li>
    <li>Look for release files, archived schedules or a service-change notice for each conflict.
    A calendar end date can be a planning horizon. An update may replace it earlier.</li>
    <li>Use DECISIONS to exclude an ID or specify an inclusive window supported by evidence.
    Rerun until every period has a verified feed or a documented gap.</li></ol></details>
    <details><summary>Reading the comparisons</summary>
    <p>Exact copies share the uncompressed bytes and lowercase names of all .txt and .geojson
    files in the feed directory. The secondary CSV check ignores column and row order,
    encoding marks and line endings. Other attachments are outside this comparison.</p>
    <p>Auto-screening uses the selected agency set, at least {report["route_floor"]}
    routes with trips and seven active days. Flagged or mixed feeds require review.
    Weekly calendars plus additions and removals determine service days for referenced trips.</p>
    <p>The trip score is twice the number of matching trip occurrences divided by both totals
    on shared days. Near matches require {report["near_match"] * 100:g}% and at least seven
    shared days. Trips use route label, direction, ordered stops, times, pickup and drop-off,
    timepoints and any frequency rules. Stop identity uses unique codes or falls back to IDs.
    Frequency trips count once per template. Route names and stop identifiers can change.</p>
    <p>Matching timetables can differ in fares, shapes, headsigns, stop details and accessibility.
    Review changed tables separately. This audit does not validate every GTFS field.</p>
    </details></div>""")
    return "".join(sections)


def export_reports(report: Report, parent: Union[str, Path]) -> Path:
    """Explicit opt-in. Create a new, local report directory outside the source tree."""
    base = Path(parent).expanduser().resolve()
    root = Path(report["folder"])
    if base == root or root in base.parents:
        raise ValueError("Choose a report folder outside the GTFS source tree.")
    out = base / datetime.now().strftime("GTFS-audit-%Y%m%d-%H%M%S-%f")
    out.mkdir(parents=True, exist_ok=False)
    with (out / "index.html").open("x", encoding="utf-8") as stream:
        stream.write(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>GTFS schedule audit</title>'
        )
        stream.write(render_report(report))
    for name, rows in report.items():
        if not isinstance(rows, list) or (not rows and name != "disagreements"):
            continue
        fields = list(dict.fromkeys(k for row in rows for k in row)) or list(_finding("", "", ""))
        with (out / (name + ".csv")).open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        k: "'" + v
                        if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                        else v
                        for k, v in row.items()
                    }
                )
    settings = "Notebook or imported review. See the effective settings below."
    source = globals().get("__file__")
    if source and Path(source).is_file() and Path(source).name == "gtfs_archive_audit.py":
        full = Path(source).read_text(encoding="utf-8")
        settings = full[
            full.index("# === BEGIN CONFIG ===") : full.index("# === END CONFIG ===")
            + len("# === END CONFIG ===")
        ]
    run = dict(
        Folder=report["folder"],
        System=report["system"],
        Cutoff=report["as_of"],
        RouteFloor=report["route_floor"],
        NearMatch=report["near_match"],
        ToleranceDays=report["tolerance_days"],
        KnownDates=[r["Date"] for r in report["service_changes"]],
        Manual=[
            (r["ID"], r["Status"], r["WindowFrom"], r["WindowTo"])
            for r in report["inventory"]
            if r["Status"] in {"Included", "Excluded"}
        ],
    )
    (out / "audit_runlog.txt").write_text(
        f"{datetime.now().astimezone().isoformat()}\n{source or 'Jupyter'}\n{settings}\n"
        + json.dumps(run, indent=2)
        + f"\n\nChecks to review ({len(report['disagreements'])})\n"
        + "\n".join(_review_line(r) for r in report["disagreements"]),
        encoding="utf-8",
    )
    return out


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
    """Create a command-line interface with the same defaults as the notebook."""
    parser = argparse.ArgumentParser(
        description="Read-only GTFS archive audit",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--details", action="store_true", help="Log the full evidence")
    parser.add_argument("--export", metavar="DIR", help="Save reports outside the input tree")
    parser.add_argument("--folder", default=FOLDER, help="Root folder of GTFS feeds")
    parser.add_argument(
        "--agency", nargs="+", action="extend", help="Full name of each agency in this system"
    )
    parser.add_argument(
        "--change-date", action="extend", nargs="+", help="Known YYYY-MM-DD start dates"
    )
    parser.add_argument(
        "--expected-periods",
        default=EXPECTED_PERIODS_FILE,
        metavar="FILE",
        help="UTF-8 .txt with one YYYY-MM-DD per line or CSV with a start_date column",
    )
    parser.add_argument(
        "--tolerance-days", type=int, default=TOLERANCE_DAYS, help="Nearby start window"
    )
    parser.add_argument("--as-of", default=AS_OF, help="Last historical day, YYYY-MM-DD")
    parser.add_argument(
        "--near-match", type=float, default=NEAR_MATCH, help="Matched trip fraction"
    )
    parser.add_argument(
        "--min-routes", type=int, default=MIN_ROUTES, help="Minimum candidate routes"
    )
    parser.add_argument(
        "--progress-seconds", type=float, default=PROGRESS_SECONDS, help="Progress interval"
    )
    parser.add_argument(
        "--prior-logs",
        action=argparse.BooleanOptionalAction,
        default=USE_PRIOR_LOGS,
        help="Look for collector reports",
    )
    parser.add_argument(
        "--decisions",
        type=json.loads,
        default=DECISIONS,
        help="JSON object mapping IDs to [start, end] or null",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run a read-only audit. Return 2 for configuration errors and 1 for runtime failures."""
    global report
    report = {}
    if "ipykernel" in sys.modules:
        # Notebook output is often captured by a root handler that filters INFO.
        if not LOG.handlers:
            LOG.addHandler(logging.StreamHandler(sys.stdout))
        LOG.propagate = False
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    if not args.folder:
        LOG.error("Set FOLDER in CONFIGURATION to the folder containing your GTFS feeds.")
        return 2
    try:
        report = audit_gtfs(
            args.folder,
            as_of=args.as_of,
            minimum_routes=args.min_routes,
            near_match=args.near_match,
            decisions=args.decisions,
            progress_seconds=args.progress_seconds,
            use_prior_logs=args.prior_logs,
            agency_names=args.agency if args.agency is not None else AGENCY_NAMES,
            known_service_change_dates=(
                args.change_date if args.change_date is not None else KNOWN_SERVICE_CHANGE_DATES
            ),
            expected_periods=args.expected_periods,
            tolerance_days=args.tolerance_days,
        )
        if "ipykernel" in sys.modules:
            try:
                notebook = import_module("IPython.display")
            except ImportError:
                _print_checks(report, args.details)
            else:
                notebook.display(notebook.HTML(render_report(report)))
        else:
            _print_checks(report, args.details)
        if args.export:
            _log("Reports saved in", export_reports(report, args.export))
        if report["selection_issue"]:
            LOG.error("%s", report["selection_issue"])
            return 2
        if not any(row.get("DayPatterns") for row in report["inventory"]):
            LOG.error("No usable timetables. Check agency selection, directory and read issues.")
            return 1
        LOG.info("Review complete. Source files unchanged.")
        return 0
    except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
        LOG.error("Check the configuration. %s", exc)
        return 2
    except (OSError, csv.Error, RuntimeError) as exc:
        LOG.error("Audit failed. %s", exc)
        return 1


if __name__ == "__main__":
    exit_code = main()
    if "ipykernel" not in sys.modules:
        raise SystemExit(exit_code)
