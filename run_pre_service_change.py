"""Screen two complete GTFS networks before a service change.

Inputs
------
Current and proposed GTFS ZIPs or folders. For a partial proposal use
gtfs_stop_diff.py directly with its after_routes scope.

Outputs
-------
A review linking the route and stop comparisons, weekday stop impacts and
optional route alignments, stop coverage, demographics, Title VI and operations.
Use a fresh output folder.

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
from calendar import month_name
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

import pandas as pd

import run_planning_tools as planning
from run_planning_tools import notebook_safe_argv, rows, table
from scripts.gtfs_exports import scheduled_service_hours as hours
from scripts.stop_analysis.gtfs_route_diff import (
    expand_service_active_dates,
    pick_representative_weekday_services,
)

if TYPE_CHECKING:
    import geopandas as gpd

    from scripts.service_coverage.gtfs_service_demographics_gpd import NetworkResult
    from scripts.service_coverage.title_vi_minority_classifier_gpd import AcsBlockGroups

# CONFIGURATION
# === BEGIN CONFIG ===
BEFORE_GTFS_PATH = None  # Current GTFS folder or ZIP
AFTER_GTFS_PATH = None  # Proposed GTFS folder or ZIP
OUTPUT_DIR = None  # New or empty folder
PRIMARY_STOP_KEY = "stop_id"
WEEKDAY = "wednesday"
BUFFER_MILES = None  # Set to 0.25 for optional quarter-mile GIS screening.
LINEAR_DIFF = None  # True, False or None to follow BUFFER_MILES
ROUTE_SHAPES = None  # Optional agency route lines for a check against the proposal
SHP_ROUTE_FIELD = ""  # Blank for one shapefile per route named by route
SETTINGS_DIR = None  # Optional folder created by run_planning_tools.py --init
DEMOGRAPHICS = None  # ACS B03002 + TIGER block-group folder or prepared Census layer
LOW_INCOME_CUTOFF = None  # Upper edge of an ACS B19001 band, in dollars
REVIEW_FILENAME = "review.md"
IMPACTS_FILENAME = "stop_impacts.csv"
REQUIRE_RUN_LOG = True
# === END CONFIG ===

TOOLS = Path(__file__).resolve().parent / "scripts" / "stop_analysis"


# Prefer counts over percentages. The second spelling is the ArcPy join's DBF field.
FIELDS = {
    "population": ("total_pop", "POP_TOT"),
    "minority_population": ("minority", "MINOR_CNT"),
    "households": ("total_hh", "HH_TOT"),
    "low_income_households": ("low_income", "HH_LOWINC"),
    "jobs": ("tot_empl", "EMP_TOT"),
}
SIDES = ("before", "after")
PARENT_COUNTS = {"minority_population": "population", "low_income_households": "households"}


class Unavailable(ValueError):
    """A comparison would be misleading with these data."""


def operating_settings(folder: Path) -> dict[str, str]:
    """Read the two profile files, without requiring batch inputs or a current feed."""
    cfg = planning.read_settings(folder, list(planning.OPTIONAL_PROFILE_SETTINGS))
    month = cfg["fiscal_year_start_month"]
    if month and (not month.isdecimal() or not 1 <= int(month) <= 12):
        raise ValueError("fiscal_year_start_month must be an integer from 1 through 12.")
    minimum = cfg["min_daily_trips"]
    if minimum and (not minimum.isdecimal() or int(minimum) < 1):
        raise ValueError("min_daily_trips must be a positive integer or blank.")
    if cfg["layover_in_revenue_hours"] not in {"true", "false"}:
        raise ValueError("layover_in_revenue_hours must be true or false.")
    if cfg["recovery_basis"] not in {"running_time", "cycle_time"}:
        raise ValueError("recovery_basis must be running_time or cycle_time.")
    limits = ("min_recovery_pct", "target_recovery_pct", "max_recovery_pct")
    for key in ("min_layover_minutes", "min_interline_minutes", *limits):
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
        side: planning.inspect_feed(getattr(args, side), args.primary_stop_key) for side in SIDES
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


def alignment_review(args: argparse.Namespace, *, reference: bool = False) -> str:
    """Run an independent line comparison on the same passenger feeds as the stop reports."""
    if reference:
        folder = args.out / "reference"
        title = "Proposed routes and agency lines"
        tool = "gtfs_shp_linear_diff_gpd.py"
        options = [
            "--gtfs",
            args.after,
            "--route-shapes",
            args.route_shapes,
            "--shp-route-field",
            args.shp_route_field,
            "--service-day",
            args.weekday,
        ]
        summary, routes = "gtfs_shp_summary.json", "gtfs_shp_route_comparison.csv"
    else:
        folder = args.out / "alignments"
        title = "Route alignment changes"
        tool = "gtfs_linear_diff_gpd.py"
        options = ["--before", args.before, "--after", args.after]
        summary, routes = "linear_diff_summary.json", "routes_linear_changes.csv"
    folder.mkdir()
    report = [f"## {title}"]
    # Keep GEOS errors and optional dependencies isolated from the tabular review.
    with (folder / "console.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(
            [sys.executable, TOOLS / tool, *options, "--output-dir", folder],
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if result.returncode or not (folder / summary).is_file() or not (folder / routes).is_file():
        logging.warning("%s skipped. See %s/console.log.", title, folder)
        return (
            f"## {title}\n\n**Skipped.** Check the [analysis log]({folder.name}/console.log) "
            "for input or GIS errors. Disregard any partial layers."
        )
    stats = json.loads((folder / summary).read_text(encoding="utf-8"))
    if reference:
        report.append(
            f"Pattern selection used {stats['service_date']} ({stats['pattern_rule']}). "
            f"{stats['match_count']} matched · {stats['mismatch_count']} differed · "
            f"{stats['missing_from_shp_count']} missing from agency lines · "
            f"{stats['missing_from_gtfs_count']} missing from the proposal · "
            f"{stats['no_gtfs_geometry_count']} without usable GTFS geometry."
        )
    else:
        changes = list(rows(folder, routes, "route_label change_kind"))
        report.append(
            f"Realigned {stats['realigned_count']} · Added {stats['added_count']} · "
            f"Removed {stats['eliminated_count']}. Across all passenger trip patterns, "
            f"{stats['new_len_mi']:,.2f} route miles gained, {stats['retained_len_mi']:,.2f} "
            f"retained and {stats['eliminated_len_mi']:,.2f} lost. Shared streets count once "
            "per route here. The network layers combine routes."
        )
        report.append(
            f"Lines within {stats['buffer_tolerance_feet']:g} feet count as matching. "
            f"The analysis drops overlay fragments under {stats['min_segment_length_feet']:g} "
            f"feet and flags realignments at {stats['linear_change_min_feet']:g} feet "
            "of combined gains and losses."
        )
        for kind, label in (("realigned", "Realigned routes"), ("no_geometry", "Missing geometry")):
            names = [row["route_label"] for row in changes if row["change_kind"] == kind]
            if names:
                suffix = f" and {len(names) - 20} more" if len(names) > 20 else ""
                report.append(f"**{label}** · {', '.join(names[:20])}{suffix}")
        if stats["chord_fallback_route_count"]:
            report.append(
                f"**Estimated paths** · {stats['chord_fallback_route_count']} route records "
                "across both feeds used straight lines between stops."
            )
        if stats["no_geometry_count"]:
            report.append("Missing geometry can understate mileage or create apparent gaps.")
    report.append(f"[Route results]({folder.name}/{routes}) · [Summary]({folder.name}/{summary})")
    layers = [f"[{p.stem}]({folder.name}/{p.name})" for p in sorted(folder.glob("*.shp"))]
    if layers:
        report.append(" · ".join(layers))
    return "\n\n".join(report)


def service_calendars(
    path: Path, files: set[str]
) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """Read either or both GTFS calendar tables, preserving string service IDs."""

    def read(name: str) -> pd.DataFrame | None:
        if name not in files:
            return None
        with table(path, name) as reader:
            return pd.DataFrame(list(reader), columns=pd.Index(reader.fieldnames or []))

    return read("calendar.txt"), read("calendar_dates.txt")


def weekday_service(path: Path, weekday: str) -> tuple[str, dict[str, Counter[str]]]:
    """Count distinct scheduled passenger trips per stop_id and route on one typical day."""
    files = planning.names(path)
    day, services = pick_representative_weekday_services(*service_calendars(path, files), weekday)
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


def service_review(
    args: argparse.Namespace, stop_book: Path, route_book: Path
) -> tuple[str, dict[str, set[str]] | None]:
    """Summarize distinct stops, keeping inventory and scheduled service separate."""
    stops, dates = stop_impacts(args, args.out / stop_book.parent, args.out / route_book.parent)
    minimum = getattr(args, "settings", {}).get("min_daily_trips")
    eligible = None
    standard = ""
    if minimum:
        eligible = {}
        checks = stops[[args.primary_stop_key, "stop_name", "trips_before", "trips_after"]].copy()
        checks["min_daily_trips"] = int(minimum)
        for side in SIDES:
            meets = stops[f"trips_{side}"].ge(int(minimum))
            checks[f"meets_{side}"] = meets
            eligible[side] = set(stops.loc[meets, f"stop_id_{side}"])
        checks.to_csv(args.out / "daily_trips.csv", index=False, encoding="utf-8-sig")
        standard = (
            f"\n\n[Daily trip minimum](daily_trips.csv) · {len(eligible['before'])} stops before "
            f"and {len(eligible['after'])} after meet the minimum of {minimum} passenger "
            f"trips on the selected {args.weekday.title()}."
        )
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

    return (
        f"""Compared {dates}. **{changed.sum()} stops changed trip count or route mix.**

- Lost all trips {counts.get("lost", 0)} · Gained service {counts.get("gained", 0)}
- Fewer trips {counts.get("reduced", 0)} · More trips {counts.get("increased", 0)}
- Same number of trips, different route mix {counts.get("redistributed", 0)}
- Of the stops still served, {retained_loss.sum()} lost at least one route.

[Inspect {len(impacts)} affected or flagged stops]({IMPACTS_FILENAME}) for trip counts by route.
Each scheduled trip counts once per stop where boarding or alighting is allowed.
Rider impacts require separate ridership data.{standard}

{spatial}""",
        eligible,
    )


def export_coverage(
    args: argparse.Namespace, stops: pd.DataFrame, impacts: pd.DataFrame, dates: str
) -> str:
    """Dissolve all served-stop buffers on each day before measuring net change."""
    import geopandas as gpd
    from matplotlib.figure import Figure
    from matplotlib.patches import Patch

    layers = []
    for side in SIDES:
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
        for side in SIDES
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
    return result, turns


def fiscal_year(service_date: date, start_month: int) -> int:
    """Label a service date by the calendar year in which its fiscal year ends."""
    return service_date.year + int(1 < start_month <= service_date.month)


def operating_review(args: argparse.Namespace) -> str:
    """Calculate each schedule pattern once and map it to all its GTFS service dates."""
    days, turns, notes = [], [], []
    month = args.settings["fiscal_year_start_month"]
    if month:
        notes.append(
            f"- Fiscal years begin on {month_name[int(month)]} 1 and are labeled by ending year."
        )
    for side in SIDES:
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
            for service_date in schedule.active_dates.get(service, set()):
                active[service_date].append(service)
        if not active:
            notes.append(f"- **Skipped {side} operations.** No active service dates.")
        cache = {}
        for service_date, services in sorted(active.items()):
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
            record = {
                "date": service_date.isoformat(),
                "day": service_date.strftime("%A"),
                **cache[pattern],
            }
            if month:
                record["fiscal_year"] = fiscal_year(service_date, int(month))
            days.append(record)
        valid = [entry["pvr"] for entry in cache.values() if not entry["skipped_reason"]]
        if valid:
            notes.append(f"- {side.title()} maximum PVR across screened dates is {max(valid)}.")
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

Peak vehicle requirement (PVR) is the most vehicles needed at once for scheduled service.
It excludes spares. Each block counts from first departure to last arrival, including gaps.
GTFS may omit garage movements and releases. Check blocking before using the estimates.
Recovery uses `{basis}`. A blank layover means the location change is unresolved.

{details}
"""


@dataclass
class Network:
    """All active passenger stops and the corresponding classifier input."""

    path: Path
    points: gpd.GeoDataFrame
    routes: dict[str, set[str]]
    services: list[str]
    frequencies: bool


def passenger_network(path: Path, staging: Path) -> Network:
    """Include weekend and exception-only service, excluding pass-through calls."""
    import geopandas as gpd

    files = planning.names(path)
    active = expand_service_active_dates(*service_calendars(path, files))
    trips = {
        row["trip_id"]: (row["route_id"], row["service_id"])
        for row in planning.rows(path, "trips.txt", "trip_id route_id service_id")
        if active.get(row["service_id"])
    }
    routes: dict[str, set[str]] = defaultdict(set)
    missing, passenger = set(trips), set()
    restricted = False
    for call in planning.rows(path, "stop_times.txt", "trip_id stop_id"):
        trip = call["trip_id"]
        if trip not in trips:
            continue
        missing.discard(trip)
        if call.get("pickup_type") == call.get("drop_off_type") == "1":
            restricted = True
            continue
        passenger.add(trip)
        routes[call["stop_id"]].add(trips[trip][0])
    if missing or not routes:
        raise ValueError(f"Check active trips and missing stop times in {path.name}.")
    locations = {
        row["stop_id"]: (float(row["stop_lon"]), float(row["stop_lat"]))
        for row in planning.rows(path, "stops.txt", "stop_id stop_lat stop_lon")
        if row["stop_id"] in routes
    }
    if routes.keys() - locations.keys() or any(
        not (-180 <= x <= 180 and -90 <= y <= 90) for x, y in locations.values()
    ):
        raise ValueError(f"Missing or invalid served stop coordinates in {path.name}.")
    x, y = zip(*locations.values())
    points = gpd.GeoDataFrame(
        {"stop_id": list(locations)}, geometry=gpd.points_from_xy(x, y), crs=4326
    )
    frequencies = False
    if "frequencies.txt" in files:
        with planning.table(path, "frequencies.txt", "trip_id") as rows:
            frequencies = any(r["trip_id"].strip() in passenger for r in rows)
    if restricted:
        inv = planning.Inventory(planning.Feed(), omit_trips=set(trips) - passenger)
        planning.schedule_tables(path, inv, staging, ("shapes.txt",), passenger_calls_only=True)
        path = staging
    services = sorted({trips[t][1] for t in passenger})
    return Network(path, points, routes, services, frequencies)


def census_layer(args: argparse.Namespace, settings: dict) -> Path:
    """Prepare a raw input pair once, with the batch runner's county safeguards."""
    if not planning.raw_census(settings):
        return Path(settings["demographics"])
    folder = args.settings_dir
    config = {
        "demographics": "",
        "census_csv": "",
        "census_shp": "",
        "gis_backend": "gpd",
        "allow_unfiltered_census": "false",
        **settings,
    }
    if (folder / "run_settings.txt").is_file():
        run_settings = planning.read_settings(folder, ["run_settings"], allow_partial=True)
        config["allow_unfiltered_census"] = run_settings["allow_unfiltered_census"]
    inv = planning.Inventory(planning.Feed())
    planning.check_demographics(config, folder, inv)
    out = args.out / "census"
    out.mkdir()
    command = planning.census_command(planning.REPO_DIR, config, sys.executable, out, inv)
    with (out / "console.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False)
    if result.returncode:
        raise ValueError("Census preparation failed. See census/console.log.")
    layer = out / "joined.shp"
    settings["counties"] = planning.verified_counties(layer, sys.executable, config, inv)
    return layer


def count_fields(blocks: pd.DataFrame, cutoff: int | None) -> dict[str, list[str]]:
    """Resolve additive fields, requiring every band below an explicit cutoff."""
    columns = {col.lower(): col for col in blocks.columns}
    fields = {
        key: [next((columns[c.lower()] for c in names if c.lower() in columns), names[0])]
        for key, names in FIELDS.items()
    }
    if cutoff is not None:
        limits = planning.INCOME_LIMITS
        bands = ["sub_10k"] + [f"{a // 1000}k_{b // 1000}k" for a, b in zip(limits, limits[1:])]
        fields["low_income_households"] = [
            columns.get(name, name) for name in bands[: limits.index(cutoff) + 1]
        ]
    return fields


def compare_totals(
    blocks: gpd.GeoDataFrame,
    results: dict[str, NetworkResult | None],
    fields: dict[str, list[str]],
) -> tuple[pd.DataFrame, list[str]]:
    """Compare unrounded base-script totals, withholding invalid measures on both sides."""
    layer_shares = {}
    errors = {}
    notes = []
    used = pd.Index([])
    for side, result in results.items():
        if result is None:
            # An explicit minimum can leave a feed with no qualifying stops.
            layer_shares[f"layer_coverage_pct_{side}"] = None
            notes.append(f"No stops meet the minimum in the {side} feed.")
            continue
        clipped = result.clipped
        used = used.union(clipped.index)
        errors.update(result.field_errors)
        covered = clipped.geometry.area.sum()
        if covered <= 0:
            raise ValueError(f"No Census polygons intersect the {side} network. Check the layer.")
        share = covered / result.service_area.area.sum()
        layer_shares[f"layer_coverage_pct_{side}"] = min(share, 1.0) * 100
        if share < 0.9999:
            notes.append(
                f"**Partial coverage.** The Census layer covers {share:.2%} of the "
                f"{side} buffer. Estimates include only the overlap."
            )
        if share > 1.0001 or covered > clipped.geometry.union_all().area * 1.0001:
            raise ValueError("Overlapping Census polygons. Check the input layer.")
    intersecting = blocks.loc[used]
    housing_proxy = "hh_source" in intersecting and intersecting["hh_source"].eq("HOUSING20").any()
    if housing_proxy:
        notes.append(
            "Some blocks use all housing units for allocation. Supply block-level H9 "
            "for household totals. Income bands may use housing-unit weights."
        )
    counts_by_metric: dict[str, pd.Series] = {}
    estimates = []
    for metric, names in fields.items():
        row: dict[str, Any] = {
            "metric": metric,
            "source_fields": ", ".join(names),
            "before": None,
            "after": None,
            "net_change": None,
            "percent_change": None,
            **layer_shares,
            "note": "",
        }
        estimates.append(row)
        missing = [name for name in names if name not in blocks]
        if missing:
            row["note"] = "Missing " + ", ".join(missing)
            continue
        invalid = [errors[name] for name in names if name in errors]
        if invalid:
            row["note"] = " ".join(invalid)
            continue
        # Compare subgroup and parent counts on the original intersecting blocks.
        counts = intersecting[names].astype(float).sum(axis=1)
        base = counts_by_metric.get(PARENT_COUNTS.get(metric, ""))
        if base is not None and (counts > base + 0.5).any():
            row["note"] = (
                f"Counts exceed {PARENT_COUNTS[metric]}. Check geography and data vintages."
            )
            continue
        counts_by_metric[metric] = counts
        if metric == "households" and housing_proxy:
            row["note"] = "Housing units include vacancies. Supply block-level H9."
            continue
        before, after = (
            sum(float(result.totals[f"synthetic_{name}"]) for name in names)
            if result is not None
            else 0.0
            for result in (results["before"], results["after"])
        )
        net = after - before
        row.update(before=before, after=after, net_change=net)
        if before:
            row["percent_change"] = 100 * net / before
        else:
            row["note"] = "Zero baseline. Percent change is undefined."
    return pd.DataFrame(estimates), notes


def report_table(
    estimates: pd.DataFrame,
    radius: float,
    cutoff: int | None,
    filename: str,
    minimum: str | None,
    weekday: str,
) -> str:
    """Show estimates at display precision only. Never divide rounded results."""
    income = (
        f"Households under ${cutoff:,}" if cutoff else "Low-income households (source definition)"
    )
    labels = ["Population", "Minority population", "Households", income, "Jobs"]
    scope = (
        f"Stops with at least {minimum} passenger trips on the selected {weekday.title()}."
        if minimum
        else "All active passenger service, including weekends."
    )
    lines = [
        "## Coverage at the daily trip minimum"
        if minimum
        else "## Systemwide demographic coverage",
        "",
        f"{scope} Within {radius:g} miles of any qualifying stop, each source polygon contributes "
        "in proportion to its covered area. Overlaps count once.",
        "",
        "| Measure | Before | After | Net change | Percent change |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    notes = []
    for label, row in zip(labels, estimates.to_dict("records")):
        values = []
        for value, fmt in zip(
            (row["before"], row["after"], row["net_change"], row["percent_change"]),
            (",.1f", ",.1f", "+,.1f", "+.2f"),
        ):
            values.append("—" if pd.isna(value) else format(value, fmt))
        if pd.notna(row["percent_change"]):
            values[-1] += "%"
        lines.append("| " + " | ".join([label, *values]) + " |")
        if row["note"]:
            notes.append(f"- {label} — {row['note']}")
    return "\n".join(["", *lines, "", f"[Download estimates]({filename})", "", *notes]).rstrip()


def paired_tags(
    args: argparse.Namespace,
    stop_dir: Path,
    route_dir: Path,
    networks: dict[str, Network],
    tags: dict[str, dict[str, pd.DataFrame]],
) -> str:
    """Join classifications by each feed's original ID, respecting comparison keys and rekeys."""
    from scripts.service_coverage import title_vi_minority_classifier_gpd as title

    routes = pd.read_csv(route_dir / "routes_overview.csv", dtype=str, keep_default_na=False)
    rekeys = {
        old: new
        for old, new in zip(routes["route_id_before"], routes["route_id_after"])
        if old and new
    }
    stops = pd.DataFrame()
    for side in SIDES:
        inventory = pd.read_csv(stop_dir / f"{side}.csv", dtype=str, keep_default_na=False)
        stops = stops.join(
            inventory.set_index("comparison_key")[["stop_id", "stop_name"]].add_suffix(f"_{side}"),
            how="outer",
        )
    stops = stops.fillna("")
    stops.index.name = "comparison_key"
    stops["service"] = "unavailable"
    stops["inventory"] = "unchanged"
    daily = args.out / "stop_impacts.csv"
    if daily.exists():
        impacts = pd.read_csv(daily, dtype=str, keep_default_na=False).set_index(
            args.primary_stop_key
        )
        stops["service"] = "unchanged"
        stops.update(impacts[["service", "inventory"]])
    else:
        modified = pd.read_csv(stop_dir / "modified.csv", dtype=str, keep_default_na=False)
        stops.loc[stops.index.isin(modified["comparison_key"]), "inventory"] = "modified"
    before = networks["before"].routes
    after = networks["after"].routes
    stops["network_routes_changed"] = [
        {rekeys.get(r, r) for r in before.get(old, set())} != after.get(new, set())
        for old, new in zip(stops["stop_id_before"], stops["stop_id_after"])
    ]
    stops["impacted"] = (
        stops["network_routes_changed"]
        | ~stops["service"].isin(["unavailable", "unchanged"])
        | ~stops["inventory"].isin(["", "unchanged"])
    )
    routes["impacted"] = routes["headline_change"].ne("unchanged")
    notes = []
    for name, frame, key, positive, outside, description in (
        (
            "routes",
            routes,
            "route_id",
            title.CLASS_MINORITY,
            "share_miles_outside_census",
            "minority routes",
        ),
        (
            "stops",
            stops.reset_index(),
            "stop_id",
            title.CLASS_MINORITY_AREA,
            "share_circle_outside_census",
            "minority-area stops",
        ),
    ):
        for side in SIDES:
            details = tags[side][name].set_index(key)
            ids = frame[f"{key}_{side}"]
            uncertain = ids.map(details[outside]).gt(0)
            frame[f"classification_{side}"] = ids.map(details["classification"]).mask(
                uncertain, title.CLASS_UNCLASSIFIED
            )
            frame[f"outside_census_{side}"] = ids.map(details[outside])
        old, new = frame["classification_before"], frame["classification_after"]
        frame = frame[old.notna() | new.notna()].copy()
        qualified = old.eq(positive) | new.eq(positive)
        unknown = old.eq(title.CLASS_UNCLASSIFIED) | new.eq(title.CLASS_UNCLASSIFIED)
        frame["impacted_minority"] = (
            (frame["impacted"] & qualified)
            .astype("boolean")
            .mask(frame["impacted"] & unknown & ~qualified)
        )
        filename = f"title_vi_{name}.csv"
        frame.to_csv(args.out / filename, index=False, encoding="utf-8-sig")
        notes.append(
            f"- [Review {name}]({filename}) · {old.eq(positive).sum()} {description} before, "
            f"{new.eq(positive).sum()} after. {frame['impacted_minority'].sum()} changed "
            "and qualified in at least one feed."
        )
    return "\n".join(notes)


def classify(
    args: argparse.Namespace,
    settings: dict,
    layer: Path,
    blocks: gpd.GeoDataFrame,
    fields: dict[str, list[str]],
    networks: dict[str, Network],
    baseline: gpd.GeoSeries,
    stop_dir: Path,
    route_dir: Path,
    acs_data: AcsBlockGroups | None = None,
) -> str:
    """Hold the service-area benchmark fixed for the two monitoring screens."""
    from scripts.service_coverage import gtfs_service_demographics_gpd as coverage
    from scripts.service_coverage import title_vi_minority_classifier_gpd as title

    if any(network.frequencies for network in networks.values()):
        raise ValueError("Expand frequency templates before weighting route miles by trips.")
    geo = (
        "GEOID"
        if acs_data is not None
        else next((c for c in ("GEOID20", "FIPS") if c in blocks), None)
    )
    if not geo:
        raise ValueError("The block layer needs GEOID20 or FIPS for Title VI.")
    pop, minority = fields["population"][0], fields["minority_population"][0]
    if pop not in blocks or minority not in blocks:
        raise ValueError("Supply both total population and the minority count.")
    counts = coverage.validated_counts(blocks, pop, what="Title VI")
    people = coverage.validated_counts(blocks, minority, what="Title VI")
    if (people > counts + 0.5).any():
        raise ValueError("A minority count exceeds its block population.")
    root = args.out / "title_vi"
    root.mkdir()
    reference = settings["reference"]
    if reference is None:
        reference = root / "before_coverage.gpkg"
        baseline.to_file(reference, driver="GPKG", index=False)
    results = {}
    for side, feed in networks.items():
        results[side] = title.run(
            gtfs_path=feed.path,
            census_blocks_path=layer,
            acs_data=acs_data,
            output_dir=root / side,
            block_id_field=geo,
            population_field=pop,
            minority_field=minority,
            geography_level=settings["geography"],
            service_area_method="polygon",
            service_area_path=reference,
            buffer_miles=settings["radius_miles"],
            service_ids=feed.services,
            projected_crs=baseline.crs.to_string(),
        )
    share = results["before"]["routes"]["service_area_share_minority"].iloc[0]
    source = "agency polygon" if settings["reference"] else "before network buffer"
    return (
        f"Both feeds use the {source} ({share:.2%} minority residents). "
        "A route qualifies when at least one-third of trip-weighted revenue miles "
        "fall in predominantly minority areas. Stops are tagged by their surrounding area. "
        "These are monitoring flags. "
        "They do not establish disparate impact or disproportionate burden.\n\n"
        + paired_tags(args, stop_dir, route_dir, networks, results)
        + "\n\nBlank tags indicate no active service. The comparison marks features "
        "extending outside the Census layer as unclassified."
    )


def compare_coverage(
    args: argparse.Namespace,
    settings: dict,
    stop_dir: Path,
    route_dir: Path,
    eligible: dict[str, set[str]] | None,
) -> str:
    """Use the base demographics analysis for each feed with a common source and CRS."""
    import geopandas as gpd
    from shapely.errors import GEOSException

    from scripts.service_coverage import gtfs_service_demographics_gpd as coverage
    from scripts.service_coverage import title_vi_minority_classifier_gpd as title

    layer = census_layer(args, settings)
    acs_data = None
    if layer.is_dir():
        year = str(settings.get("acs_end_year") or title.ACS_END_YEAR)
        if not year.isdecimal() or len(year) != 4:
            raise ValueError("title_vi_acs_end_year must be a four-digit end year.")
        acs_data = title.read_acs_block_groups(layer, int(year))
        settings["source_fingerprint"] = acs_data.fingerprint
        settings["census_vintage"] = acs_data.vintage
        settings["census_files"] = acs_data.source
    else:
        settings["source_fingerprint"] = title.file_fingerprint(layer)
    with TemporaryDirectory(prefix="title-vi-") as temp:
        networks = {
            side: passenger_network(getattr(args, side), Path(temp) / f"{side}.zip")
            for side in SIDES
        }
        crs = gpd.GeoSeries(
            pd.concat([n.points.geometry for n in networks.values()])
        ).estimate_utm_crs()
        settings["projection"] = crs.to_string()
        settings["active_services"] = {k: n.services for k, n in networks.items()}
        radius = settings["radius_miles"]
        source = (
            acs_data.layer
            if acs_data is not None
            else title.read_polygon_layer(layer, "demographics")
        )
        blocks = source.to_crs(crs)
        for col in ("GEOID20", "FIPS"):
            if col in blocks:
                if title.normalize_geoids(blocks[col]).duplicated().any():
                    raise ValueError(f"Duplicate {col} counts would inflate coverage estimates.")
                break
        cutoff = settings["low_income_cutoff"]
        fields = count_fields(blocks, cutoff)
        blocks = coverage.prepare_source_areas(blocks)
        requested = [name for group in fields.values() for name in group if name in blocks]

        def analyze(
            selected: dict[str, set[str]] | None = None,
        ) -> dict[str, NetworkResult | None]:
            results: dict[str, NetworkResult | None] = {}
            for side, feed in networks.items():
                stops = feed.points
                if selected is not None:
                    stops = stops[stops["stop_id"].isin(selected[side])]
                result = coverage.analyze_network(
                    stops.to_crs(crs),
                    blocks,
                    requested,
                    method="stop_buffer",
                    buffer_distance_mi=radius,
                    large_buffer_distance_mi=radius,
                    stop_ids_large_buffer=[],
                    allow_partial=True,
                )
                if result is None and not stops.empty:
                    raise ValueError(f"Could not build the {side} service area.")
                results[side] = result
            return results

        def export(results: dict[str, NetworkResult | None], minimum: str | None = None) -> str:
            estimates, notes = compare_totals(blocks, results, fields)
            filename = "demographics_min_daily_trips.csv" if minimum else "demographics.csv"
            estimates["low_income_cutoff"] = cutoff
            if minimum:
                estimates["min_daily_trips"] = minimum
                estimates["weekday"] = args.weekday
            estimates.to_csv(args.out / filename, index=False, encoding="utf-8-sig")
            report = report_table(estimates, radius, cutoff, filename, minimum, args.weekday)
            return "\n\n".join([report, *notes])

        full = analyze()
        summary = export(full)
        baseline = full["before"]
        if baseline is None:
            raise ValueError("No active passenger stops in the before network.")
        notes = []
        if acs_data is not None:
            notes.append(f"Population and minority estimates use {acs_data.vintage} block groups.")
        if (
            "hh_source" not in blocks
            and "HOUSING20" in blocks
            and "total_hh" in blocks
            and blocks["HOUSING20"].eq(blocks["total_hh"]).all()
        ):
            notes.append(
                "**Check household inputs.** Household counts equal all housing units. "
                "Verify occupied units with block-level H9 before citing them."
            )
        if eligible is not None:
            try:
                notes.append(export(analyze(eligible), args.settings["min_daily_trips"]))
            except (ValueError, GEOSException) as exc:
                notes.append(f"**Skipped coverage at the daily trip minimum.** {exc}")
        try:
            screen = classify(
                args,
                settings,
                layer,
                blocks,
                fields,
                networks,
                baseline.service_area.geometry,
                stop_dir,
                route_dir,
                acs_data,
            )
        except (OSError, ValueError, KeyError, RuntimeError, GEOSException) as exc:
            logging.warning("Title VI screening skipped. %s", exc)
            screen = f"**Skipped Title VI screening.** {exc}"
        return "\n\n".join([summary, *notes, "## Title VI monitoring", screen])


def demographic_review(
    args: argparse.Namespace,
    original: argparse.Namespace,
    stop_dir: Path,
    route_dir: Path,
    eligible: dict[str, set[str]] | None = None,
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
                "\nDemographics and Title VI skipped. Supply an ACS folder or joined Census layer "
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
            "geography": cfg.get("title_vi_geography") or "block_group",
            "acs_end_year": cfg.get("title_vi_acs_end_year"),
        }
        from shapely.errors import GEOSException

        try:
            return compare_coverage(args, original.coverage, stop_dir, route_dir, eligible)
        except GEOSException as exc:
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
        help="Map stop coverage at this radius and compare route lines unless disabled",
    )
    parser.add_argument(
        "--linear-diff",
        action=argparse.BooleanOptionalAction,
        default=LINEAR_DIFF,
        help="Compare route lines across both GTFS feeds. Enabled with --buffer-miles by default.",
    )
    parser.add_argument(
        "--route-shapes",
        type=Path,
        default=ROUTE_SHAPES,
        help="Also check proposed GTFS against agency route lines (.shp, directory or ZIP)",
    )
    parser.add_argument(
        "--shp-route-field",
        default=SHP_ROUTE_FIELD,
        help="Field matching route_short_name. Omit for files named by route.",
    )
    parser.add_argument(
        "--demographics",
        type=Path,
        default=DEMOGRAPHICS,
        help="ACS block-group folder or joined Census layer. Overrides profile Census paths.",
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
    if any(stops[f"{side}_inventory_routes"] is None for side in SIDES):
        raise ValueError("Route context unavailable. Check the stop log for broken references.")
    try:
        findings, eligible = service_review(args, stop_book, route_book)
        major_schedules = routes["schedule_major_count"]
    except Unavailable as exc:
        eligible = None
        findings = (
            f"**Skipped weekday stop impacts and GIS.** {exc} "
            "Disregard schedule counts in the route workbook."
        )
        major_schedules = "unavailable"
        logging.warning(findings)
    warnings = "".join(f"\n\n- {warning}" for warning in stops["warnings"])
    alignments = []
    if args.linear_diff:
        alignments.append(alignment_review(args))
    if args.route_shapes:
        alignments.append(alignment_review(args, reference=True))
    line_report = "".join(f"\n{section}\n" for section in alignments)
    demographics = demographic_review(
        args, original, args.out / stop_book.parent, args.out / route_book.parent, eligible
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
- Major alignment changes by stop set {routes["alignment_major_count"]}
- Major schedule changes {major_schedules}

[Inspect route details]({route_book.as_posix()}) for minor changes and other flags.
Categories can overlap. This screen does not measure ridership or establish operating feasibility.
{line_report}{demographics}
"""


def main(argv: Sequence[str] | None = None) -> int:
    """Run both checks and publish the review only when both succeed."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    if not all((args.before, args.after, args.out)):
        logging.error("Set --before, --after and --out. See --help for details.")
        return 2
    if args.linear_diff is None:
        args.linear_diff = args.buffer_miles is not None
    if args.route_shapes:
        args.route_shapes = Path(args.route_shapes).expanduser().resolve()
    elif args.shp_route_field:
        logging.error("--shp-route-field requires --route-shapes.")
        return 2
    if args.buffer_miles is not None and (
        not math.isfinite(args.buffer_miles) or args.buffer_miles <= 0
    ):
        logging.error("--buffer-miles must be a positive, finite distance.")
        return 2
    args.before, args.after, args.out = (
        Path(p).resolve() for p in (args.before, args.after, args.out)
    )
    sources = (args.before, args.after, args.route_shapes)
    if any(path == args.out or path in args.out.parents for path in sources if path):
        logging.error("Choose an output folder outside the input feeds and reference layers.")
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
            rules = [
                f"- {label}: ≥ {args.settings[key]}{unit}"
                for key, (label, unit) in planning.TITLE_VI_THRESHOLDS.items()
                if args.settings[key]
            ]
            if rules:
                report += (
                    "\n\n## Title VI policy thresholds\n\n"
                    "For reference only. This review does not apply these tests.\n\n"
                    + "\n".join(rules)
                    + "\n"
                )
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
