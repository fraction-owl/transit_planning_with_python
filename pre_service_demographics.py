"""Systemwide Census estimates and Title VI monitoring for run_pre_service_change.py.

The caller supplies passenger-only schedules and the route and stop comparisons.
Both networks use the same block counts, radius, projection and classification reference.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import geopandas as gpd
import pandas as pd
from shapely.errors import GEOSException

import run_planning_tools as planning
from scripts.service_coverage import gtfs_service_demographics_gpd as coverage
from scripts.service_coverage import title_vi_minority_classifier_gpd as title
from scripts.stop_analysis.gtfs_route_diff import expand_service_active_dates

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


@dataclass
class Network:
    """All active passenger stops and the corresponding classifier input."""

    path: Path
    points: gpd.GeoSeries
    routes: dict[str, set[str]]
    services: list[str]
    frequencies: bool


def network(path: Path, staging: Path) -> Network:
    """Include weekend and exception-only service, excluding pass-through calls."""
    files = planning.names(path)

    def calendar(name: str) -> pd.DataFrame | None:
        if name not in files:
            return None
        with planning.table(path, name) as reader:
            return pd.DataFrame(list(reader), columns=pd.Index(reader.fieldnames or []))

    active = expand_service_active_dates(calendar("calendar.txt"), calendar("calendar_dates.txt"))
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
    points = gpd.GeoSeries.from_xy(x, y, crs=4326)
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


def estimate(
    blocks: gpd.GeoDataFrame, areas: dict[str, gpd.GeoSeries], fields: dict[str, list[str]]
) -> tuple[pd.DataFrame, list[str]]:
    """Weight each original block once per footprint and preserve unknowns."""
    source = coverage.prepare_source_areas(blocks)
    fractions = {}
    layer_shares = {}
    notes = []
    for side, area in areas.items():
        clipped = coverage.clip_and_calculate_synthetic_fields(
            source, gpd.GeoDataFrame({"geometry": area}), [], label=side
        )
        covered = clipped.geometry.area.sum()
        if covered <= 0:
            raise ValueError(f"No Census polygons intersect the {side} network. Check the layer.")
        share = covered / area.area.sum()
        layer_shares[f"layer_coverage_pct_{side}"] = min(share, 1.0) * 100
        if share < 0.9999:
            notes.append(
                f"**Partial coverage.** The Census layer covers {share:.2%} of the "
                f"{side} buffer. Estimates include only the overlap."
            )
        if share > 1.0001 or covered > clipped.geometry.union_all().area * 1.0001:
            raise ValueError("Overlapping Census polygons. Check the input layer.")
        fractions[side] = clipped.loc[clipped["area_perc"] > 0, "area_perc"]
    weights = pd.DataFrame(fractions).fillna(0.0)
    intersecting = blocks.loc[weights.index]
    housing_proxy = "hh_source" in intersecting and intersecting["hh_source"].eq("HOUSING20").any()
    if housing_proxy:
        notes.append(
            "Some blocks use all housing units for allocation. Supply block-level H9 "
            "for household totals. Income bands may use housing-unit weights."
        )
    totals: dict[str, pd.Series] = {}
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
        try:
            counts = coverage.validated_counts(intersecting, names[0], what=metric)
            for name in names[1:]:
                counts = counts + coverage.validated_counts(intersecting, name, what=metric)
        except coverage.AllocationInputError as exc:
            row["note"] = str(exc)
            continue
        base = totals.get(PARENT_COUNTS.get(metric, ""))
        if base is not None and (counts > base + 0.5).any():
            row["note"] = (
                f"Counts exceed {PARENT_COUNTS[metric]}. Check geography and data vintages."
            )
            continue
        totals[metric] = counts
        if metric == "households" and housing_proxy:
            row["note"] = "Housing units include vacancies. Supply block-level H9."
            continue
        before, after = (float((counts * weights[side]).sum()) for side in SIDES)
        net = after - before
        row.update(before=before, after=after, net_change=net)
        if before:
            row["percent_change"] = 100 * net / before
        else:
            row["note"] = "Zero baseline. Percent change is undefined."
    return pd.DataFrame(estimates), notes


def report_table(estimates: pd.DataFrame, radius: float, cutoff: int | None) -> str:
    """Show estimates at display precision only. Never divide rounded results."""
    income = (
        f"Households under ${cutoff:,}" if cutoff else "Low-income households (source definition)"
    )
    labels = ["Population", "Minority population", "Households", income, "Jobs"]
    lines = [
        "## Systemwide demographic coverage",
        "",
        f"All active passenger service, including weekends. Within {radius:g} miles of any "
        "served stop, each block contributes in proportion to its covered area. Overlaps "
        "count once. These estimates describe proximity to service, regardless of frequency.",
        "",
        "| Measure | Before | After | Net change | Percent change |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    notes = []
    for label, row in zip(labels, estimates.itertuples()):
        values = []
        for value, fmt in zip(
            (row.before, row.after, row.net_change, row.percent_change),
            (",.1f", ",.1f", "+,.1f", "+.2f"),
        ):
            values.append("—" if pd.isna(value) else format(value, fmt))
        if pd.notna(row.percent_change):
            values[-1] += "%"
        lines.append("| " + " | ".join([label, *values]) + " |")
        if row.note:
            notes.append(f"- {label} — {row.note}")
    return "\n".join(
        ["", *lines, "", "[Download estimates](demographics.csv)", "", *notes]
    ).rstrip()


def paired_tags(
    args: argparse.Namespace,
    stop_dir: Path,
    route_dir: Path,
    networks: dict[str, Network],
    tags: dict[str, dict[str, pd.DataFrame]],
) -> str:
    """Join classifications by each feed's original ID, respecting comparison keys and rekeys."""
    routes = pd.read_csv(route_dir / "routes_overview.csv", dtype=str, keep_default_na=False)
    rekeys = {
        row.route_id_before: row.route_id_after
        for row in routes.itertuples()
        if row.route_id_before and row.route_id_after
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
) -> str:
    """Hold the service-area benchmark fixed for the two monitoring screens."""
    if any(network.frequencies for network in networks.values()):
        raise ValueError("Expand frequency templates before weighting route miles by trips.")
    geo = next((c for c in ("GEOID20", "FIPS") if c in blocks), None)
    if not geo:
        raise ValueError("The block layer needs GEOID20 or FIPS for Title VI.")
    pop, minority = fields["population"][0], fields["minority_population"][0]
    if pop not in blocks or minority not in blocks:
        raise ValueError("Supply both total population and the P9 minority count.")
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


def review(args: argparse.Namespace, settings: dict, stop_dir: Path, route_dir: Path) -> str:
    """Compare systemwide reach independently of the representative weekday screen."""
    layer = census_layer(args, settings)
    settings["source_fingerprint"] = title.file_fingerprint(layer)
    with TemporaryDirectory(prefix="title-vi-") as temp:
        networks = {
            side: network(getattr(args, side), Path(temp) / f"{side}.zip") for side in SIDES
        }
        crs = gpd.GeoSeries(pd.concat([n.points for n in networks.values()])).estimate_utm_crs()
        settings["projection"] = crs.to_string()
        settings["active_services"] = {k: n.services for k, n in networks.items()}
        radius = settings["radius_miles"]
        areas = {
            side: gpd.GeoSeries(
                [n.points.to_crs(crs).buffer(radius * 1609.344).union_all()]
            ).set_crs(crs)
            for side, n in networks.items()
        }
        blocks = title.read_polygon_layer(layer, "demographics").to_crs(crs)
        for col in ("GEOID20", "FIPS"):
            if col in blocks:
                if title.normalize_geoids(blocks[col]).duplicated().any():
                    raise ValueError(f"Duplicate {col} counts would inflate coverage estimates.")
                break
        cutoff = settings["low_income_cutoff"]
        fields = count_fields(blocks, cutoff)
        estimates, notes = estimate(blocks, areas, fields)
        estimates["low_income_cutoff"] = cutoff
        estimates.to_csv(args.out / "demographics.csv", index=False, encoding="utf-8-sig")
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
        summary = report_table(estimates, radius, cutoff)
        try:
            screen = classify(
                args,
                settings,
                layer,
                blocks,
                fields,
                networks,
                areas["before"],
                stop_dir,
                route_dir,
            )
        except (OSError, ValueError, KeyError, RuntimeError, GEOSException) as exc:
            logging.warning("Title VI screening skipped. %s", exc)
            screen = f"**Skipped Title VI screening.** {exc}"
        return "\n\n".join([summary, *notes, "## Title VI monitoring", screen])
