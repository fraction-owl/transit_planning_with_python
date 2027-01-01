"""Prepare optional aggregate reports for one monthly planning run.

Run through run_planning_tools.py. Only the converter reads workbooks.
The adapter joins prepared summaries to the current GTFS and calls the
existing load monitor in this child process. No dated TIDES rows are created.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import sys
from collections import Counter, defaultdict
from datetime import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pandas as pd

import run_planning_tools as runner
from scripts.conversion_tools import prepare_ridecheck as converter
from scripts.ridership_tools import load_factor_monitor as monitor

Row = dict[str, Any]


def read(folder: Path, name: str) -> list[Row]:
    """Read current-run converter outputs as text, retaining leading zeros."""
    path = folder / f"{name}.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def match_routes(rows: list[Row], cfg: Row) -> dict[tuple[str, str], str]:
    """Apply the agency's route key without guessing at ambiguous names or aliases."""
    routes = runner.feed_routes(Path(cfg["gtfs"]))
    matches = {}
    for row in rows:
        label = row["route"]
        keys = runner.route_matches(label, routes, cfg["route_key"])
        rid = next(iter(keys)) if len(keys) == 1 else ""
        row["route_id"] = rid
        row["match"] = "matched" if rid else "ambiguous" if keys else "unmatched"
        if rid in cfg["excluded"]:
            row["match"] = "excluded"
    counts = Counter((r["route_id"], r["day_type"]) for r in rows)
    for row in rows:
        rid = row["route_id"]
        if rid and counts[rid, row["day_type"]] > 1:
            row["match"] = "multiple labels"
        if row["match"] == "matched":
            matches[row["day_type"], row["route"]] = rid
    return matches


def load_checks(folder: Path, cfg: Row, matches: dict, log: str) -> Counter:
    """Reuse the established unrounded load limits, including UNKNOWN for blanks."""
    counts: Counter = Counter()
    if not any(folder.glob("loads_*.csv")):
        return counts
    if cfg["load_issue"]:
        logging.warning("Load checks withheld: %s", cfg["load_issue"])
        return counts
    # The monitor runs in this dedicated worker, as it does for the max_load job.
    vars(monitor).update(
        EXPRESS_ROUTES_FILE="",
        LOWER_LIMIT_ROUTES=cfg["express"],
        LOWER_LOAD_FACTOR_LIMIT=float(cfg["express_load_factor_limit"]),
        HIGHER_LOAD_FACTOR_LIMIT=float(cfg["local_load_factor_limit"]),
    )
    details = []
    for day in converter.DAYS.values():
        for row in read(folder, f"loads_{day}"):
            rid = matches.get((day, row["route"]))
            if rid:
                details.append(dict(**row, route_id=rid))
    if not details:
        return counts
    frame = pd.DataFrame(details)
    # Route IDs and the express list have already been resolved with the same key.
    frame["ROUTE_NAME"] = frame["route_id"]
    frame["TRIP_START_TIME"] = frame["start_time"].map(time.fromisoformat)
    frame["MAX_LOAD"] = frame["mean_peak"]
    checked = monitor.process_data(frame, int(cfg["bus_seats"]), [], [], 3)
    records: list[Row] = []
    for row in checked.to_dict("records"):
        # Keep normalized columns. Drop the three duplicate inputs from the monitor.
        records.append(
            {
                str(k): v if pd.notna(v) else None
                for k, v in row.items()
                if k not in {"ROUTE_NAME", "TRIP_START_TIME", "MAX_LOAD"}
            }
        )
        key = (row["day_type"], row["route_id"])
        counts[key] += int(row["LOAD_FACTOR_VIOLATION"] == "TRUE")
    converter.write_table(folder, "load_checks", records, log)
    return counts


def by_hour(folder: Path, matches: dict, log: str) -> None:
    """Group reported trips by start hour, without expanding observation counts."""
    hours = []
    for day in converter.DAYS.values():
        buckets: dict[tuple, list[Row]] = defaultdict(list)
        for row in read(folder, f"trips_{day}"):
            rid = matches.get((day, row["route"]))
            if rid:
                buckets[rid, row["direction"], row["start_time"][:2]].append(row)
        for (rid, direction, hour), group in sorted(buckets.items()):
            info = {
                key: group[0][key]
                for key in ("label", "period_type", "start_date", "end_date", "units", "route")
            }
            summary = dict(
                **info,
                route_id=rid,
                day_type=day,
                direction=direction,
                start_hour=hour,
                reported_trips=len(group),
            )
            for field in ("boardings", "alightings"):
                values = [r[field] for r in group]
                summary[field] = (
                    math.fsum(map(float, values))
                    if all(values) and info["units"] != "unconfirmed"
                    else None
                )
            hours.append(summary)
    converter.write_table(folder, "trips_by_hour", hours, log)


def daily_stops(folder: Path, cfg: Row, rows: list[Row], matches: dict, log: str) -> int:
    """Write one explicitly scoped amenity input, preserving incomplete stop totals."""
    key, metric = cfg["stop_key"], cfg["metric"]
    day = metric.split("_")[1]
    ids = Counter(r[key] for r in runner.rows(Path(cfg["gtfs"]), "stops.txt", key))
    values: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        if row["day_type"] != day or row["source"] not in {"route_stop", "stop_usage"}:
            continue
        if (day, row["route"]) not in matches:
            if row["match"] != "excluded":
                raise ValueError(f"Unresolved {day} route {row['route']!r}. See route_matches.csv.")
            continue
        if ids[row["stop"]] != 1:
            raise ValueError(f"Check {key} for stop {row['stop']!r} in stops_by_route_day.csv.")
        values[row["stop"]].append(row["boardings"])
    data = [
        {key: stop, metric: math.fsum(map(float, counts))}
        for stop, counts in sorted(values.items())
        if all(counts)
    ]
    if len(values) > len(data):
        logging.warning(
            "%s stops with incomplete boardings omitted. See stops_by_route_day.csv.",
            len(values) - len(data),
        )
    if not data:
        raise ValueError(f"No complete {day} stop counts for {metric}. See inventory.csv.")
    converter.write_table(folder, "stop_ridership", data, log)
    return len(data)


def process(cfg: Row, folder: Path, validate: bool) -> int:
    """Check all files, separate unavailable inputs and summarize usable day types."""
    options = converter.build_arg_parser().parse_args(
        [*cfg["options"], "--output-dir", str(folder)]
    )
    inventory = converter.prepare(options)
    log = (folder / "inventory_runlog.txt").read_text(encoding="utf-8") + f"\n{__file__}\n{cfg}\n"
    if validate:
        converter.write_table(Path.cwd(), "inventory", inventory, log)
    good = sum(r["status"] == "ok" for r in inventory)
    bad = sum(r["status"] == "blocked" for r in inventory)
    routes = read(folder, "routes_by_day")
    if not routes:
        raise ValueError(
            "No usable exports. Check ridecheck/inventory.csv and ridecheck/console.log."
        )
    matches = match_routes(routes, cfg)
    by_key = {(r["day_type"], r["route"]): r for r in routes}
    unresolved = sum(r["match"] not in {"matched", "excluded"} for r in routes)
    if unresolved:
        logging.warning("%d unresolved route/day labels. See route_matches.csv.", unresolved)
    if validate:
        mapping = [{k: r[k] for k in ("day_type", "route", "route_id", "match")} for r in routes]
        converter.write_table(Path.cwd(), "route_matches", mapping, log)
    stops = read(folder, "stops_by_route_day")
    for stop in stops:
        route = by_key[stop["day_type"], stop["route"]]
        stop["match"] = route["match"]
    by_hour(folder, matches, log)
    try:
        counts = load_checks(folder, cfg, matches, log)
    except ValueError as exc:
        logging.warning("Load checks withheld. %s", exc)
        counts = Counter()
    for row in routes:
        key = (row["day_type"], row["route_id"])
        row["above_limit"] = (
            counts[key] if key in counts and row["measured_loads"] not in {"", "0"} else None
        )
    converter.write_table(folder, "route_matches", routes, log)
    if cfg["metric"]:
        try:
            n = daily_stops(folder, cfg, stops, matches, log)
            logging.info("Prepared %s complete stops for %s.", n, cfg["metric"])
        except ValueError as exc:
            logging.warning("Stop checks withheld. %s", exc)
            (Path.cwd() / "stop_issue.txt").write_text(str(exc), encoding="utf-8")
    scope = (
        f"{options.start_date} to {options.end_date}" if options.start_date else "dates unconfirmed"
    )
    logging.info(
        "%s %s, %s, %s. %d files read, %d blocked, %d unresolved route/day labels. "
        "See ridecheck/inventory.csv and ridecheck/route_matches.csv.",
        options.period_type,
        Path(options.input_folder).name,
        scope,
        options.units,
        good,
        bad,
        unresolved,
    )
    return 3 if bad else 0


def main() -> int:
    """Run in the job folder and retain only diagnostics during validation."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    try:
        cfg = json.loads(sys.argv[1])
        if "--check-only" in sys.argv:
            with TemporaryDirectory() as tmp:
                return process(cfg, Path(tmp), True)
        return process(cfg, Path.cwd(), False)
    except runner.ERRORS as exc:
        logging.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
