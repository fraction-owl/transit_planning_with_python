"""Build one route roster after the monthly planning jobs have finished.

Inputs
------
The runner supplies the original GTFS, calendar settings and optional TODS.
Only successful reports in the current run contribute observed or GIS measures.

Outputs
-------
A route_profile.xlsx workbook, matching CSVs and run logs. Schedule coverage
describes the full period, even when performance measures cover weekdays only.

Typical usage
-------------
Run python run_planning_tools.py --only route_profile for schedules alone,
or add route_profile to include alongside the other monthly jobs.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import logging
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pandas as pd

if __package__:
    from . import headway_span_exporter as headways
    from . import scheduled_service_hours as hours
else:
    import headway_span_exporter as headways
    import scheduled_service_hours as hours

# CONFIGURATION
# === BEGIN CONFIG ===
# Supplied by the monthly runner. Leave blank for a safe configuration check.
RUN_SETTINGS_JSON = ""
OUTPUT_FILENAME = "route_profile.xlsx"
REQUIRE_RUN_LOG = True
# === END CONFIG ===

DAY_TYPES = {"Weekday": range(5), "Saturday": [5], "Sunday": [6]}
WEEK = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
Record = dict[str, Any]


def year_bounds(day: dt.date, month: int) -> tuple[dt.date, dt.date]:
    """Return the entire fiscal year containing the first reporting day."""
    year = day.year - int(day.month < month)
    return dt.date(year, month, 1), dt.date(year + 1, month, 1) - dt.timedelta(days=1)


def parse_day(value: str) -> dt.date:
    """Parse a runner date without relying on the host clock."""
    return dt.datetime.strptime(value, "%Y%m%d").date()


def periods(path: Path) -> dict[str, set[int]]:
    """Read the runner's validated intervals, including midnight crossings."""
    result = {}

    def minute(value: str) -> int:
        h, m = value.strip().split(":")
        return int(h) * 60 + int(m)

    for line in path.read_text(encoding="utf-8-sig").splitlines():
        rule = line.split("#")[0].strip()
        if rule:
            name, times = rule.split("=", 1)
            a, b = map(minute, times.split("-"))
            result[name.strip()] = {i % 1440 for i in range(a, b + 1440 if b < a else b)}
    return result


def optional(
    run: Path,
    statuses: dict[str, str],
    rel: str,
    notes: dict[str, str],
    label: str,
    weekday: bool = True,
) -> dict[str, Record]:
    """Validate the join grain before accepting an optional report."""
    job = rel.split("/")[0]
    status = statuses.get(job, "Not selected")
    if status != "SUCCESS":
        notes[label] = "No report in this run." if status == "Not selected" else status
        return {}
    data: dict[str, Record] = {}
    try:
        with (run / rel).open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if weekday and row["day_type"].strip().lower() != "weekday":
                    continue
                key = row["route_id"]
                if not key or key in data:
                    raise ValueError(f"Missing or duplicate route ID {key!r}")
                data[key] = row
    except (KeyError, ValueError, OSError, csv.Error) as exc:
        logging.warning("Omitting %s from route profile: %s", label, exc)
        notes[label] = "Unavailable. Check the job log and route IDs."
        return {}
    notes[label] = f"{len(data)} source routes in {rel}"
    return data


def number(row: dict[Any, Any], key: str) -> float | None:
    """Retain numeric zero. Never convert missing values to zero."""
    raw = row.get(key)
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logging.warning("Missing or invalid %s for %s", key, row.get("route_id"))
        return None
    return value if math.isfinite(value) else None


def monthly_tables(run: Path, statuses: dict[str, str], notes: dict[str, str]) -> tuple[dict, dict]:
    """Include only the current run's network result and validated NTD day rows."""
    tables: dict[str, list[Record]] = {}
    weekday: dict[str, Record] = {}
    if statuses.get("coverage") == "SUCCESS":
        source = run / "coverage" / "coverage_summary.csv"
        try:
            with source.open(encoding="utf-8-sig", newline="") as f:
                (row,) = csv.DictReader(f)
            tables["Network"] = [
                {
                    "Start": row["period_start"],
                    "End": row["period_end"],
                    "Passenger stops": number(row, "stop_count"),
                    "Radius mi": number(row, "buffer_miles"),
                    "Residents served": number(row, "residents"),
                    "Population coverage": row["status"].replace("_", " ").capitalize(),
                    "Jobs served": number(row, "jobs"),
                    "Jobs coverage": row.get("jobs_status"),
                    "Jobs geography": row.get("jobs_geography"),
                    "Jobs year": row.get("jobs_year"),
                    "Jobs source": row.get("jobs_source"),
                    "Minority residents": number(row, "minority_residents"),
                    "Households": number(row, "households"),
                    "Low-income households": number(row, "low_income_households"),
                    "Income definition": row.get("income_definition"),
                    "Service IDs": row.get("service_ids"),
                }
            ]
        except (OSError, KeyError, ValueError, csv.Error) as exc:
            logging.warning("Omitting %s. %s", source, exc)
            notes["Network"] = "Check coverage/coverage_summary.csv."
    if statuses.get("ntd") != "SUCCESS":
        notes["NTD"] = statuses.get("ntd", "Not selected")
        return tables, weekday
    source = run / "ntd" / "ntd_by_day.csv"
    try:
        detail = []
        numeric = {
            "Days",
            "Boardings",
            "Revenue h",
            "Actual trips",
            "Scheduled trips",
            "Revenue mi",
            "Passenger mi",
            "Avg trip length mi",
            "Avg onboard load",
            "Included routes",
            "Feed passenger routes",
            "Included groups",
            "Omitted groups",
            "Daily boardings",
            "PPH",
            "PPT actual",
            "PPT scheduled",
            "PPM",
        }
        with source.open(encoding="utf-8-sig", newline="") as f:
            for item in csv.DictReader(f):
                typed = {k: number(item, k) if k in numeric else v for k, v in item.items()}
                detail.append(typed)
                if item["Match"] == "Passenger" and item["Day"] == "Weekday":
                    key = item["Route ID"]
                    if not key or key in weekday:
                        raise ValueError(f"Missing or duplicate weekday route ID {key!r}")
                    weekday[key] = typed
        if detail:
            tables["NTD by day"] = detail
        notes["NTD"] = (
            "Matched passenger weekdays from ntd/ntd_by_day.csv. PPT uses actual "
            "trips. Review other days, unmatched rows and flags on NTD by day."
        )
    except (OSError, KeyError, ValueError, csv.Error) as exc:
        logging.warning("Omitting %s. %s", source, exc)
        notes["NTD"] = "Check ntd/ntd_by_day.csv."
        return tables, {}
    notes["NTD distance"] = (
        "Trip length is miles per boarding. Average load is passenger miles per vehicle "
        "revenue mile. PPM counts boardings per vehicle revenue mile."
    )
    source = run / "ntd" / "ntd_totals.csv"
    if source.is_file():
        try:
            with source.open(encoding="utf-8-sig", newline="") as f:
                totals = [
                    {k: number(row, k) if k in numeric else v for k, v in row.items()}
                    for row in csv.DictReader(f)
                ]
            if totals:
                tables["NTD totals"] = totals
                notes["NTD totals"] = (
                    "Ratios of sums for reported passenger matches only. Check omissions "
                    "and missing inputs. Feed passenger routes includes inactive routes."
                )
        except (OSError, ValueError, csv.Error) as exc:
            logging.warning("Omitting %s. %s", source, exc)
            notes["NTD totals"] = "Check ntd/ntd_totals.csv."
    return tables, weekday


def annual(
    schedule: hours.Schedule, cfg: Record, bounds: tuple[dt.date, dt.date], notes: dict[str, str]
) -> dict[str, Record]:
    """Allocate trip and gap seconds in each distinct service set, then weight by date."""
    start, end = bounds
    first, last = map(parse_day, cfg["span"])
    notes["Annual period"] = f"{start} through {end}. Current schedule and published exceptions."
    if first > start or last < end:
        notes["Annual hours"] = "Withheld. The feed covers only part of this year."
        return {}
    excluded = set(cfg["excluded"])
    operating = set(cfg["operating"]) & set(cfg["internal"])
    legs = schedule.movements
    keep = ~legs.route_id.isin(excluded - operating)
    removed = set(legs[~keep].block_id) - {""}
    legs = legs[keep].copy()
    if removed.intersection(legs.block_id):
        notes["Annual hours"] = "Withheld. Excluded and retained work share vehicle blocks."
        return {}
    by_day: dict[dt.date, list[str]] = defaultdict(list)
    for service, dates in schedule.active_dates.items():
        for day in dates:
            if start <= day <= end:
                by_day[day].append(service)
    weights = Counter(tuple(sorted(s)) for s in by_day.values())
    expanded = hours.expand_by_service_set(legs, list(weights))
    if expanded.empty:
        notes["Annual hours"] = "No scheduled movements in this year."
        return {}
    if operating:
        hours.classify_operating_work(expanded, sorted(operating))
    table = hours.movement_table(expanded, schedule.stop_places)
    totals: dict[str, Counter] = defaultdict(Counter)
    complete = cfg["confirmed"] and schedule.tods_supplied
    counts = {"|".join(s): n for s, n in weights.items()}
    if len(counts) != len(weights):
        raise ValueError("Ambiguous service set identifiers.")
    for (services, _), group in table.groupby(["service_set", "block_key"], sort=False):
        days = counts[str(services)]
        rows: list[Any] = list(group.itertuples())
        if not any(r.tods_trip_type for r in rows):
            complete = False
        # Assign pull-outs to the next service, pull-ins and inter-trip moves
        # to the preceding service. Never split a shared block across every route.
        next_route = None
        following = {}
        for r in reversed(rows):
            if r.category == "revenue" or r.route_id in operating:
                next_route = r.route_id
            following[r.trip_id] = next_route
        prior = None
        last_end = None
        previous_owner = None
        for r in rows:
            if r.category == "revenue" or r.route_id in operating:
                prior = r.route_id
            owner = (
                following[r.trip_id] if r.category == "pull_out" else prior or following[r.trip_id]
            )
            if not owner:
                complete = False
                continue
            bucket = totals[str(owner)]
            duration = int(r.end) - int(r.start)
            if duration < 0:
                raise ValueError(f"Negative trip duration for {r.trip_id}")
            bucket["trip" if r.category == "revenue" else "movement"] += duration * days
            # A gap closes the previous trip. At an interline the arriving and
            # departing routes differ, even if the vehicle stays in the same bay.
            if last_end is not None and previous_owner is not None:
                gap_bucket = totals[previous_owner]
                gap = r.start - last_end
                if gap < 0:
                    complete = False
                    gap_bucket["overlaps"] += days
                elif gap:
                    gap_bucket["layover" if r.stays_put else "unresolved"] += gap * days
                    if not r.stays_put:
                        complete = False
            last_end = r.end
            previous_owner = str(owner)
    notes["Revenue hours"] = "Passenger trip time" + (
        " plus same-place layovers." if cfg["layover"] else " only."
    )
    notes["Block assignment"] = (
        "Layovers and deadheads follow the prior route. Pull-outs use the next route."
    )
    notes["Non-revenue hours"] = (
        "Complete movement data."
        if complete
        else "Withheld pending complete movements. Recorded trips appear separately."
    )
    notes["Unresolved gaps"] = (
        "Time between different stops without a recorded movement. Excluded from revenue."
    )
    result = {}
    for key, v in totals.items():
        include = cfg["layover"] and key not in operating
        result[key] = {
            "Revenue h": (v["trip"] + (v["layover"] if include else 0)) / 3600,
            "Non-revenue h": (v["movement"] + (0 if include else v["layover"])) / 3600
            if complete
            else None,
            "Revenue trip h": v["trip"] / 3600,
            "Layover h": v["layover"] / 3600,
            "Recorded non-revenue trip h": v["movement"] / 3600
            if v["movement"] or complete or key in operating
            else None,
            "Unresolved gap h": v["unresolved"] / 3600,
            "Overlaps": v["overlaps"],
        }
    return result


def holiday_summary(
    counts: Counter, active: dict[str, set[dt.date]], holidays: set[dt.date]
) -> dict[str, Counter]:
    """Count each scheduled trip on each listed date, including schedule replacements."""
    result: dict[str, Counter] = defaultdict(Counter)
    for (route, service), n in counts.items():
        for date in holidays & active[service]:
            result[route][date] += n
    return result


def typical(
    legs: pd.DataFrame,
    active: dict[str, set[dt.date]],
    holidays: set[dt.date],
    intervals: dict[str, set[int]],
    notes: dict[str, str],
    breakdown: list[Record],
    snapshots: list[Record] | None = None,
) -> dict[str, dict[str, Record]]:
    """Pick one real schedule for each day type, then reuse the runner's headway method."""
    results: dict[str, dict[str, Record]] = {}
    planned = {r["day_type"]: r["representative_date"] for r in snapshots or []}
    for label, weekdays in DAY_TYPES.items():
        chosen = planned.get(label.lower())
        if chosen == "" or not any(
            d.weekday() in weekdays and d not in holidays for days in active.values() for d in days
        ):
            notes[label] = "No eligible date."
            continue
        day, services = headways.representative_service_date(
            active,
            label.lower(),
            exclude_dates=holidays,
            override_date=dt.date.fromisoformat(chosen) if chosen else None,
        )
        notes[label] = f"{day} with service IDs {', '.join(sorted(services))}"
        selected = legs[legs.service_id.isin(services)].copy()
        selected["departure_min"] = selected.start / 60
        stats = headways.compute_headway_span(selected).set_index("route_id").to_dict("index")
        out = {}
        for route, group in selected.groupby("route_id"):
            gaps = stats[route]
            times = set((group.start // 60) % 1440)
            out[str(route)] = {
                "Representative date": day.isoformat(),
                "Service IDs": "; ".join(sorted(services)),
                "Trips": len(group),
                "First departure": int(group.start.min()) / 86400,
                "Last departure": int(group.start.max()) / 86400,
                "Span h": float(gaps["span_hrs"]),
                "Headway min": number(gaps, "avg_headway_min"),
                "Scheduled median min": float((group.end - group.start).median() / 60),
                "Departure periods": ", ".join(
                    name for name, minutes in intervals.items() if times & minutes
                ),
            }
        by_minute = {m: name for name, minutes in intervals.items() for m in minutes}
        selected["period"] = ((selected.start // 60) % 1440).map(by_minute)
        # Separate the pre-dawn and late-night instances of a wrapping period.
        starts = {
            name: next((m for m in minutes if (m - 1) % 1440 not in minutes), 0)
            for name, minutes in intervals.items()
        }
        selected["cycle"] = ((selected.start // 60) - selected.period.map(starts)) // 1440
        for keys, group in selected.sort_values("start").groupby(
            ["route_id", "direction_id", "period", "cycle"], sort=False
        ):
            route, direction, period, _ = tuple(keys)
            times_sec = group.start
            breakdown.append(
                {
                    "Route ID": str(route),
                    "Day type": label,
                    "Direction": str(direction),
                    "Period": str(period),
                    "Trips": len(group),
                    "First departure": int(times_sec.min()) / 86400,
                    "Last departure": int(times_sec.max()) / 86400,
                    "Headway min": float(times_sec.diff().mean() / 60) if len(group) > 1 else None,
                    "Scheduled median min": float((group.end - group.start).median() / 60),
                }
            )
        results[label] = out
    return results


def aggregate_ridership(run: Path, notes: dict[str, str], status: str) -> list[Record]:
    """Keep aggregate scopes off the monthly TIDES and NTD columns."""
    ref = "ridecheck/route_matches.csv"
    if status not in {"SUCCESS", "PARTIAL"}:
        notes["Ridecheck"] = f"{status}. See run_summary.csv."
        return []
    records = []
    try:
        with (run / ref).open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row["match"] != "matched":
                    continue
                records.append(
                    {
                        "Route": row["route"],
                        "Route ID": row["route_id"],
                        "Day type": row["day_type"],
                        "Scope": row["period_type"],
                        "Label": row["label"],
                        "Start": row["start_date"] or "Unconfirmed",
                        "End": row["end_date"] or "Unconfirmed",
                        "Units": row["units"],
                        "Source": row["source"],
                        "Boardings": number(row, "boardings"),
                        "Alightings": number(row, "alightings"),
                        "Stop comparison": row["comparison"],
                        "Trip report boardings": number(row, "trips_boardings"),
                        "Reported trips": number(row, "reported_trips"),
                        "Load rows": number(row, "load_rows"),
                        "Measured loads": number(row, "measured_loads"),
                        "Above limit": number(row, "above_limit"),
                        "Highest mean peak": number(row, "highest_mean_peak"),
                        "Highest observation": number(row, "highest_observation"),
                    }
                )
    except (OSError, csv.Error, KeyError) as exc:
        logging.warning("Omitting aggregate ridership from profile: %s", exc)
        notes["Ridecheck"] = f"Unavailable. Check {ref}."
        return []
    notes["Ridecheck"] = (
        f"{status}. {len(records)} matches. Review {ref} and ridecheck/inventory.csv. "
        "Dates and units apply to these exports only. Compare sources without adding them."
    )
    notes["Ridecheck loads"] = (
        "Above limit counts measured trip means exceeding the seat limit. "
        "The highest single observation is separate. See ridecheck/load_checks.csv when available."
    )
    return records


def build(cfg: Record) -> dict[str, list[Record]]:
    """Join all optional results onto GTFS routes without changing the roster."""
    folder = Path(cfg["output"])
    run = folder.parent
    with (run / cfg["summary"]).open(encoding="utf-8-sig") as f:
        statuses = {r["job"]: r["status"] for r in csv.DictReader(f)}
    feed = Path(cfg["gtfs"])
    source = hours.load_tables(
        feed, ("routes.txt", "trips.txt", "calendar.txt", "calendar_dates.txt")
    )
    routes = source["routes"]
    if not routes.route_id.is_unique or routes.route_id.eq("").any():
        raise ValueError("Missing or duplicate GTFS route IDs.")
    start, end = map(parse_day, cfg["period"])
    notes = {
        "Agency": cfg["agency"],
        "Reporting period": f"{start} through {end}",
        "Route list": "All GTFS route IDs. Excluded routes retain their own scheduled trips.",
        "Blank cells": "No matching result, unavailable evidence or an inapplicable measure.",
        "Typical service": "Most common schedule by day type, excluding listed holidays.",
        "Service days": "Days with trips in the period, including calendar exceptions.",
        "Span and headway": "Departure span. Mean of directional headways includes breaks.",
        "Times": "Service-day clock. Times after midnight can exceed 24 hours.",
        "Observed measures": "Weekday boardings per observed day, OTP per visit and trip runtime.",
    }
    scope_file = run / "run_scope.csv"
    if scope_file.exists():
        with scope_file.open(encoding="utf-8-sig", newline="") as f:
            for item in csv.DictReader(f):
                if item["status"] != "SUCCESS":
                    continue
                if item["scope"] == "observations" or item["job"] in {
                    "max_load",
                    "ntd",
                    "coverage",
                }:
                    window = (
                        f"{item['start']} through {item['end']}" if item["start"] else "Unconfirmed"
                    )
                    notes[item["job"] + " scope"] = f"{window}. {item['detail']}".strip()
                if item["job"] == "headways" and item["representative_date"]:
                    notes["Headway export date"] = item["representative_date"]
    schedule = hours.load_schedule(feed, None)
    trips = source["trips"]
    dirs = trips.set_index("trip_id")["direction_id"] if "direction_id" in trips else {}
    legs = schedule.movements.copy()
    legs["direction_id"] = legs.trip_id.map(dirs).fillna("")
    if (legs.end < legs.start).any():
        raise ValueError("Scheduled trips have negative runtimes. Use GTFS 24+ hour times.")
    if set(legs.route_id) - set(routes.route_id):
        raise ValueError("Unknown route in trips.txt")
    services = set(legs.service_id)
    active = {
        s: {d for d in days if start <= d <= end}
        for s, days in schedule.active_dates.items()
        if s in services
    }
    if set(legs.service_id) - set(active):
        raise ValueError("Missing calendar for an active service ID.")
    intervals = periods(run / "settings" / "time_periods.txt")
    breakdown: list[Record] = []
    holidays = {dt.date.fromisoformat(day) for day in cfg["holidays"]}
    holidays = {day for day in holidays if start <= day <= end}
    notes["Holiday trips"] = (
        "Scheduled trips across listed holidays. Zero means no service. Included in period trips."
        if holidays
        else "No dates in holidays.txt for this period. Holiday fields are blank."
    )
    for day in sorted(holidays):
        ids = sorted(sid for sid, dates in active.items() if day in dates)
        notes[f"Holiday {day}"] = "GTFS service IDs " + ", ".join(ids) if ids else "No service"
    typical_days = typical(
        legs,
        active,
        holidays,
        intervals,
        notes,
        breakdown,
        cfg.get("snapshots"),
    )
    export_day = notes.get("Headway export date")
    if export_day and not notes.get("Weekday", "").startswith(export_day):
        notes["Snapshot review"] = "Weekday dates differ. Check holiday rules in run_scope.csv."
    for rule in (
        (run / "settings" / "time_periods.txt").read_text(encoding="utf-8-sig").splitlines()
    ):
        name, sep, times = rule.split("#")[0].partition("=")
        if sep:
            notes[f"Departures, {name.strip()}"] = times.strip()
    day_counts = Counter(zip(legs.route_id, legs.service_id))
    by_holiday = holiday_summary(day_counts, active, holidays)
    days: dict[str, set[dt.date]] = defaultdict(set)
    trips_per_route: Counter = Counter()
    for (rid, sid), n in day_counts.items():
        days[rid].update(active[sid])
        trips_per_route[rid] += int(n) * len(active[sid])
    bounds = year_bounds(start, cfg["fiscal_month"])
    try:
        work = hours.load_schedule(feed, Path(cfg["tods"])) if cfg["tods"] else schedule
        yearly = annual(work, cfg, bounds, notes)
    except (ValueError, OSError, KeyError) as exc:
        logging.warning("Annual hours withheld: %s", exc)
        notes["Annual hours"] = "Withheld. Review the schedule and TODS inputs in the log."
        yearly = {}
    otp = optional(run, statuses, "otp/otp/otp_by_route.csv", notes, "On-time performance")
    runtime = optional(
        run, statuses, "otp/trip_runtime/trip_runtime_by_route.csv", notes, "Observed runtime"
    )
    riders = optional(
        run, statuses, "ridership/ridership/ridership_by_route.csv", notes, "Weekday boardings"
    )
    readiness = optional(
        run, statuses, "tides_qaqc/analysis_readiness.csv", notes, "TIDES checks", False
    )
    notes["Record coverage"] = (
        "Recorded / scheduled trips across the full period, all day types. "
        "Missing records do not establish cancellations."
    )
    notes["QA status"] = (
        "Period checks from TIDES. Unchecked means no matching QA result. "
        "REVIEW indicates limited or suspect data."
    )
    vi = optional(run, statuses, "title_vi/minority_routes.csv", notes, "Title VI", False)
    extra, ntd = monthly_tables(run, statuses, notes)
    if "ridecheck" in statuses:
        aggregates = aggregate_ridership(run, notes, statuses["ridecheck"])
        if aggregates:
            extra["Ridecheck"] = aggregates
    pop = optional(run, statuses, "coverage/route_coverage.csv", notes, "Route coverage", False)
    notes["Jobs served"] = (
        "Area-weighted workplace jobs within stop buffers. "
        "See Network for year and source. Partial job counts are withheld. "
        "Check coverage/route_coverage.csv for mapped shares."
    )
    notes["Weekday boardings"] = "TIDES observations only. NTD averages are shown separately."
    notes["Population basis"] = (
        f"{cfg['radius']} mi from stops. Service IDs {cfg['services'] or 'active in period'}. "
        "Routes overlap. Use Network for unduplicated totals."
    )
    notes["Minority route"] = (
        "Y or N from the monitoring classification. Blank if excluded or unclassified."
    )
    notes["Internal routes"] = (
        "Excluded GTFS hours cover listed trips only. Operation is unverified."
    )
    if pop and (run / "coverage/route_area_audit.csv").is_file():
        notes["ArcGIS area check"] = (
            "Saved planar areas. Review means the route counts were withheld. "
            "See coverage/route_area_audit.csv for the affected route IDs."
        )
    if pop:
        notes["Planning geography"] = cfg.get("planning_source", "Prepared Census layer")
    if vi:
        notes["Monitoring geography"] = next(iter(vi.values())).get("census_vintage", "")
        notes["Reference area"] = cfg.get("reference", "")
    notes["Annual source"] = "GTFS plus TODS movements" if cfg["tods"] else "GTFS only"
    notes["Recorded movements"] = (
        "A blank means no verified amount. Listed movements can be incomplete."
    )
    notes["Headways by period"] = (
        "Average departure gap within a period and direction. Single departures have no gap."
    )
    year_days = {
        sid: sum(bounds[0] <= d <= bounds[1] for d in dates)
        for sid, dates in schedule.active_dates.items()
    }
    excluded_hours = ((legs.end - legs.start) * legs.service_id.map(year_days)).groupby(
        legs.route_id
    ).sum() / 3600
    roster = []
    detail = []
    annual_rows = []
    quality = []
    internal = set(cfg["internal"])
    for r in routes.to_dict("records"):
        key = r["route_id"]
        excluded = key in cfg["excluded"]
        name = r.get("route_short_name") or key
        ident = {"Route": name, "Route ID": key}
        category = (
            "Non-revenue" if key in internal else "Excluded event" if excluded else "Passenger"
        )
        w = typical_days.get("Weekday", {}).get(key, {})
        year = yearly.get(key, {})
        score, obs, board, census, title = (
            {} if excluded else src.get(key, {}) for src in (otp, runtime, riders, pop, vi)
        )
        productivity = {} if excluded else ntd.get(key, {})
        qa = {} if excluded else readiness.get(key, {})
        coverage_pct = number(qa, "coverage_pct")
        fallback = None if excluded or not (score or obs or board or qa) else "Unchecked"
        checks = {
            **ident,
            "Period scheduled": number(qa, "scheduled"),
            "Period recorded": number(qa, "recorded"),
            "Record coverage": coverage_pct / 100 if coverage_pct is not None else None,
            "Schedule QA": qa.get("schedule_status") or fallback,
            "OTP QA": qa.get("otp") or fallback,
            "Runtime QA": qa.get("trip_runtime") or fallback,
            "Ridership QA": qa.get("ridership") or fallback,
            "Notes": qa.get("notes"),
        }
        quality.append(checks)
        count = number(score, "evaluated")
        on = number(score, "on_time")
        classification = {"true": "Y", "false": "N"}.get(title.get("is_minority_route", "").lower())
        record = {
            **ident,
            "Name": r.get("route_long_name", ""),
            "Type": category,
            "Weekday trips": w.get("Trips", 0) if "Weekday" in typical_days else None,
            "Saturday trips": typical_days.get("Saturday", {}).get(key, {}).get("Trips", 0)
            if "Saturday" in typical_days
            else None,
            "Sunday trips": typical_days.get("Sunday", {}).get(key, {}).get("Trips", 0)
            if "Sunday" in typical_days
            else None,
            "Weekday headway min": w.get("Headway min"),
            "Weekday span h": w.get("Span h"),
            "Scheduled median min": w.get("Scheduled median min"),
            "Residents served": number(census, "residents"),
            "Population coverage": census.get("status"),
            "Jobs served": number(census, "jobs"),
            "Minority route": classification,
            "Record coverage": checks["Record coverage"],
            "Weekday boardings": number(board, "avg_daily_boardings"),
            "Ridership QA": checks["Ridership QA"],
            "OTP": on / count if count and on is not None else None,
            "OTP QA": checks["OTP QA"],
            "Runtime QA": checks["Runtime QA"],
            "Actual median min": number(obs, "actual_median_min"),
            "Actual P85 min": number(obs, "actual_p85_min"),
            "Service days": ", ".join(WEEK[i] for i in sorted({d.weekday() for d in days[key]}))
            or "No trips",
            "Holidays served": (", ".join(str(d) for d in sorted(by_holiday[key])) or "None")
            if holidays
            else None,
            "Holiday trips": sum(by_holiday[key].values()) if holidays else None,
            "Days in service": len(days[key]),
            "Period trips": trips_per_route[key],
            "Weekday departure periods": w.get("Departure periods"),
            "Annual revenue h": year.get("Revenue h"),
            "Annual non-revenue h": year.get("Non-revenue h"),
            "Boarding days": number(board, "days_observed"),
            "OTP visits": count,
            "Runtime trips": number(obs, "n_obs"),
            "NTD avg weekday boardings": number(productivity, "Daily boardings"),
            "NTD weekday PPH": number(productivity, "PPH"),
            "NTD weekday PPT actual": number(productivity, "PPT actual"),
            "NTD weekday PPM": number(productivity, "PPM"),
            "NTD weekday avg trip length mi": number(productivity, "Avg trip length mi"),
            "NTD weekday avg onboard load": number(productivity, "Avg onboard load"),
        }
        roster.append(record)
        for label, by_route in typical_days.items():
            if key in by_route:
                detail.append({**ident, "Day type": label, **by_route[key]})
        annual_rows.append(
            {
                **ident,
                "Type": category,
                **year,
                "Excluded GTFS trip h": float(excluded_hours.get(key, 0))
                if excluded and not year and yearly
                else None,
            }
        )
    lookup = {row["Route ID"]: row["Route"] for row in roster}
    order = {rid: i for i, rid in enumerate(lookup)}
    breakdown.sort(
        key=lambda record: (
            order[record["Route ID"]],
            list(DAY_TYPES).index(record["Day type"]),
            record["Direction"],
            record["First departure"],
        )
    )
    return {
        "Routes": roster,
        "Typical service": detail,
        "By period": [{"Route": lookup[r["Route ID"]], **r} for r in breakdown],
        "Annual hours": annual_rows,
        "Data quality": quality,
        **extra,
        "Sources": [{"Measure": k, "Source or definition": v} for k, v in notes.items()],
    }


def export(tables: dict[str, list[Record]], folder: Path) -> None:
    """Write Excel with the scheduled-hours exporter and preserve machine-readable CSVs."""
    book = hours.Workbook()
    book.remove(book.active)
    for name, rows in tables.items():
        headers = list(dict.fromkeys(key for row in rows for key in row)) or ["Route", "Route ID"]
        values = [[row.get(col) for col in headers] for row in rows]
        with (folder / (name.lower().replace(" ", "_") + ".csv")).open(
            "w", encoding="utf-8-sig", newline=""
        ) as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(values)
        widths = {
            i + 1: min(
                120,
                max(
                    [len(col) + 5, 12]
                    + [len(str(v[i])) + 3 for v in values if isinstance(v[i], str)]
                ),
            )
            for i, col in enumerate(headers)
        }
        sheet = hours._sheet(book, name, headers, widths)
        for line in values:
            sheet.append(line)
        for line in sheet.iter_rows(min_row=2):
            for cell, col in zip(line, headers):
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                elif cell.value is not None:
                    if name == "Ridecheck" and col in {
                        "Boardings",
                        "Alightings",
                        "Highest mean peak",
                    }:
                        cell.number_format = "#,##0.0"
                    else:
                        cell.number_format = display_format(col)
        if name != "Sources":
            sheet.freeze_panes = "C2"
            sheet.auto_filter.ref = sheet.dimensions
        else:
            for line in sheet.iter_rows(min_row=2):
                line[1].alignment = hours.Alignment(wrap_text=True)
                sheet.row_dimensions[line[1].row].height = 32
    book.save(folder / OUTPUT_FILENAME)


def display_format(col: str) -> str:
    """Keep identifiers textual and time values sortable across midnight."""
    if col in ("First departure", "Last departure"):
        return "[h]:mm"
    if col in ("Record coverage", "OTP"):
        return "0.0%"
    if col.endswith("PPM") or col == "Radius mi":
        return "#,##0.00"
    if (
        col.endswith((" h", " min", " mi", "PPH", "PPT actual", "PPT scheduled", "boardings"))
        or col.endswith("onboard load")
        or col == "Days"
    ):
        return "#,##0.0"
    return "#,##0"


def write_run_logs(folder: Path, tables: dict[str, list[Record]], cfg: Record) -> None:
    """Save effective settings beside each output, without copying any input rows."""
    path = Path(__file__).resolve()
    source = path.read_text(encoding="utf-8")
    block = source[source.index("# === BEGIN CONFIG ===") : source.index("# === END CONFIG ===")]
    log = (
        block
        + "# === END CONFIG ==="
        + "\n"
        + json.dumps(
            {
                "timestamp": dt.datetime.now().astimezone().isoformat(),
                "source": str(path),
                "settings": cfg,
            },
            indent=2,
        )
    )
    stems = [name.lower().replace(" ", "_") for name in tables]
    for stem in [Path(OUTPUT_FILENAME).stem, *stems]:
        (folder / f"{stem}_runlog.txt").write_text(log + "\n", encoding="utf-8")


def build_arg_parser() -> argparse.ArgumentParser:
    """Use one JSON argument for settings already validated by the runner."""
    parser = argparse.ArgumentParser(
        description="Build a route profile within an existing planning run.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "settings",
        nargs="?",
        default=RUN_SETTINGS_JSON,
        help="JSON settings supplied by run_planning_tools.py",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Validate runner options, then create the profile for this batch."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    if argv is None and "ipykernel" in sys.modules:
        argv = []
    raw = build_arg_parser().parse_args(argv).settings
    if not raw:
        logging.error("Select route_profile in run_planning_tools.py.")
        return 2
    try:
        cfg = json.loads(raw)
        if not isinstance(cfg, dict):
            raise ValueError("Expected a settings object.")
        folder = Path(cfg["output"])
        if not (folder.parent / cfg["summary"]).is_file():
            raise ValueError("Missing run summary.")
    except (TypeError, KeyError, ValueError, OSError) as exc:
        logging.error("Invalid runner configuration: %s", exc)
        return 2
    try:
        tables = build(cfg)
        try:
            write_run_logs(folder, tables, cfg)
        except OSError as exc:
            if REQUIRE_RUN_LOG:
                raise
            logging.warning("Failed to write run logs: %s", exc)
        export(tables, folder)
    except (ValueError, TypeError, KeyError, OSError, csv.Error) as exc:
        logging.error("Route profile failed: %s", exc)
        return 1
    logging.info("Route profile completed successfully for %d routes.", len(tables["Routes"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
