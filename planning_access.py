"""Join workplace counts at the monthly population geography before clipping.

The runner supplies full population polygons. Keep identifiers as text, roll
finer counts up by Census GEOID and reuse one set of area fractions per zone.
GIS dependencies belong only in the selected child process.
"""

from __future__ import annotations

import csv
import logging
import math
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

EMPLOYMENT = ("tot_empl", "emp_tot", "c000")
POPULATION = ("total_pop", "pop_tot")
FULL = 0.9999
LEVELS = {11: "tract", 12: "block group", 15: "block"}


def id_field(names: Iterable[str]) -> str:
    """Prefer a full identifier over a county FIPS column."""
    fields = {name.lower(): name for name in names}
    for label in ("geoid20", "geoid", "geoid10", "w_geocode", "geo_id", "fips"):
        if label in fields:
            return fields[label]
    raise ValueError("Supply a Census GEOID for each population area and employment row.")


def geoids(values: Iterable[Any], label: str) -> tuple[list[str], int]:
    """Reject missing digits, mixed geographies and repeated full polygons."""
    ids = [str(v).strip().split("US")[-1] for v in values]
    widths = {len(v) for v in ids}
    if (
        len(widths) != 1
        or not widths.issubset(LEVELS)
        or not all(v.isascii() and v.isdecimal() for v in ids)
    ):
        raise ValueError(
            f"{label} needs uniform 11-, 12- or 15-digit Census GEOIDs. Keep leading zeros."
        )
    if len(set(ids)) != len(ids):
        raise ValueError(f"Duplicate GEOIDs in {label}. Supply one count per Census area.")
    return ids, widths.pop()


def workplace_counts(path: Path, areas: Iterable[Any], config: dict) -> dict[str, int]:
    """Aggregate a complete, single-vintage table to the actual planning geometry."""
    targets, width = geoids(areas, "demographics")
    jobs = pd.read_csv(path, dtype=str, encoding="utf-8-sig", keep_default_na=False)
    source, size = geoids(jobs[id_field(jobs.columns)], str(path))
    if size < width:
        raise ValueError(f"{path} has coarser employment geography than the population layer.")
    field = find_field(jobs.columns, EMPLOYMENT)
    if not field or not jobs[field].str.fullmatch("[0-9]+").all():
        raise ValueError(f"Expected nonnegative whole jobs in C000, EMP_TOT or tot_empl in {path}.")
    year_field = find_field(jobs.columns, ("jobs_year",))
    year = vintage(jobs[year_field]) if year_field else ""
    totals: dict[str, int] = {}
    for key, n in zip(source, jobs[field]):
        area = key[:width]
        totals[area] = totals.get(area, 0) + int(n)
    missing = set(targets) - totals.keys()
    if missing:
        raise ValueError(
            f"{path} lacks {len(missing)} population GEOIDs including {sorted(missing)[:5]}. "
            "Include verified zeros and check Census vintages."
        )
    kept = {k: totals[k] for k in targets}
    logging.info(
        "Matched %d %s polygons to %s jobs in %s. Ignored %d areas outside the layer.",
        len(kept),
        LEVELS[width],
        f"{sum(kept.values()):,}",
        path,
        len(totals) - len(kept),
    )
    config.update(jobs_geography=LEVELS[width], jobs_year=year)
    return kept


def join_jobs(layer: Any, config: dict) -> None:
    """Attach counts to full polygons before preparation or any spatial selection."""
    path = config.get("employment_csv")
    if path:
        if "tot_empl" in layer:
            raise ValueError("Choose embedded jobs or employment_csv. Both were supplied.")
        field = id_field(layer.columns)
        totals = workplace_counts(Path(path), layer[field], config)
        layer["tot_empl"] = [totals[str(v).strip().split("US")[-1]] for v in layer[field]]
    elif "tot_empl" in layer:
        year_field = find_field(layer.columns, ("jobs_year",))
        config.update(
            jobs_geography="population layer",
            jobs_year=vintage(layer[year_field]) if year_field else "",
        )


def find_field(names: Iterable[str], aliases: tuple[str, ...]) -> str:
    """Require unambiguous count fields regardless of driver capitalization."""
    matches = [name for name in names if name.lower() in aliases]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous count columns {matches}. Keep one of {aliases}.")
    return next(iter(matches), "")


def vintage(values: Iterable[Any]) -> str:
    """Never infer a jobs vintage from the GTFS period or the file name."""
    years = {str(v).removesuffix(".0") for v in values}
    if not years:
        return ""
    if len(years) != 1 or not all(len(y) == 4 and y.isdecimal() for y in years):
        raise ValueError("Supply a single four-digit jobs_year across all employment polygons.")
    return years.pop()


def measure(value: float | None, share: float) -> tuple[int | None, float, str]:
    """Report missing geography separately from valid zero counts."""
    if not 0 <= share <= 1.0001:
        raise ValueError("Invalid layer coverage. Check for overlapping polygons.")
    pct = min(100.0, round(100 * share, 5))
    if not share or value is None:
        return None, pct, "Unavailable"
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid covered count.")
    return round(value), pct, "Covered" if share >= FULL else "Partial"


def employment(value: float | None = None, share: float = 0, year: str = "") -> dict:
    """Withhold an incomplete employment estimate without suppressing population."""
    count, _, status = measure(value, share)
    return dict(
        jobs=count if status == "Covered" else None,
        jobs_status=status,
        jobs_year=year,
    )


def route_row(route: str, value: float | None, share: float, jobs: dict) -> dict:
    """Report the common mapped fraction and availability of each measure."""
    count, pct, status = measure(value, share)
    return dict(route_id=route, residents=count, layer_pct=pct, status=status, **jobs)


def write_routes(dest: Path, rows: list[dict]) -> None:
    """Write the combined audit and retain the original four-column population table."""
    if not rows:
        return
    for name, fields in (("route_coverage", list(rows[0])), ("route_residents", list(rows[0])[:4])):
        with (dest / f"{name}.csv").open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    partial = sum(row["jobs_status"] == "Partial" for row in rows)
    if partial:
        logging.warning("Jobs withheld for %d partial footprints. See route_coverage.csv.", partial)


def canonical_fields(layer: Any) -> Any:
    """Map common prepared layer names to the GeoPandas allocator's count names."""
    rename = {}
    for fields in (POPULATION, EMPLOYMENT, ("minority", "minor_cnt")):
        name = find_field(layer.columns, fields)
        if name:
            rename[name] = fields[0]
    return layer.rename(columns=rename)


def gpd_clip(gis: Any, layer: Any, zone: Any, fields: list[str], label: str) -> tuple[dict, float]:
    """Reuse full-polygon denominators and withhold invalid metrics independently."""
    errors: dict[str, str] = {}
    pieces = gis.clip_and_calculate_synthetic_fields(
        layer, zone, fields, field_errors=errors, label=label
    )
    for field, error in errors.items():
        logging.warning("%s withholding %s. %s", label, field, error)
    area = pieces.geometry.area.sum()
    if area and area > pieces.geometry.union_all().area * 1.0001:
        raise ValueError(f"Overlapping polygons in {label} would double count coverage.")
    amounts = {
        name: float(pieces["synthetic_" + name].sum())
        for name in fields
        if name not in errors and "synthetic_" + name in pieces
    }
    return amounts, float(area / zone.geometry.area.sum())


def gpd_routes(
    config: dict,
    gis: Any,
    points: Any,
    layer: Any,
    routes: dict[str, set[str]],
) -> None:
    """Measure residents and jobs together within each route's passenger buffers."""
    year = config.get("jobs_year", "")
    has_jobs = "tot_empl" in layer
    rows = []
    fields = [k for k in ("total_pop", "tot_empl") if k in layer]
    for i, (rid, ids) in enumerate(sorted(routes.items()), 1):
        zone = gis.build_service_area_polygon(
            points.loc[points.stop_id.isin(ids)],
            method="stop_buffer",
            buffer_distance_mi=config["radius"],
            large_buffer_distance_mi=config["radius"],
            stop_ids_large_buffer=[],
            label=f"Route {rid}",
        )
        if zone is None:
            raise ValueError(f"Cannot build planning footprint for {rid}.")
        pop, region = gpd_clip(gis, layer, zone, fields, f"Route {rid}")
        result = employment(pop.get("tot_empl"), region, year) if has_jobs else employment()
        rows.append(route_row(rid, pop.get("total_pop"), region, result))
        if i % 20 == 0:
            logging.info("Allocated coverage for %d of %d routes.", i, len(routes))
    write_routes(Path(config["output"]), rows)


def prepare_arc_fields(arc: Any, working: str, config: dict) -> None:
    """Normalize only the private file-geodatabase copy used by the native allocator."""
    names = [f.name for f in arc.ListFields(working)]
    for aliases, target in (
        (POPULATION, "POP_TOT"),
        (("minority", "minor_cnt"), "MINOR_CNT"),
        (EMPLOYMENT, "EMP_TOT"),
    ):
        original = find_field(names, aliases)
        if original and original.upper() != target:
            arc.management.AlterField(working, original, target, target)
    path = config.get("employment_csv")
    if find_field(names, EMPLOYMENT):
        if path:
            raise ValueError("Choose embedded jobs or employment_csv. Both were supplied.")
        config.update(jobs_geography="population layer", jobs_year="")
        year = find_field(names, ("jobs_year",))
        if year:
            with arc.da.SearchCursor(working, [year]) as cursor:
                config["jobs_year"] = vintage(row[0] for row in cursor)
    elif path:
        key = id_field(names)
        with arc.da.SearchCursor(working, [key]) as cursor:
            totals = workplace_counts(Path(path), (row[0] for row in cursor), config)
        arc.management.AddField(working, "EMP_TOT", "DOUBLE")
        with arc.da.UpdateCursor(working, [key, "EMP_TOT"]) as cursor:
            for row in cursor:
                row[1] = totals[str(row[0]).strip().split("US")[-1]]
                cursor.updateRow(row)
