"""Compare proposed weekday schedules using historical TIDES trip profiles.

Report usable trip and segment observations independently. Only common complete
profiles enter the replay. Carry delay through same-terminal returns after
the minimum turn. Hold early departures.
Estimates assume independent successive trips and fixed times for new legs.

Inputs
------
- trips_performed.csv and stop_visits.csv with local ISO timestamps. Explicit
  cancellations and skipped visits cannot supply runtime observations.
- sources.csv mapping dated scheduled trip IDs to stable slots.
- Optional --expected-days CSV with one slot and service_date per scheduled day.
- plans.csv with one row per option, slot and segment. See the worked example
  in tests/fixtures/schedule_replay and the accompanying guide.

Outputs
-------
- One XLSX with period, trip and segment comparisons, coverage and assumptions.
- A matching _runlog.txt containing configuration and effective arguments.

Typical usage
-------------
Set INPUT_DIR and OUTPUT_XLSX below or pass --input and --output. Run with
Python or %run in Jupyter. Requires openpyxl. Use a new output path per run.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Iterator, List, NamedTuple, Optional, Sequence

from openpyxl import Workbook

# CONFIGURATION
# === BEGIN CONFIG ===
INPUT_DIR: Path | None = None
OUTPUT_XLSX: Path | None = None
BASELINE = "current"
TURN_MIN = 5
INITIAL_DELAY_MIN = 0
LATE_MIN = 5
FLEET_LIMIT = 0  # Zero disables the per-period limit.
EXPECTED_DAYS: Path | None = None  # Optional dated schedule ledger with slot,service_date.
MIN_COVERAGE = 0.80  # Diagnostic fraction only. Never filters samples or labels service.
REQUIRE_RUN_LOG = True
# === END CONFIG ===


class Leg(NamedTuple):
    """One timepoint interval, with all durations stored in seconds."""

    origin: str
    destination: str
    scheduled: int
    source: tuple[str, str, str] | None
    adjustment: int
    assumption: int | None
    miles: float | None


class Trip(NamedTuple):
    """A service-day departure and its ordered intervals."""

    slot: str
    start: int
    legs: list[Leg]
    next_slot: str | None = None

    @property
    def end(self) -> int:
        """Return elapsed service seconds at the terminal."""
        return self.start + sum(leg.scheduled for leg in self.legs)


def records(path: Path, required: str, optional: str = "") -> Iterator[dict[str, str]]:
    """Read only required columns and preserve leading zeros in identifiers."""
    names = required.split()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        missing = set(names).difference(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path.name} missing {sorted(missing)}")
        names.extend(name for name in optional.split() if name in (reader.fieldnames or []))
        for row in reader:
            if None in row or any(row[name] is None for name in names):
                raise ValueError(f"Malformed row {reader.line_num} in {path.name}")
            yield {name: row[name].strip() for name in names}


def seconds(value: str) -> int:
    """Read durations in minutes to the nearest second."""
    return round(float(value) * 60)


def parse_leg(row: dict[str, str]) -> Leg:
    """Require either observed endpoints or an explicit estimate in minutes."""
    source = (row["from_seq"], row["to_seq"], row["end_event"])
    assumed = seconds(row["assumed_min"]) if row["assumed_min"] else None
    delta = seconds(row["adjust_min"] or "0")
    run = seconds(row["run_min"])
    miles = float(row["miles"]) if row["miles"] else None
    if not row["origin"] or not row["destination"] or run <= 0:
        raise ValueError("Each segment requires endpoints and positive run_min")
    if miles is not None and (not math.isfinite(miles) or miles <= 0):
        raise ValueError("Miles must be positive when supplied")
    if assumed is None:
        if source[2] not in ("arrival", "departure") or int(source[0]) >= int(source[1]):
            raise ValueError("Use increasing source sequences and arrival or departure")
    elif any(source) or assumed <= 0 or delta:
        raise ValueError("Use positive assumed_min alone for a new segment")
    return Leg(
        row["origin"],
        row["destination"],
        run,
        source if assumed is None else None,
        delta,
        assumed,
        miles,
    )


def read_plans(path: Path, baseline: str) -> dict[tuple[str, str], list[Trip]]:
    """Check common service slots, continuity, ordering and departure times."""
    groups: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
    columns = (
        "option period slot sequence start_min origin destination run_min "
        "from_seq to_seq end_event adjust_min assumed_min miles"
    )
    for row in records(path, columns, "next_slot"):
        key = (row["option"], row["period"], row["slot"])
        if not all(key):
            raise ValueError("Option, period and slot are required")
        groups[key].append(row)
    plans: dict[tuple[str, str], list[Trip]] = defaultdict(list)
    slots: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for (option, period, slot), rows in groups.items():
        rows.sort(key=lambda r: int(r["sequence"]))
        starts = {seconds(row["start_min"]) for row in rows}
        if len(starts) != 1 or min(starts) < 0:
            raise ValueError(f"Check start_min for {slot}")
        if [int(row["sequence"]) for row in rows] != list(range(1, len(rows) + 1)):
            raise ValueError(f"Number segments from 1 without gaps for {slot}")
        legs = [parse_leg(row) for row in rows]
        if any(a.destination != b.origin for a, b in zip(legs, legs[1:])):
            raise ValueError(f"Disconnected segments for {slot}")
        # Assumed legs do not consume any part of the historical trip.
        sources = [leg.source for leg in legs if leg.source is not None]
        for left, right in zip(sources, sources[1:]):
            if int(left[1]) > int(right[0]):
                raise ValueError(
                    f"Overlapping or reversed source intervals for {option}/{period}/{slot}: "
                    f"{left[0]}-{left[1]} followed by {right[0]}-{right[1]}"
                )
        links = {row.get("next_slot") for row in rows}
        if len(links) != 1:
            raise ValueError(f"Use the same next_slot for every segment of {slot}")
        plans[option, period].append(Trip(slot, starts.pop(), legs, links.pop()))
        slots[option].add((period, slot))
    if baseline not in slots or any(s != slots[baseline] for s in slots.values()):
        raise ValueError("Include the baseline and the same period/slot pairs in every option")
    if len({s for _, s in slots[baseline]}) != len(slots[baseline]):
        raise ValueError("Use unique slot IDs across periods")
    return plans


class Observation(NamedTuple):
    """Independent whole-trip duration and stop timestamps for one unambiguous slot-day."""

    runtime: int | None
    visits: dict[tuple[str, str], datetime | None]


class Evidence(NamedTuple):
    """Keep marginal runtime samples separate from the paired observations for replay."""

    trips: list[int]
    segments: dict[tuple[str, str, str], list[int]]
    profiles: list[dict]
    days: int


@lru_cache(maxsize=4096)
def service_date(value: str) -> date:
    """Use a common calendar key for ISO, GTFS and US service dates."""
    try:
        if "/" in value:
            return datetime.strptime(value, "%m/%d/%Y").date()
        if len(value) == 8 and value.isdigit():
            return datetime.strptime(value, "%Y%m%d").date()
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"Invalid service date {value!r}. Use YYYY-MM-DD, YYYYMMDD or M/D/YYYY."
        ) from exc


def timestamp(value: str) -> datetime | None:
    """Accept actual ISO timestamps only. A bare date is not a midnight observation."""
    if len(value) < 16 or value[10] not in ("T", " "):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def elapsed(start: datetime | None, end: datetime | None) -> int | None:
    """Exclude unavailable, nonpositive and incompatible timestamp pairs."""
    if start is None or end is None or (start.tzinfo is None) != (end.tzinfo is None):
        return None
    seconds_seen = round((end - start).total_seconds())
    return seconds_seen if seconds_seen > 0 else None


def read_history(
    folder: Path, slots: set[str], expected: Path | None
) -> tuple[dict, Counter, Counter]:
    """Link TIDES by service date and performed ID without inferring operation status."""
    mappings: dict[tuple[str, str], list[tuple[date, date, str]]] = defaultdict(list)
    for row in records(
        folder / "sources.csv", "slot route_id trip_id_scheduled start_date end_date"
    ):
        if not all(row.values()) or row["slot"] not in slots:
            raise ValueError("Check sources.csv for blanks or unknown slots")
        key = (row["route_id"], row["trip_id_scheduled"])
        start, end = service_date(row["start_date"]), service_date(row["end_date"])
        if start > end or any(start <= b and a <= end for a, b, _ in mappings[key]):
            raise ValueError(f"Overlapping or reversed mapping for {key}")
        mappings[key].append((start, end, row["slot"]))
    slot_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    for windows in mappings.values():
        for start, end, slot in windows:
            slot_windows[slot].append((start, end))
    if slots.difference(slot_windows):
        raise ValueError(
            f"Missing sources.csv mapping for {sorted(slots.difference(slot_windows))}"
        )
    matches: dict[tuple[str, date], list[tuple[str, int | None]]] = defaultdict(list)
    owners: dict[tuple[date, str], str | None] = {}
    columns = "service_date trip_id_performed route_id trip_id_scheduled"
    for row in records(
        folder / "trips_performed.csv",
        columns,
        "actual_trip_start actual_trip_end schedule_relationship",
    ):
        day = service_date(row["service_date"])
        performed = row["trip_id_performed"]
        windows = mappings.get((row["route_id"], row["trip_id_scheduled"]), [])
        mapped = next((name for start, end, name in windows if start <= day <= end), None)
        # Visits carry no route key. An unmapped trip can still claim the same visits.
        if performed and owners.setdefault((day, performed), mapped) != mapped:
            raise ValueError(f"Nonunique TIDES performed key on {day}: {performed!r}")
        if mapped is None:
            continue
        if row.get("schedule_relationship", "").casefold() in ("canceled", "cancelled"):
            # Keep the day in coverage without linking any stale visits or actuals.
            matches[mapped, day].append(("", None))
            continue
        duration = elapsed(
            timestamp(row.get("actual_trip_start", "")),
            timestamp(row.get("actual_trip_end", "")),
        )
        matches[mapped, day].append((performed, duration))
    # A mapping window may contain weekends, holidays and days with no scheduled service.
    # Count only represented days unless the analyst supplies an explicit schedule.
    denominator = Counter(slot for slot, _ in matches)
    if expected is not None:
        ledger: set[tuple[str, date]] = set()
        for row in records(expected, "slot service_date"):
            slot, day = row["slot"], service_date(row["service_date"])
            key_day = (slot, day)
            if key_day in ledger or not any(a <= day <= b for a, b in slot_windows.get(slot, [])):
                raise ValueError(f"Duplicate or unmapped expected slot-day {key_day}")
            ledger.add(key_day)
        if {slot for slot, _ in ledger} != slots or not ledger.issuperset(matches):
            raise ValueError("Expected days must cover all slots and all mapped observations")
        denominator = Counter(slot for slot, _ in ledger)
    linked: dict[tuple[date, str], Observation] = {}
    duplicates: Counter[str] = Counter()
    history: dict[str, dict[date, Observation]] = defaultdict(dict)
    for (slot, day), rows in matches.items():
        if len(rows) != 1:
            duplicates[slot] += 1
            continue
        performed, runtime = rows[0]
        observation = Observation(runtime, {})
        history[slot][day] = observation
        if performed:
            linked[day, performed] = observation
    columns = (
        "service_date trip_id_performed trip_stop_sequence "
        "actual_departure_time actual_arrival_time"
    )
    for row in records(folder / "stop_visits.csv", columns, "schedule_relationship"):
        sample = linked.get((service_date(row["service_date"]), row["trip_id_performed"]))
        if sample is None:
            continue
        status = row.get("schedule_relationship", "").casefold()
        for event in ("arrival", "departure"):
            visit_key = (row["trip_stop_sequence"], event)
            if visit_key in sample.visits or status in ("skipped", "canceled", "cancelled"):
                sample.visits[visit_key] = None
            else:
                sample.visits[visit_key] = timestamp(row[f"actual_{event}_time"])
    return history, duplicates, denominator


def coverage_rate(n: int, days: int) -> float | None:
    """Leave coverage blank if there is no denominator."""
    return n / days if days else None


def sample_profiles(
    plans: dict, args: argparse.Namespace
) -> tuple[dict[str, Evidence], list[dict]]:
    """Keep every usable interval, but use common complete days to replay alternatives."""
    required: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    periods = {}
    for (_, period), trips in plans.items():
        for trip in trips:
            required[trip.slot].update(leg.source for leg in trip.legs if leg.source)
            periods[trip.slot] = period
    history, excluded, denominator = read_history(args.input, set(required), args.expected_days)
    evidence = {}
    coverage = []
    for slot, sources in sorted(required.items()):
        if not sources:
            raise ValueError(f"{slot} requires a historical reference in at least one option")
        complete = []
        trips_seen = []
        segments: dict[tuple[str, str, str], list[int]] = {source: [] for source in sources}
        for sample in history[slot].values():
            if sample.runtime is not None:
                trips_seen.append(sample.runtime)
            durations = {}
            for source in sources:
                first, last, event = source
                duration = elapsed(
                    sample.visits.get((first, "departure")), sample.visits.get((last, event))
                )
                if duration is not None:
                    segments[source].append(duration)
                    durations[source] = duration
            if len(durations) == len(sources):
                complete.append(durations)
        days = denominator[slot]
        evidence[slot] = Evidence(trips_seen, segments, complete, days)
        unique = len(history[slot])
        trip_rate = coverage_rate(len(trips_seen), days)
        profile_rate = coverage_rate(len(complete), days)
        coverage.append(
            dict(
                slot=slot,
                period=period,
                denominator="scheduled" if args.expected_days else "mapped",
                days=days,
                mapped_days=unique + excluded[slot],
                duplicate_days=excluded[slot],
                unique_days=unique,
                incomplete_days=unique - len(complete),
                observed_trips=len(trips_seen),
                trip_coverage=trip_rate,
                profiles=len(complete),
                profile_coverage=profile_rate,
                low_trip_coverage=trip_rate is None or trip_rate < args.min_coverage,
                low_profile_coverage=profile_rate is None or profile_rate < args.min_coverage,
            )
        )
    return evidence, coverage


def percentile(values: list[int], fraction: float) -> float:
    """Return a linearly interpolated percentile in minutes."""
    ordered = sorted(values)
    rank = fraction * (len(ordered) - 1)
    i = int(rank)
    return (ordered[i] + (ordered[math.ceil(rank)] - ordered[i]) * (rank - i)) / 60


def replay_trip(
    trip: Trip,
    profiles: list[dict],
    incoming: dict[int, float],
    late: int,
    *,
    observations: Evidence | None = None,
    min_coverage: float = MIN_COVERAGE,
) -> tuple[dict[int, float], list[dict], dict]:
    """Combine each incoming delay with whole observed trips, preserving within-trip dependence."""
    paths: list[tuple[int, ...]] = []
    for sample in profiles:
        durations = []
        for leg in trip.legs:
            value = sample[leg.source] + leg.adjustment if leg.source else leg.assumption
            if value is None or value <= 0:
                raise ValueError(f"Nonpositive adjusted runtime for {trip.slot}")
            durations.append(int(value))
        paths.append(tuple(durations))
    # Stream the product of incoming delays and profiles. Only terminal delay
    # matters to the next trip, so histories with equal delays can be pooled.
    outgoing: dict[int, float] = defaultdict(float)
    rates = [0.0] * len(trip.legs)
    counts = Counter(paths)
    for initial, probability in incoming.items():
        for path, n in counts.items():
            mass = probability * n / len(paths)
            delay = initial
            for i, leg in enumerate(trip.legs):
                delay = max(0, delay + path[i] - leg.scheduled)
                if delay <= late:
                    rates[i] += mass
            outgoing[delay] += mass
    details = []
    for i, leg in enumerate(trip.legs):
        # These percentiles are descriptive. Do not substitute marginal draws into replay.
        times = []
        if leg.source:
            times = (
                observations.segments[leg.source]
                if observations is not None
                else [sample[leg.source] for sample in profiles]
            )
        rate = (
            coverage_rate(len(times), observations.days)
            if observations is not None and leg.source
            else None
        )
        details.append(
            dict(
                sequence=i + 1,
                origin=leg.origin,
                destination=leg.destination,
                run_min=leg.scheduled / 60,
                miles=leg.miles,
                scheduled_mph=leg.miles * 3600 / leg.scheduled if leg.miles else None,
                source="observed" if leg.source else "assumed",
                adjust_min=leg.adjustment / 60,
                assumed_min=leg.assumption / 60 if leg.assumption else None,
                observed_n=len(times),
                median_min=percentile(times, 0.5) if times else None,
                p85_min=percentile(times, 0.85) if times else None,
                coverage=rate,
                low_coverage=(rate is None or rate < min_coverage)
                if leg.source and observations
                else None,
                otp=min(1.0, rates[i]) if incoming and paths else None,
            )
        )
    totals = [sum(path) for path in paths]
    result = dict(
        start_otp=min(1.0, sum(p for d, p in incoming.items() if d <= late)) if incoming else None,
        terminal_otp=details[-1]["otp"],
        profiles=len(paths),
        modeled_median_min=percentile(totals, 0.5) if totals else None,
        modeled_p85_min=percentile(totals, 0.85) if totals else None,
    )
    return outgoing, details, result


def pair_returns(trips: list[Trip], turn: int) -> dict[str, tuple[str, int]]:
    """Validate explicit links or reuse the latest eligible arrival at each terminal."""
    if any(t.next_slot is not None for t in trips):
        lookup = {t.slot: t for t in trips}
        used: set[str] = set()
        fixed = {}
        for trip in trips:
            if not trip.next_slot:
                continue
            target = lookup.get(trip.next_slot)
            if target is None or target.slot in used:
                raise ValueError(f"Unknown or duplicate return {trip.next_slot} from {trip.slot}")
            gap = target.start - trip.end
            if gap < turn or target.legs[0].origin != trip.legs[-1].destination:
                raise ValueError(f"Infeasible terminal or turn from {trip.slot} to {target.slot}")
            fixed[trip.slot] = (target.slot, gap)
            used.add(target.slot)
        return fixed
    available: dict[str, list[Trip]] = defaultdict(list)
    returns = {}
    for trip in sorted(trips, key=lambda t: (t.start, t.slot)):
        pool = available[trip.legs[0].origin]
        ready = [t for t in pool if t.end + turn <= trip.start]
        if ready:
            previous = max(ready, key=lambda t: (t.end, t.slot))
            pool.remove(previous)
            returns[previous.slot] = (trip.slot, trip.start - previous.end)
        available[trip.legs[-1].destination].append(trip)
    return returns


def evaluate(args: argparse.Namespace) -> dict[str, list[dict]]:
    """Compare running time, terminal recovery, fleet requirement and modeled OTP."""
    plans = read_plans(args.input / "plans.csv", args.baseline)
    evidence, coverage = sample_profiles(plans, args)
    thin = [
        row["slot"] for row in coverage if row["low_trip_coverage"] or row["low_profile_coverage"]
    ]
    if thin:
        logging.warning("Slots with low runtime coverage: %d. See Coverage.", len(thin))
    if any(not row["profiles"] for row in coverage):
        logging.warning("No complete profiles for some slots. Affected OTP cells are blank.")
    periods = []
    trips = []
    segments = []
    for (option, period), group in sorted(plans.items()):
        key = dict(option=option, period=period)
        returns = pair_returns(group, args.turn * 60)
        incoming: dict[str, dict[int, float]] = {}
        terminal_rates = []
        point_rates = []
        for trip in sorted(group, key=lambda t: (t.start, t.slot)):
            start = incoming.get(trip.slot, {args.initial_delay * 60: 1.0})
            observed = evidence[trip.slot]
            outgoing, details, result = replay_trip(
                trip,
                observed.profiles,
                start,
                args.late * 60,
                observations=observed,
                min_coverage=args.min_coverage,
            )
            nxt, gap = returns.get(trip.slot, ("", 0))
            if nxt:
                carry: dict[int, float] = defaultdict(float)
                for delay, prob in outgoing.items():
                    carry[max(0, delay + args.turn * 60 - gap)] += prob
                incoming[nxt] = carry
            run = trip.end - trip.start
            trips.append(
                dict(
                    **key,
                    slot=trip.slot,
                    start_min=trip.start / 60,
                    end_min=trip.end / 60,
                    layover_min=gap / 60,
                    run_min=run / 60,
                    total_min=(run + gap) / 60,
                    next_slot=nxt,
                    observed_n=len(observed.trips),
                    observed_median_min=percentile(observed.trips, 0.5) if observed.trips else None,
                    observed_p85_min=percentile(observed.trips, 0.85) if observed.trips else None,
                    **result,
                )
            )
            terminal_rates.append(result["terminal_otp"])
            for detail in details:
                point_rates.append(detail["otp"])
                segments.append(dict(**key, slot=trip.slot, **detail))
        buses = len(group) - len(returns)
        running = sum(t.end - t.start for t in group)
        layover = sum(gap for _, gap in returns.values())
        periods.append(
            dict(
                **key,
                trips=len(group),
                pvr=buses,
                pairing="automatic" if group[0].next_slot is None else "specified",
                over_limit=max(0, buses - args.fleet_limit) if args.fleet_limit else None,
                run_min=running / 60,
                layover_min=layover / 60,
                total_min=(running + layover) / 60,
                terminal_otp=sum(terminal_rates) / len(terminal_rates)
                if None not in terminal_rates
                else None,
                timepoint_otp=sum(point_rates) / len(point_rates)
                if None not in point_rates
                else None,
            )
        )
    for table, keys, fields in [
        (periods, ("period",), ("pvr", "run_min", "layover_min", "total_min")),
        (trips, ("period", "slot"), ("run_min", "layover_min", "total_min")),
        (segments, ("period", "slot", "origin", "destination"), ("run_min",)),
    ]:
        reference: dict[tuple, list] = defaultdict(list)
        for row in table:
            if row["option"] == args.baseline:
                reference[tuple(row[k] for k in keys)].append(row)
        occurrences = Counter(tuple(row[k] for k in ("option", *keys)) for row in table)
        for row in table:
            identifier = tuple(row[k] for k in keys)
            matches = reference[identifier]
            unique = len(matches) == 1 and occurrences[(row["option"], *identifier)] == 1
            for field in fields:
                row["change_" + field] = row[field] - matches[0][field] if unique else None
    settings = [dict(setting=k, value=str(v)) for k, v in vars(args).items()]
    return {
        "By period": periods,
        "By trip": trips,
        "By segment": segments,
        "Coverage": coverage,
        "Settings": settings,
    }


def save_report(args: argparse.Namespace, tables: dict[str, list[dict]]) -> None:
    """Write a plain workbook and record actual settings, including command-line overrides."""
    output = args.output
    output.parent.mkdir(exist_ok=True, parents=True)
    log = output.with_name(output.stem + "_runlog.txt")
    book = Workbook(write_only=True)
    for name, rows in tables.items():
        sheet = book.create_sheet(name)
        sheet.append(list(rows[0]))
        for row in rows:
            sheet.append(
                [
                    v if not isinstance(v, str) or not v.startswith("=") else "'" + v
                    for v in row.values()
                ]
            )
    try:
        source = Path(__file__).resolve() if "__file__" in globals() else None
        config = extract_config_block(source) if source else "Notebook cell (see settings below)"
        text = "\n".join(
            [
                datetime.now().astimezone().isoformat(),
                str(source),
                config,
                json.dumps(vars(args), default=str, indent=2),
            ]
        )
        with log.open("x", encoding="utf-8") as stream:
            stream.write(text)
    except (OSError, ValueError):
        if REQUIRE_RUN_LOG:
            raise
        logging.warning("Could not write run log %s", log)
    with output.open("xb") as target:
        book.save(target)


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
    """Mirror the notebook configuration in the CLI."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--input", type=Path, default=INPUT_DIR, help="Folder with the four CSV files"
    )
    parser.add_argument("--output", type=Path, default=OUTPUT_XLSX, help="New workbook path")
    parser.add_argument("--baseline", default=BASELINE, help="Reference option name")
    parser.add_argument(
        "--turn", type=int, default=TURN_MIN, help="Minimum terminal turn in minutes"
    )
    parser.add_argument(
        "--initial-delay",
        type=int,
        default=INITIAL_DELAY_MIN,
        help="Minutes late on the first trip of each chain",
    )
    parser.add_argument(
        "--late", type=int, default=LATE_MIN, help="Inclusive late threshold in minutes"
    )
    parser.add_argument(
        "--fleet-limit", type=int, default=FLEET_LIMIT, help="Buses per period, 0 disables"
    )
    parser.add_argument(
        "--expected-days",
        type=Path,
        default=EXPECTED_DAYS,
        help="Optional scheduled slot,service_date CSV for coverage only",
    )
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=MIN_COVERAGE,
        help="Flag coverage below this fraction without discarding samples",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Validate inputs and evaluate all alternatives without modifying source data."""
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    if (
        not args.input
        or not args.input.is_dir()
        or not args.output
        or args.output.suffix.lower() != ".xlsx"
    ):
        logging.error("Set --input to a data folder and --output to a new .xlsx file")
        return 2
    if args.output.exists() or args.output.with_name(args.output.stem + "_runlog.txt").exists():
        logging.error("Choose a fresh output name for both workbook and run log")
        return 2
    if not 0 <= args.min_coverage <= 1:
        logging.error("Use --min-coverage between 0 and 1")
        return 2
    if min(args.turn, args.initial_delay, args.late, args.fleet_limit) < 0:
        logging.error("Enter nonnegative minutes and fleet limit")
        return 2
    try:
        save_report(args, evaluate(args))
    except (OSError, ValueError, OverflowError, TypeError, csv.Error) as exc:
        logging.error("Schedule comparison failed: %s", exc)
        return 1
    logging.info("Completed schedule comparison in %s", args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
