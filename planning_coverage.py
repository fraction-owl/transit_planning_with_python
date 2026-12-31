"""Monthly passenger coverage worker. Run through run_planning_tools.py.

Calendar selection is shared across backends. Keep GIS dependencies in the
runner's selected child environment. Planning footprints and the optional
Title VI monitoring screen are independent jobs.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional

import pandas as pd

import run_planning_tools as runner
from scripts.stop_analysis.gtfs_route_diff import expand_service_active_dates

METRICS = {
    "residents": ("total_pop", "total_pop"),
    "minority_residents": ("minority", "minor_pop"),
    "households": ("total_hh", "total_hh"),
    "low_income_households": ("low_income", "loinc_hh"),
    "jobs": ("tot_empl", "all_jobs"),
}


def active_services(feed: Path, period: list[str]) -> dict[str, set[date]]:
    """Apply additions and removals before narrowing service to the reporting window."""
    files = runner.names(feed)
    start, end = (datetime.strptime(d, "%Y%m%d").date() for d in period)
    if (end - start).days > 1830:
        raise ValueError("Set a coverage reporting period of at most five years.")

    def calendar(name: str) -> Optional[pd.DataFrame]:
        if name not in files:
            return None
        with runner.table(feed, name) as reader:
            return pd.DataFrame(list(reader), columns=pd.Index(reader.fieldnames or []))

    active = expand_service_active_dates(
        calendar("calendar.txt"), calendar("calendar_dates.txt"), today=start + (end - start) // 2
    )
    return {sid: {d for d in dates if start <= d <= end} for sid, dates in active.items()}


def passenger_calls(feed: Path, config: dict) -> tuple[set[str], set[str], set[str]]:
    """Return active service IDs, passenger trip IDs and served stop IDs."""
    active = active_services(feed, config["period"])
    selected = set(config.get("services", []))
    if selected:
        active = {sid: dates for sid, dates in active.items() if sid in selected}
    excluded = set(config["excluded"])
    trips = {
        r["trip_id"]: r["service_id"]
        for r in runner.rows(feed, "trips.txt", "route_id trip_id service_id")
        if r["route_id"] not in excluded and active.get(r["service_id"])
    }
    missing = set(trips)
    stops: set[str] = set()
    passenger: set[str] = set()
    for row in runner.rows(feed, "stop_times.txt", "trip_id stop_id"):
        trip = row["trip_id"]
        if trip not in trips:
            continue
        missing.discard(trip)
        if row.get("pickup_type") == row.get("drop_off_type") == "1":
            continue
        stops.add(row["stop_id"])
        passenger.add(trip)
    if missing:
        raise ValueError(f"{len(missing)} active trips lack stop times.")
    if not stops:
        raise ValueError("No passenger stops. Check the service selection and reporting dates.")
    return {trips[t] for t in passenger}, passenger, stops


def served_stops(feed: Path, calls: set[str]) -> pd.DataFrame:
    """Validate coordinates for every passenger stop in this one selection."""
    stops = pd.DataFrame(
        r
        for r in runner.rows(feed, "stops.txt", "stop_id stop_name stop_lon stop_lat")
        if r["stop_id"] in calls
    )
    if len(stops) != len(calls) or not stops["stop_id"].is_unique or "" in calls:
        raise ValueError("Missing or duplicate served stop IDs.")
    for col, bound in (("stop_lat", 90), ("stop_lon", 180)):
        stops[col] = pd.to_numeric(stops[col])
        if not stops[col].between(-bound, bound).all():
            raise ValueError(f"Invalid served stop {col}.")
    return stops


def summarize(config: dict, stops: pd.DataFrame, totals: dict[str, int], share: float) -> None:
    """Publish a single result. Distinguish missing data from measured zeroes."""
    if not 0 <= share <= 1.0001:
        raise ValueError("Check overlapping or invalid demographic polygons.")
    status = "covered"
    if share < 0.9999:
        status = "partial" if share else "no_overlap"
        logging.warning(
            "Demographic polygons cover %.2f%% of the buffer. Check missing geography.", 100 * share
        )
        if not share:
            totals = {}
    row = {
        "status": status,
        "stop_count": len(stops),
        **{k: totals.get(k) for k in METRICS},
        "layer_coverage_pct": min(100.0, round(share * 100, 5)),
        "buffer_miles": config["radius"],
        "period_start": config["period"][0],
        "period_end": config["period"][1],
        "service_ids": "|".join(config["active_services"]),
        "income_definition": config["income"] if "low_income_households" in totals else "",
        "unavailable": ", ".join(k for k in METRICS if k not in totals),
    }
    dest = Path(config["output"])
    stops[["stop_id", "stop_name", "stop_lat", "stop_lon"]].to_csv(
        dest / "coverage_stops.csv", index=False, encoding="utf-8-sig"
    )
    pd.DataFrame([row]).to_csv(dest / "coverage_summary.csv", index=False, encoding="utf-8-sig")


def prepare_income(layer: Any, config: dict) -> None:
    """Honor explicit band edges and withhold unverifiable prepared counts."""
    from scripts.service_coverage import gtfs_service_demographics_gpd as gis

    cutoff = config["cutoff"]
    if not cutoff:
        if "cutoff_usd" in layer:
            values = pd.to_numeric(layer.cutoff_usd, errors="coerce")
            if not values.empty and values.eq(values.iloc[0]).all() and values.iloc[0] > 0:
                config["income"] = f"under {values.iloc[0]:g} USD (source)"
            elif len(values.dropna().unique()) > 1:
                logging.warning("Mixed income cutoffs. Supply one cutoff and matching bands.")
                if "low_income" in layer:
                    del layer["low_income"]
        return
    limits = runner.INCOME_LIMITS
    bands = ["sub_10k"] + [f"{lo // 1000}k_{hi // 1000}k" for lo, hi in zip(limits, limits[1:])]
    needed = bands[: limits.index(cutoff) + 1]
    if set(needed) <= set(layer.columns):
        try:
            layer["low_income"] = sum(
                gis.validated_counts(layer, col, what="Income") for col in needed
            )
        except gis.AllocationInputError as exc:
            logging.warning("Withholding low-income households: %s", exc)
            if "low_income" in layer:
                del layer["low_income"]
            return
    elif (
        "cutoff_usd" not in layer
        or not pd.to_numeric(layer.cutoff_usd, errors="coerce").eq(cutoff).all()
    ):
        logging.warning(
            "Cannot verify low-income counts. Supply B19001 bands or matching cutoff_usd."
        )
        if "low_income" in layer:
            del layer["low_income"]
        return
    config["income"] = f"under {cutoff} USD"


def route_residents(config: dict, points: Any, layer: Any) -> None:
    """Allocate a separate dissolved passenger footprint per route using the planning layer."""
    from collections import defaultdict

    from scripts.service_coverage import gtfs_service_demographics_gpd as gis

    if "total_pop" not in layer:
        logging.warning("No total_pop for route profiles.")
        return
    feed = Path(config["gtfs"])
    trips = {
        r["trip_id"]: r["route_id"]
        for r in runner.rows(feed, "trips.txt", "route_id trip_id service_id")
        if r["service_id"] in config["active_services"] and r["route_id"] not in config["excluded"]
    }
    stops: dict[str, set[str]] = defaultdict(set)
    for row in runner.rows(feed, "stop_times.txt", "trip_id stop_id"):
        if (
            row["trip_id"] in trips
            and not row.get("pickup_type") == row.get("drop_off_type") == "1"
        ):
            stops[trips[row["trip_id"]]].add(row["stop_id"])
    results = []
    for index, (route, ids) in enumerate(sorted(stops.items()), 1):
        subset = points.loc[points.stop_id.isin(ids)]
        result = gis.analyze_network(
            subset,
            layer,
            ["total_pop"],
            method="stop_buffer",
            allow_partial=True,
            buffer_distance_mi=config["radius"],
            large_buffer_distance_mi=config["radius"],
            stop_ids_large_buffer=[],
        )
        if result is None:
            raise ValueError(f"Cannot build service area for {route}")
        share = result.clipped.geometry.area.sum() / result.service_area.geometry.area.sum()
        pop = result.totals.get("synthetic_total_pop")
        count = round(pop) if share and pop is not None and not result.field_errors else None
        status = "Unavailable" if count is None else "Partial" if share < 0.9999 else "Covered"
        results.append(
            dict(route_id=route, residents=count, layer_pct=round(100 * share, 4), status=status)
        )
        if index % 20 == 0:
            logging.info("Allocated residents for %d of %d routes.", index, len(stops))
    pd.DataFrame(results).to_csv(Path(config["output"]) / "route_residents.csv", index=False)


def geopandas_coverage(config: dict, stops: pd.DataFrame, argv: list[str]) -> None:
    """Reuse the network allocator and retain the detailed spreadsheet and GIS export."""
    import geopandas as gpd

    from scripts.service_coverage import gtfs_service_demographics_gpd as gis

    args = gis.parse_args(argv)
    dest = Path(config["output"])
    crs = gis.validate_projected_crs(args.crs_epsg)
    layer = gis.apply_fips_filter(gpd.read_file(args.demographics_shp), args.fips).to_crs(crs)
    prepare_income(layer, config)
    layer = gis.prepare_source_areas(layer)
    columns = gis.available_synthetic_fields(layer, gis.SYNTHETIC_FIELDS)
    fields = {k: v[0] for k, v in METRICS.items() if v[0] in columns}
    xy = gpd.points_from_xy(stops.stop_lon, stops.stop_lat, crs=4326)
    points = gpd.GeoDataFrame(stops)
    points.set_geometry(xy, inplace=True)
    points = points.to_crs(crs)
    radius = config["radius"]
    result = gis.analyze_network(
        points,
        layer,
        columns,
        allow_partial=True,
        method="stop_buffer",
        buffer_distance_mi=radius,
        large_buffer_distance_mi=radius,
        stop_ids_large_buffer=[],
    )
    if result is None:
        raise ValueError("Cannot build the network buffer.")
    for field, error in result.field_errors.items():
        logging.warning("Withholding %s: %s", field, error)
    clipped = result.clipped
    area = clipped.geometry.area.sum()
    if area and area > clipped.geometry.union_all().area * 1.0001:
        raise ValueError("Overlapping demographic polygons would double count coverage.")
    totals = {k: int(round(v)) for k, v in result.totals.items()}
    values = {
        k: totals["synthetic_" + col] for k, col in fields.items() if "synthetic_" + col in totals
    }
    if "hh_source" in clipped and clipped["hh_source"].eq("HOUSING20").any():
        values.pop("households", None)
        logging.warning("Housing units may include vacancies. Supply occupied households.")
        totals.pop("synthetic_total_hh", None)
    if area:
        clipped.to_file(dest / "all_routes_service_buffer_data.shp", index=False)
        gis.export_summary_to_excel(totals, str(dest / "all_routes_service_buffer_data.xlsx"))
    summarize(config, stops, values, area / result.service_area.geometry.area.sum())
    if config.get("by_route"):
        route_residents(config, points, layer)
    if args.express_routes and args.express_origin_advisory:
        try:
            feed = Path(config["gtfs"])
            trips = pd.DataFrame(
                r
                for r in runner.rows(feed, "trips.txt", "trip_id")
                if r["service_id"] in config["active_services"]
                and r["route_id"] in args.express_routes
                and r["route_id"] not in config["excluded"]
            )
            if not trips.empty:
                ids = set(trips.trip_id)
                stop_ids = set(stops.stop_id)
                calls = pd.DataFrame(
                    r
                    for r in runner.rows(feed, "stop_times.txt", "trip_id stop_id")
                    if r["trip_id"] in ids
                    and r["stop_id"] in stop_ids
                    and not r.get("pickup_type") == r.get("drop_off_type") == "1"
                )
                routes = pd.DataFrame(runner.rows(feed, "routes.txt", "route_id"))
                gis.suggest_express_origin_stops(
                    trips,
                    calls,
                    routes,
                    stops,
                    layer,
                    express_route_ids=set(args.express_routes),
                    buffer_distance_mi=radius,
                    jobs_field=args.express_origin_jobs_field,
                    threshold=args.express_origin_jobs_threshold,
                    output_dir=str(dest),
                )
        except Exception as exc:
            logging.warning("Express-origin advisory failed: %s", exc)
    if (
        not gis.write_run_log(
            dest,
            effective_settings=gis.format_settings(list(config.items())),
            fingerprints=gis.input_fingerprints(
                config["gtfs"], str(args.demographics_shp), None, id_files=[]
            ),
        )
        and gis.REQUIRE_RUN_LOG
    ):
        raise RuntimeError("Could not write coverage log.")


def arcpy_coverage(config: dict, stops: pd.DataFrame, options: dict) -> None:
    """Allocate the same passenger stops using the ArcGIS working layer."""
    from scripts.service_coverage import gtfs_service_demographics_arcpy as gis

    arc = gis.arcpy
    source = options["DEMOGRAPHICS_FC"]
    if source.lower().endswith(".gpkg"):
        with arc.EnvManager(workspace=source):
            layers = arc.ListFeatureClasses()
        if not layers or len(layers) != 1:
            raise ValueError("Expected one demographics feature class in " + source)
        source = options["DEMOGRAPHICS_FC"] = str(Path(source) / layers[0])
    for key, value in options.items():
        setattr(gis, key, value)
    available = gis.resolved_clipped_fields(source)
    if not available:
        raise ValueError("No ArcPy coverage fields found. Check POP_TOT and MINOR_CNT.")
    fields = {key: pair[1] for key, pair in METRICS.items() if pair[1] in available}
    cutoff = config["cutoff"]
    if cutoff and "low_income_households" in fields:
        column = gis._resolve_field(source, "cutoff_usd")
        verified = False
        if column:
            with arc.da.SearchCursor(source, [column]) as cursor:
                verified = all(value == cutoff for (value,) in cursor)
        if verified:
            config["income"] = f"under {cutoff} USD"
        else:
            fields.pop("low_income_households")
            logging.warning("Cannot verify HH_LOWINC. Supply matching cutoff_usd metadata.")
    gis.SERVICE_IDS_TO_INCLUDE = config["active_services"]
    with gis._coverage_workspace() as workspace:
        working = gis.prepare_working_demographics(source)

        try:
            layer = gis._points_layer_from_stops_df(stops)
            dissolved = str(Path(workspace) / "network_area")
            clipped = str(Path(workspace) / "network_clip")
            totals, _ = gis._process_service_area_from_stops_layer(
                layer,
                gis.RUN_TAG,
                export_final=False,
                final_export_target=gis.FINAL_EXPORT_TARGET,
                demographics_fc=working,
                buffered_path=str(Path(workspace) / "network_buffer"),
                dissolved_path=dissolved,
                clipped_path=clipped,
            )
            footprint = gis._geom_area_m2(dissolved)
            area = gis._geom_area_m2(clipped)
            if not footprint or area is None:
                raise ValueError("Cannot measure ArcGIS layer coverage.")
            if area:
                union = str(Path(workspace) / "network_union")
                arc.management.Dissolve(clipped, union)
                unique = gis._geom_area_m2(union)
                if not unique or area > unique * 1.0001:
                    raise ValueError("Check overlapping demographic polygons.")
                if "loinc_hh" in available and "low_income_households" not in fields:
                    arc.management.DeleteField(clipped, ["loinc_hh"])
                gis.export_final_copy(clipped, gis.FINAL_EXPORT_TARGET, gis.RUN_TAG)
            summarize(
                config, stops, {k: totals[col] for k, col in fields.items()}, area / footprint
            )
        finally:
            gis._PREPARED_WORKING_FCS.discard(working)
            gis._delete_temporary(working)
    if not gis.write_run_record(None, []) and gis.REQUIRE_RUN_LOG:
        raise RuntimeError("Could not write ArcPy coverage log.")


def monitoring(feed: Path, config: dict) -> None:
    """Run the separate classifier against its own reference area and Census source."""
    active, trips, _ = passenger_calls(feed, config)
    if config.get("backend") == "arcpy":
        from scripts.service_coverage import title_vi_minority_classifier_arcpy as native

        native.run(config, active, trips, runner.rows)
        return

    from scripts.service_coverage import title_vi_minority_classifier_gpd as title

    fields = {}
    census = Path(config["census"])
    if census.suffix.lower() in {".shp", ".gpkg"} and census.is_file():
        import geopandas as gpd

        from scripts.service_coverage.title_vi_minority_classifier_arcpy import census_fields

        fields = census_fields(gpd.read_file(census, rows=1).columns)

    with TemporaryDirectory() as tmp:
        filtered = Path(tmp) / "passenger.zip"
        inv = runner.Inventory(
            runner.Feed(),
            excluded=config["excluded"],
            omit_trips={
                row["trip_id"]
                for row in runner.rows(feed, "trips.txt", "trip_id")
                if row["trip_id"] not in trips
            },
        )
        runner.schedule_tables(feed, inv, filtered, ("shapes.txt",), passenger_calls_only=True)
        title.run(
            gtfs_path=filtered,
            output_dir=Path(config["output"]),
            census_blocks_path=Path(config["census"]),
            acs_end_year=config["year"],
            geography_level=config["geography"],
            service_area_method="polygon",
            service_area_path=Path(config["area"]),
            service_ids=sorted(active),
            routes_to_exclude=[],
            projected_crs=config["crs"],
            census_vintage=config.get("vintage", ""),
            area_threshold=config.get("area_threshold"),
            stop_routes=config.get("stop_routes", []),
            block_id_field=fields.get("block_id_field"),
            population_field=fields.get("population_field"),
            minority_field=fields.get("minority_field"),
        )


def main() -> int:
    """Dispatch the private worker from the runner's audited command."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    config = json.loads(sys.argv[1])
    feed = Path(config["gtfs"])
    if config["job"] == "title_vi":
        monitoring(feed, config)
        return 0
    active, _, calls = passenger_calls(feed, config)
    config["active_services"] = sorted(active)
    stops = served_stops(feed, calls)
    if config["backend"] == "gpd":
        geopandas_coverage(config, stops, sys.argv[2:])
    else:
        arcpy_coverage(config, stops, json.loads(sys.argv[2]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
