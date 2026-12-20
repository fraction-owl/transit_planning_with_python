"""Screen two complete GTFS networks before a service change.

Inputs
------
Current and proposed GTFS ZIPs or folders. For a partial proposal use
gtfs_stop_diff.py directly with its after_routes scope.

Outputs
-------
A review linking the route and stop comparisons, weekday stop impacts and
optional GIS, demographic, Title VI and operating reports. Use a fresh output folder.

Typical usage
-------------
python run_pre_service_change.py --before current.zip --after proposed.zip --out review
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

import run_planning_tools as planning
from run_planning_tools import names, notebook_safe_argv, rows, table
from scripts.gtfs_exports import scheduled_service_hours as hours
from scripts.stop_analysis.gtfs_route_diff import pick_representative_weekday_services

# CONFIGURATION
# === BEGIN CONFIG ===
BEFORE_GTFS_PATH = None  # Current GTFS folder or ZIP
AFTER_GTFS_PATH = None  # Proposed GTFS folder or ZIP
OUTPUT_DIR = None  # New or empty folder
PRIMARY_STOP_KEY = "stop_id"
WEEKDAY = "wednesday"
BUFFER_MILES = None  # Set to 0.25 for optional quarter-mile GIS screening.
SETTINGS_DIR = None  # Optional folder created by run_planning_tools.py --init
DEMOGRAPHICS = None  # Optional joined Census block layer
LOW_INCOME_CUTOFF = None  # Upper edge of an ACS B19001 band, in dollars
REVIEW_FILENAME = "review.md"
IMPACTS_FILENAME = "stop_impacts.csv"
REQUIRE_RUN_LOG = True
# === END CONFIG ===

TOOLS = Path(__file__).resolve().parent / "scripts" / "stop_analysis"


class Unavailable(ValueError):
    """A comparison would be misleading with these data."""


def operating_settings(folder: Path) -> dict[str, str]:
    """Read the two profile files, without requiring batch inputs or a current feed."""
    cfg = planning.read_settings(folder, list(planning.OPTIONAL_PROFILE_SETTINGS))
    if cfg["layover_in_revenue_hours"] not in {"true", "false"}:
        raise ValueError("layover_in_revenue_hours must be true or false.")
    if cfg["recovery_basis"] not in {"running_time", "cycle_time"}:
        raise ValueError("recovery_basis must be running_time or cycle_time.")
    limits = ("min_recovery_pct", "target_recovery_pct", "max_recovery_pct")
    for key in ("spare_ratio_pct", "min_layover_minutes", "min_interline_minutes", *limits):
        if cfg[key]:
            try:
                value = float(cfg[key])
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{key} must be a finite nonnegative number.")
    ordered = [float(cfg[key]) for key in limits if cfg[key]]
    if ordered != sorted(ordered):
        raise ValueError("Expected min_recovery_pct <= target_recovery_pct <= max_recovery_pct.")
    return cfg


def passenger_inputs(args: argparse.Namespace, folder: Path) -> argparse.Namespace:
    """Stage passenger comparisons and keep the resolved route IDs for operations."""
    args.settings = operating_settings(args.settings_dir)
    args.primary_stop_key = args.primary_stop_key or args.settings["stop_key"]
    args.route_lists = {}
    key = args.settings["route_key"]
    feeds = {
        side: planning.inspect_feed(getattr(args, side), args.primary_stop_key)
        for side in ("before", "after")
    }
    lists = {}
    for name in ("non_revenue_routes", planning.OPERATING):
        source = args.settings_dir / f"{name}.txt"
        entries = planning.lines(source) if source.exists() else []
        resolved: dict[str, set[str]] = {side: set() for side in feeds}
        for line in entries:
            entry = line.split("#", 1)[0].strip()
            found = False
            for side, feed in feeds.items():
                matches = planning.route_matches(entry, feed.routes, key)
                if key == "auto" and len(matches) > 1:
                    raise ValueError(f"{source.name}: ambiguous route {entry!r} in {side}.")
                resolved[side].update(matches)
                found |= bool(matches)
            if not found:
                raise ValueError(f"{source.name}: route {entry!r} matches neither feed.")
        lists[name] = resolved

    passenger = argparse.Namespace(**vars(args))
    for side, feed in feeds.items():
        excluded = lists["non_revenue_routes"][side]
        operating = lists[planning.OPERATING][side]
        if operating - excluded:
            raise ValueError(
                f"{planning.OPERATING}.txt must be a subset of non_revenue_routes.txt."
            )
        args.route_lists[side] = {"excluded": sorted(excluded), "operating": sorted(operating)}
        if not excluded:
            continue
        if not feed.routes.keys() - excluded:
            raise ValueError(f"Route filters remove every route in {side}.")
        path = getattr(args, side)
        inv = planning.Inventory(feed, excluded=sorted(excluded))
        inv.omit_trips = {
            row["trip_id"]
            for row in rows(path, "trips.txt", "route_id trip_id")
            if row["route_id"] in excluded
        }
        destination = folder / f"{side}.zip"
        planning.schedule_tables(
            path,
            inv,
            destination,
            (
                "agency.txt",
                "shapes.txt",
                "feed_info.txt",
                "fare_rules.txt",
                "fare_attributes.txt",
                "frequencies.txt",
            ),
        )
        setattr(passenger, side, destination)
    return passenger


def compare(kind: str, args: argparse.Namespace, *options: str) -> tuple[dict, Path]:
    """Isolate each tool's logging configuration and read its saved findings."""
    folder = args.out / kind
    subprocess.run(
        [
            sys.executable,
            str(TOOLS / f"gtfs_{kind}_diff.py"),
            "--before",
            str(args.before),
            "--after",
            str(args.after),
            "--out",
            str(folder),
            *options,
        ],
        check=True,
    )
    summaries = list(folder.rglob("summary.json"))
    if len(summaries) != 1:
        raise ValueError(f"Expected one {kind} summary in {folder}")
    summary = summaries[0]
    workbook = summary.with_name(f"{kind}s_comparison.xlsx")
    if not workbook.is_file():
        raise FileNotFoundError(workbook)
    data = json.loads(summary.read_text(encoding="utf-8-sig"))
    return data, workbook.relative_to(args.out)


def weekday_service(path: Path, weekday: str) -> tuple[str, dict[str, Counter[str]]]:
    """Count distinct scheduled passenger trips per stop_id and route on one typical day."""
    files = names(path)

    def calendar(name: str) -> pd.DataFrame | None:
        if name not in files:
            return None
        with table(path, name) as reader:
            return pd.DataFrame(list(reader), columns=pd.Index(reader.fieldnames or []))

    day, services = pick_representative_weekday_services(
        calendar("calendar.txt"), calendar("calendar_dates.txt"), weekday
    )
    trips = {
        row["trip_id"]: row["route_id"]
        for row in rows(path, "trips.txt", "trip_id route_id service_id")
        if row["service_id"] in services
    }
    if not day or not trips:
        raise Unavailable(f"{path.name} has no active {weekday.title()} trips.")
    if "frequencies.txt" in files:
        with table(path, "frequencies.txt", "trip_id") as reader:
            if any(row["trip_id"].strip() in trips for row in reader):
                raise Unavailable(
                    f"{path.name} uses frequencies.txt on {day}. Trip templates are not expanded."
                )

    # A loop can call twice at the same stop. Keep each trip once, even if untimed.
    visits: dict[str, set[str]] = defaultdict(set)
    missing = set(trips)
    for row in rows(path, "stop_times.txt", "trip_id stop_id"):
        if row["trip_id"] not in trips:
            continue
        missing.discard(row["trip_id"])
        if row.get("pickup_type") == row.get("drop_off_type") == "1":
            continue
        visits[row["stop_id"]].add(row["trip_id"])
    if missing:
        raise Unavailable(f"{path.name} has {len(missing)} active trips without stop times.")
    if not visits:
        raise Unavailable(f"{path.name} has no passenger stop calls on {day}.")
    return day.isoformat(), {
        stop: Counter(trips[tid] for tid in ids) for stop, ids in visits.items()
    }


def stop_impacts(
    args: argparse.Namespace, stop_dir: Path, route_dir: Path
) -> tuple[pd.DataFrame, str]:
    """Join on the stop tool's validated comparison key and reconcile route rekeys."""
    before_date, before = weekday_service(args.before, args.weekday)
    after_date, after = weekday_service(args.after, args.weekday)
    rekeys = {
        row["route_id_before"]: row["route_id_after"]
        for row in rows(route_dir, "routes_overview.csv", "route_id_before route_id_after")
        if row["route_id_before"] and row["route_id_after"]
    }

    def inventory(side: str) -> dict[str, dict[str, str]]:
        return {
            row["comparison_key"]: row
            for row in rows(stop_dir, f"{side}.csv", "comparison_key stop_id")
        }

    old, new = inventory("before"), inventory("after")
    with table(stop_dir, "modified.csv", "comparison_key") as reader:
        modified = {row["comparison_key"] for row in reader}
    with table(stop_dir, "needs_review.csv", "comparison_key") as reader:
        review = {row["comparison_key"] for row in reader}

    records = []
    for key in sorted(old.keys() | new.keys()):
        left, right = old.get(key, {}), new.get(key, {})
        previous = before.get(left.get("stop_id", ""), Counter())
        proposed = after.get(right.get("stop_id", ""), Counter())
        matched = {rekeys.get(r, r): count for r, count in previous.items()}
        n, m = sum(previous.values()), sum(proposed.values())
        status = "unchanged"
        if not left or not right:
            status = "added" if right else "removed"
        elif key in modified:
            status = "modified"

        service = "unchanged"
        if n != m:
            if not n or not m:
                service = "gained" if m else "lost"
            else:
                service = "increased" if m > n else "reduced"
        elif matched != proposed:
            service = "redistributed"

        records.append(
            {
                args.primary_stop_key: key,
                "stop_name": (right or left).get("stop_name", ""),
                "inventory": status,
                "needs_review": key in review,
                "service": service,
                "trips_before": n,
                "trips_after": m,
                "trip_delta": m - n,
                "routes_lost": ", ".join(
                    sorted(r for r in previous if rekeys.get(r, r) not in proposed)
                ),
                "routes_gained": ", ".join(sorted(proposed.keys() - matched.keys())),
                "trips_by_route_before": json.dumps(previous, sort_keys=True, ensure_ascii=False),
                "trips_by_route_after": json.dumps(proposed, sort_keys=True, ensure_ascii=False),
                **{
                    f"{column}_{side}": stop.get(column, "")
                    for side, stop in (("before", left), ("after", right))
                    for column in ("stop_id", "stop_lat", "stop_lon", "coordinate_status")
                },
            }
        )
    return pd.DataFrame(records), f"{before_date} and {after_date}"


def service_review(args: argparse.Namespace, stop_book: Path, route_book: Path) -> str:
    """Summarize distinct stops, keeping inventory and scheduled service separate."""
    stops, dates = stop_impacts(args, args.out / stop_book.parent, args.out / route_book.parent)
    changed = stops["service"].ne("unchanged")
    impacts = stops[changed | stops["inventory"].ne("unchanged") | stops["needs_review"]]
    impacts.to_csv(args.out / IMPACTS_FILENAME, index=False, encoding="utf-8-sig")
    counts = stops["service"].value_counts()
    retained_loss = stops["routes_lost"].ne("") & stops["trips_after"].gt(0)
    spatial = "GIS skipped. Supply `--buffer-miles` for a coverage map and shapefiles."
    if args.buffer_miles is not None:
        try:
            spatial = export_coverage(args, stops, impacts, dates)
        except (ImportError, Unavailable) as exc:
            spatial = f"**GIS skipped.** {exc}"
            logging.warning(spatial)

    return f"""Compared {dates}. **{changed.sum()} stops changed trip count or route mix.**

- Lost all trips {counts.get("lost", 0)} · Gained service {counts.get("gained", 0)}
- Fewer trips {counts.get("reduced", 0)} · More trips {counts.get("increased", 0)}
- Same number of trips, different route mix {counts.get("redistributed", 0)}
- Of the stops still served, {retained_loss.sum()} lost at least one route.

[Inspect {len(impacts)} affected or flagged stops]({IMPACTS_FILENAME}) for trip counts by route.
Each scheduled trip counts once per stop where boarding or alighting is allowed.
Rider impacts require separate ridership data.

{spatial}"""


def export_coverage(
    args: argparse.Namespace, stops: pd.DataFrame, impacts: pd.DataFrame, dates: str
) -> str:
    """Dissolve all served-stop buffers on each day before measuring net change."""
    import geopandas as gpd
    from matplotlib.figure import Figure
    from matplotlib.patches import Patch

    layers = []
    for side in ("before", "after"):
        valid = stops[f"coordinate_status_{side}"].eq("valid")
        served = stops[f"trips_{side}"].gt(0)
        if (served & ~valid).any():
            raise Unavailable(
                f"{side.title()} has served stops with missing or invalid coordinates."
            )
        selected = stops[valid & (served | stops.index.isin(impacts.index))]
        layers.append(
            pd.DataFrame(
                {
                    "stop_key": selected[args.primary_stop_key],
                    "stop_id": selected[f"stop_id_{side}"],
                    "feed": side,
                    "trips": selected[f"trips_{side}"],
                    "inventory": selected["inventory"],
                    "service": selected["service"],
                    "geometry": gpd.points_from_xy(
                        selected[f"stop_lon_{side}"],
                        selected[f"stop_lat_{side}"],
                        crs="EPSG:4326",
                    ),
                },
            )
        )

    points = gpd.GeoDataFrame(pd.concat(layers))
    try:
        crs = points.estimate_utm_crs()
    except RuntimeError as exc:
        raise Unavailable("Cannot estimate a local UTM projection.") from exc
    points = points.to_crs(crs)
    metres = args.buffer_miles * 1609.344
    before, after = (
        points.loc[points["feed"].eq(side) & points["trips"].gt(0)].buffer(metres).union_all()
        for side in ("before", "after")
    )
    colors = {"Lost": "#C54B21", "Gained": "#007E74", "Retained": "#CAD5E0"}
    zones = gpd.GeoDataFrame(
        {"coverage": list(colors), "geometry": [before - after, after - before, before & after]}
    )
    zones.set_crs(crs, inplace=True)
    # Touching buffers may also intersect in points or lines. Export areas only.
    zones = zones.explode(ignore_index=True)
    zones = gpd.GeoDataFrame(zones[zones.area > 0].copy())
    zones["sq_miles"] = zones.area / 1609.344**2
    totals = zones.groupby("coverage")["sq_miles"].sum()
    folder = args.out / "gis"
    folder.mkdir()
    zones.to_file(folder / "coverage.shp", index=False, encoding="UTF-8")
    changed = gpd.GeoDataFrame(points[points.index.isin(impacts.index)])
    stop_link = ""
    if not changed.empty:
        changed.to_file(folder / "stops.shp", index=False, encoding="UTF-8")
        stop_link = " · [Affected stop locations](gis/stops.shp)"

    figure = Figure(figsize=(8, 8), facecolor="white")
    axis = figure.add_axes((0.04, 0.11, 0.92, 0.76))
    zones.plot(ax=axis, color=zones["coverage"].map(colors), linewidth=0)
    axis.set_axis_off()
    figure.text(0.5, 0.94, "Change in stop coverage", ha="center", fontsize=20, weight="bold")
    figure.text(
        0.5,
        0.90,
        f"{args.weekday.title()}  ·  {dates}  ·  {args.buffer_miles:g}-mile radius",
        ha="center",
        color="#43566B",
        fontsize=12,
    )
    labels = [f"{name}  {totals.get(name, 0):.3f} mi²" for name in colors]
    figure.legend(
        handles=[Patch(color=c) for c in colors.values()],
        labels=labels,
        ncols=3,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.035),
        frameon=False,
    )
    figure.savefig(folder / "map.png", dpi=160)

    return f"""### Coverage within {args.buffer_miles:g} miles of a served stop

{" · ".join(labels)}

[View map](gis/map.png) · [Coverage polygons](gis/coverage.shp){stop_link}

Straight-line buffers in {crs.to_string()} include unchanged service and count overlaps once.
Walking routes and barriers may change actual access."""


def check_turn(earlier: dict, later: dict, places: dict, cfg: dict[str, str]) -> dict:
    """Evaluate one passenger turn, leaving different-location gaps unclassified."""
    interline = earlier["route_id"] != later["route_id"]
    gap = later["start"] - earlier["end"]
    runtime = earlier["end"] - earlier["start"]
    row = dict(
        block_id=earlier["block_id"],
        trip_id=earlier["trip_id"],
        next_trip_id=later["trip_id"],
        route_id=earlier["route_id"],
        next_route_id=later["route_id"],
        interline=interline,
        running_minutes=runtime / 60,
        gap_minutes=gap / 60,
        layover_minutes=None,
        recovery_pct=None,
        minutes_check="",
        recovery_check="",
        target_check="",
    )
    if (
        not earlier["last_stop"]
        or not later["first_stop"]
        or not hours.same_place(earlier["last_stop"], later["first_stop"], places)
    ):
        return row
    minutes = gap / 60
    denominator = runtime + gap if cfg["recovery_basis"] == "cycle_time" else runtime
    pct = 100 * gap / denominator
    row.update(layover_minutes=minutes, recovery_pct=pct)
    minimum = cfg["min_interline_minutes" if interline else "min_layover_minutes"]
    if minimum:
        row["minutes_check"] = "below" if minutes < float(minimum) else "met"
    low, high = cfg["min_recovery_pct"], cfg["max_recovery_pct"]
    if low and pct < float(low):
        row["recovery_check"] = "below"
    elif high and pct > float(high):
        row["recovery_check"] = "above"
    elif low or high:
        row["recovery_check"] = "within"
    if cfg["target_recovery_pct"]:
        row["target_check"] = "below" if pct < float(cfg["target_recovery_pct"]) else "met"
    return row


def operating_day(
    movements: pd.DataFrame, places: dict, routes: dict[str, list[str]], cfg: dict[str, str]
) -> tuple[dict, list[dict]]:
    """Count simultaneous GTFS block spans and screen turns for one active service set."""
    internal = movements["route_id"].isin(routes["operating"])
    discarded = movements["route_id"].isin(routes["excluded"]) & ~internal
    kept = movements.loc[~discarded].copy()
    if kept.empty:
        raise Unavailable("No passenger or designated operating work.")
    if kept["block_id"].str.strip().eq("").any():
        raise Unavailable("Missing block IDs.")
    if kept["block_id"].isin(movements.loc[discarded, "block_id"]).any():
        raise Unavailable("A discarded trip shares a retained block.")
    if (kept["end"] <= kept["start"]).any():
        raise Unavailable("Nonpositive trip duration.")
    if routes["operating"]:
        kept["service_set"] = "active"
        hours.classify_operating_work(kept, routes["operating"])

    changes: Counter[int] = Counter()
    turns = []
    for _, block in kept.sort_values(["start", "end"]).groupby("block_id"):
        legs = block.to_dict("records")
        changes[legs[0]["start"]] += 1
        changes[legs[-1]["end"]] -= 1
        for earlier, later in pairwise(legs):
            if earlier["end"] > later["start"]:
                raise Unavailable(f"Overlapping trips on block {earlier['block_id']}.")
            if earlier["category"] == "revenue":
                turns.append(check_turn(earlier, later, places, cfg))

    # Sum starts and ends at the same second together. Touching blocks do not overlap.
    out = peak = 0
    for second in sorted(changes):
        out += changes[second]
        peak = max(peak, out)
    durations = (kept["end"] - kept["start"]) / 3600
    revenue = kept["category"].eq("revenue")
    passenger = durations[revenue].sum()
    layover = sum(t["layover_minutes"] or 0 for t in turns) / 60
    unresolved = sum(t["gap_minutes"] for t in turns if t["layover_minutes"] is None) / 60
    include_layover = cfg["layover_in_revenue_hours"] == "true"
    result = dict(
        pvr=peak,
        passenger_trip_hours=passenger,
        operating_non_revenue_hours=durations[~revenue].sum(),
        scheduled_trip_hours=durations.sum(),
        layover_hours=layover,
        unresolved_gap_hours=unresolved,
        vehicle_revenue_hours=passenger + (layover if include_layover else 0),
    )
    if cfg["spare_ratio_pct"]:
        spares = math.ceil(peak * Decimal(cfg["spare_ratio_pct"]) / 100)
        result.update(spares=spares, estimated_fleet=peak + spares)
    return result, turns


def operating_review(args: argparse.Namespace) -> str:
    """Calculate each schedule pattern once and map it to all its GTFS service dates."""
    days, turns, notes = [], [], []
    ratio = args.settings["spare_ratio_pct"]
    for side in ("before", "after"):
        routes = args.route_lists[side]
        notes.append(
            f"- {side.title()} passenger exclusions include "
            f"{', '.join(routes['excluded']) or 'no routes'}. "
            f"Operations retain {', '.join(routes['operating']) or 'none of these routes'}."
        )
        try:
            schedule = hours.load_schedule(getattr(args, side), None)
        except (KeyError, ValueError) as exc:
            notes.append(f"- **Skipped {side} operations.** {exc}")
            continue
        active = defaultdict(list)
        for service in sorted(set(schedule.movements["service_id"])):
            for date in schedule.active_dates.get(service, set()):
                active[date].append(service)
        if not active:
            notes.append(f"- **Skipped {side} operations.** No active service dates.")
        cache = {}
        for date, services in sorted(active.items()):
            pattern = tuple(services)
            if pattern not in cache:
                label = {"feed": side, "service_ids": "|".join(services)}
                movements = schedule.movements[schedule.movements["service_id"].isin(services)]
                try:
                    totals, gaps = operating_day(
                        movements, schedule.stop_places, routes, args.settings
                    )
                    turns.extend({**label, **gap} for gap in gaps)
                    cache[pattern] = {**label, "skipped_reason": "", **totals}
                except ValueError as exc:
                    cache[pattern] = {**label, "skipped_reason": str(exc)}
                    notes.append(f"- **Skipped {side} services {label['service_ids']}.** {exc}")
            days.append({"date": date.isoformat(), "day": date.strftime("%A"), **cache[pattern]})
        valid = [entry for entry in cache.values() if not entry["skipped_reason"]]
        if valid:
            peak = max(valid, key=lambda entry: entry["pvr"])
            fleet = (
                f" With {ratio}% spares the estimated fleet is {peak['estimated_fleet']}."
                if ratio
                else ""
            )
            notes.append(
                f"- {side.title()} maximum PVR across screened dates is {peak['pvr']}.{fleet}"
            )
    if days:
        pd.DataFrame(days).to_csv(
            args.out / "operating_days.csv", index=False, encoding="utf-8-sig"
        )
        notes.append("- [Operating totals by service date](operating_days.csv)")
    if turns:
        pd.DataFrame(turns).to_csv(args.out / "layovers.csv", index=False, encoding="utf-8-sig")
        notes.append("- [Passenger turns by service pattern](layovers.csv)")
    basis = args.settings["recovery_basis"]
    details = "\n".join(notes)
    return f"""
## Operations

PVR counts blocks from first departure to last arrival, including gaps. Spares are separate.
GTFS may omit garage movements and releases. Check blocking before using the estimates.
Recovery uses `{basis}`. A blank layover means the location change is unresolved.

{details}
"""


def demographic_review(
    args: argparse.Namespace, original: argparse.Namespace, stop_dir: Path, route_dir: Path
) -> str:
    """Use one Census source and one distance for both passenger networks."""
    cfg = getattr(args, "settings", {})
    folder = args.settings_dir
    try:
        paths = {}
        if args.demographics:
            paths["demographics"] = str(Path(args.demographics).expanduser().resolve())
        elif folder and (folder / "input_paths.txt").is_file():
            inputs = planning.read_settings(folder, ["input_paths"], allow_partial=True)
            for key in ("demographics", "census_csv", "census_shp"):
                if inputs[key]:
                    paths[key] = str((folder / Path(inputs[key]).expanduser()).resolve())
        if not paths:
            return (
                "\nDemographics and Title VI skipped. Supply a joined Census layer "
                "with `--demographics`.\n"
            )
        radius = args.buffer_miles or float(cfg.get("coverage_miles", "0.25"))
        if not math.isfinite(radius) or radius <= 0:
            raise ValueError("coverage_miles must be a positive finite distance.")
        cutoff = (
            args.low_income_cutoff
            if args.low_income_cutoff is not None
            else cfg.get("low_income_cutoff")
        )
        if cutoff is not None and cutoff != "":
            if not str(cutoff).isdigit() or int(cutoff) not in planning.INCOME_LIMITS:
                raise ValueError(f"low_income_cutoff must be one of {planning.INCOME_LIMITS}.")
            cutoff = int(cutoff)
        area = cfg.get("title_vi_service_area")
        original.coverage = {
            **paths,
            "radius_miles": radius,
            "low_income_cutoff": cutoff or None,
            "reference": (folder / Path(area).expanduser()).resolve() if area else None,
            "geography": cfg.get("title_vi_geography", "block_group"),
        }
        import pre_service_demographics as demographics

        try:
            return demographics.review(args, original.coverage, stop_dir, route_dir)
        except demographics.GEOSException as exc:
            raise ValueError(f"Check Census and service area geometry. {exc}") from exc
    except (
        ImportError,
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        csv.Error,
        zipfile.BadZipFile,
        subprocess.CalledProcessError,
    ) as exc:
        logging.warning("Demographics and Title VI skipped. %s", exc)
        return f"\n**Skipped demographics and Title VI.** {exc}\n"


def write_run_logs(args: argparse.Namespace) -> None:
    """Record effective arguments with each runner output before publishing the review."""
    source = Path(__file__).resolve()
    block = (
        source.read_text(encoding="utf-8")
        .split("# === BEGIN CONFIG ===", 1)[1]
        .split("# === END CONFIG ===", 1)[0]
    )
    audit = {"script": source, "timestamp": datetime.now().astimezone().isoformat(), **vars(args)}
    log = f"# === BEGIN CONFIG ==={block}# === END CONFIG ===\n" + json.dumps(
        audit, indent=2, default=str
    )
    for path in [
        args.out / REVIEW_FILENAME,
        *args.out.glob("*.csv"),
        *args.out.glob("gis/*.shp"),
        *args.out.glob("gis/*.png"),
        *args.out.glob("census/*.shp"),
        *args.out.glob("title_vi/*.gpkg"),
    ]:
        try:
            path.with_name(path.stem + "_runlog.txt").write_text(log, encoding="utf-8")
        except OSError:
            if REQUIRE_RUN_LOG:
                raise
            logging.warning("Could not write run log for %s", path)


def build_arg_parser() -> argparse.ArgumentParser:
    """Describe the full-network comparison and optional GIS screen."""
    parser = argparse.ArgumentParser(
        description="Compare complete GTFS networks. Partial proposals can create false losses.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--before", type=Path, default=BEFORE_GTFS_PATH, help="Current ZIP or folder"
    )
    parser.add_argument(
        "--after", type=Path, default=AFTER_GTFS_PATH, help="Proposed ZIP or folder"
    )
    parser.add_argument("--out", type=Path, default=OUTPUT_DIR, help="New or empty output folder")
    parser.add_argument(
        "--primary-stop-key",
        choices=("stop_id", "stop_code"),
        default=None,
        help="Override profile stop_key (otherwise stop_id without a profile)",
    )
    parser.add_argument(
        "--weekday",
        choices=("monday", "tuesday", "wednesday", "thursday", "friday"),
        default=WEEKDAY,
        help="Representative weekday in each feed",
    )
    parser.add_argument(
        "--buffer-miles",
        type=float,
        default=BUFFER_MILES,
        help="Enable optional coverage map and shapefiles with this radius",
    )
    parser.add_argument(
        "--demographics",
        type=Path,
        default=DEMOGRAPHICS,
        help="Joined Census block SHP, ZIP or GeoPackage. Overrides profile Census paths.",
    )
    parser.add_argument(
        "--low-income-cutoff",
        type=int,
        default=LOW_INCOME_CUTOFF,
        choices=planning.INCOME_LIMITS,
        help="Count households strictly below this ACS B19001 income boundary in dollars",
    )
    parser.add_argument(
        "--settings-dir",
        type=Path,
        default=SETTINGS_DIR,
        help="Read agency rules and non-revenue lists and include operating checks",
    )
    return parser


def passenger_review(args: argparse.Namespace, original: argparse.Namespace) -> str:
    """Compare both passenger schedules and cite the original feed paths."""
    stops, stop_book = compare(
        "stop",
        args,
        "--scope",
        "all_stops",
        "--route-context",
        "--primary-stop-key",
        args.primary_stop_key,
    )
    routes, route_book = compare("route", args, "--weekday", args.weekday)
    if any(stops[f"{side}_inventory_routes"] is None for side in ("before", "after")):
        raise ValueError("Route context unavailable. Check the stop log for broken references.")
    try:
        findings = service_review(args, stop_book, route_book)
        major_schedules = routes["schedule_major_count"]
    except Unavailable as exc:
        findings = (
            f"**Skipped weekday stop impacts and GIS.** {exc} "
            "Disregard schedule counts in the route workbook."
        )
        major_schedules = "unavailable"
        logging.warning(findings)
    warnings = "".join(f"\n\n- {warning}" for warning in stops["warnings"])
    demographics = demographic_review(
        args, original, args.out / stop_book.parent, args.out / route_book.parent
    )
    return f"""# Pre-service change review

- Before `{original.before}` ({routes["before_date_range"]})
- After `{original.after}` ({routes["after_date_range"]})

**Verify that both feeds cover the complete network.** Omitted routes can look like cuts.{warnings}

## Stop inventory by {args.primary_stop_key}

- Removed {stops["removed_from_scope_count"]} · Added {stops["added_to_scope_count"]}
- Modified {stops["modified_count"]} · Review only {stops["review_only_count"]}

[Inspect stop details]({stop_book.as_posix()}) for moves and {stops["candidate_id_pairs"]} nearby
ID match candidates. Check these before interpreting a missing ID as a closure.

## {args.weekday.title()} service at stops

{findings}

## Routes and {args.weekday.title()} schedules

- Eliminated {routes["eliminated_count"]} · Added {routes["added_count"]}
- Rekeyed {routes["rekeyed_count"]}
- Major alignment changes {routes["alignment_major_count"]}
- Major schedule changes {major_schedules}

[Inspect route details]({route_book.as_posix()}) for minor changes and other flags.
Categories can overlap. This screen does not measure ridership or establish operating feasibility.
{demographics}
"""


def main(argv: Sequence[str] | None = None) -> int:
    """Run both checks and publish the review only when both succeed."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    if not all((args.before, args.after, args.out)):
        logging.error("Set --before, --after and --out. See --help for details.")
        return 2
    if args.buffer_miles is not None and (
        not math.isfinite(args.buffer_miles) or args.buffer_miles <= 0
    ):
        logging.error("--buffer-miles must be a positive, finite distance.")
        return 2
    args.before, args.after, args.out = (
        Path(p).resolve() for p in (args.before, args.after, args.out)
    )
    if any(path == args.out or path in args.out.parents for path in (args.before, args.after)):
        logging.error("Choose an output folder outside both feeds.")
        return 2
    try:
        if args.out.exists() and (not args.out.is_dir() or any(args.out.iterdir())):
            logging.error("Choose an empty output folder to avoid mixing runs.")
            return 2
        args.out.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="passenger-") as temporary:
            if args.settings_dir:
                args.settings_dir = Path(args.settings_dir).resolve()
                passenger = passenger_inputs(args, Path(temporary))
            else:
                args.primary_stop_key = args.primary_stop_key or PRIMARY_STOP_KEY
                passenger = args
            report = passenger_review(passenger, args)
        if args.settings_dir:
            report += operating_review(args)
        write_run_logs(args)
        review = args.out / REVIEW_FILENAME
        review.write_text(report, encoding="utf-8")
        logging.info("Review saved to %s", review)
    except (
        OSError,
        subprocess.CalledProcessError,
        ValueError,
        KeyError,
        csv.Error,
        zipfile.BadZipFile,
    ) as exc:
        logging.error("Pre-check incomplete. See tool logs in %s. %s", args.out, exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
