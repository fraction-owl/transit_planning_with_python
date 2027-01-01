"""Native ArcPy implementation of the monthly Title VI route and stop screen.

Use run_planning_tools.py with a prepared population layer and reference polygon.
The parent resolves service dates, passenger trips and route list entries. Only
the selected worker imports ArcPy. All geometry operations are read-only.

Typical usage
-------------
Run python run_planning_tools.py --only title_vi with a configured agency
profile to write the route, stop and Census area classifications.
"""

from __future__ import annotations

import csv
import logging
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

# CONFIGURATION
# === BEGIN CONFIG ===
TOLERANCE_FT = 100.0
PIECE_FT = 500.0
MILE_SHARE = 1 / 3
# === END CONFIG ===

DIGITS = {"block": 15, "block_group": 12, "tract": 11}
Reader = Callable[[Path, str, str], Iterator[dict[str, str]]]


def census_fields(names: Iterable[str]) -> dict[str, str]:
    """Resolve prepared Census field names for either monthly backend."""
    fields = {name.lower(): name for name in names}
    result = {}
    for key, aliases in (
        ("block_id_field", ("geoid20", "geoid", "fips")),
        ("population_field", ("total_pop", "pop_tot")),
        ("minority_field", ("minority", "minor_cnt")),
    ):
        match = next((fields[name] for name in aliases if name in fields), None)
        if not match:
            raise ValueError(f"Check title_vi_census for {' or '.join(aliases)}.")
        result[key] = match
    return result


def polygon_layer(arc: Any, path: str) -> str:
    """Resolve an unambiguous, georeferenced feature class without changing the workspace."""
    layer = path
    if Path(path).suffix.lower() == ".gpkg":
        with arc.EnvManager(workspace=path):
            names = arc.ListFeatureClasses()
        if not names or len(names) != 1:
            raise ValueError(f"Expected one feature layer in {path}.")
        layer = str(Path(path) / names[0])
    desc = arc.Describe(layer)
    if desc.shapeType != "Polygon" or desc.spatialReference.name in ("", "Unknown"):
        raise ValueError(f"Expected polygons with a known coordinate system in {path}.")
    return layer


def reference_area(arc: Any, path: str, crs: Any) -> Any:
    """Dissolve overlapping reference polygons in the measurement CRS."""
    area = None
    with arc.da.SearchCursor(polygon_layer(arc, path), ["SHAPE@"]) as rows:
        for (geom,) in rows:
            if not geom or not geom.area:
                raise ValueError(f"Empty reference geometry in {path}.")
            poly = geom.projectAs(crs)
            area = poly if area is None else area.union(poly)
    if area is None:
        raise ValueError(f"No reference polygons in {path}.")
    return area


def area_totals(arc: Any, config: dict, crs: Any) -> tuple[list, dict, float]:
    """Weight counts by overlap for the benchmark and keep full counts for geography tags."""
    path = config["census"]
    layer = polygon_layer(arc, path)
    fields = census_fields(f.name for f in arc.ListFields(layer))
    reference = reference_area(arc, config["area"], crs)
    digits = DIGITS[config["geography"]]
    totals: dict[str, Counter] = defaultdict(Counter)
    polygons = []
    seen = set()
    population = minority = 0.0
    with arc.da.SearchCursor(layer, [*fields.values(), "SHAPE@"]) as rows:
        for code, total, count, geom in rows:
            key = str(code).strip()
            if not key.isdecimal() or len(key) not in DIGITS.values() or len(key) < digits:
                raise ValueError(f"Invalid or too coarse GEOID {key!r} in {path}.")
            if key in seen:
                raise ValueError(f"Duplicate GEOID {key} in {path}.")
            seen.add(key)
            if len(seen) % 500 == 0:
                logging.info("Reading Census polygon %d for the reference area.", len(seen))
            if total is None or count is None or not 0 <= float(count) <= float(total) < math.inf:
                raise ValueError(f"Check population and minority counts for {key} in {path}.")
            if not geom or not geom.area:
                raise ValueError(f"Empty geometry for {key} in {path}.")
            poly = geom.projectAs(crs)
            area_id = key[:digits]
            polygons.append((area_id, poly))
            share = 0.0
            if not reference.disjoint(poly):
                share = min(1.0, reference.intersect(poly, 4).area / poly.area)
            population += float(total) * share
            minority += float(count) * share
            totals[area_id].update(
                pop=float(total), minority=float(count), pop_in_service_area=float(total) * share
            )
    if population <= 0:
        raise ValueError(f"No residents from {path} overlap {config['area']}.")
    return polygons, totals, minority / population


def classify_areas(totals: dict, benchmark: float, threshold: float | None) -> dict:
    """Use the unrounded reference share or the agency's inclusive override."""
    result = {}
    for key, counts in sorted(totals.items()):
        pop = counts["pop"]
        share = counts["minority"] / pop if pop else None
        qualifies = share is not None and (
            share > benchmark if threshold is None else share >= threshold
        )
        label = "minority" if qualifies else "non-minority"
        result[key] = dict(
            area_id=key,
            **counts,
            share_minority=share,
            classification=label if pop else "no residents",
            is_predominantly_minority=qualifies,
        )
    return result


class Index:
    """Grid candidate lookup for small stop circles and route strips in a projected CRS."""

    def __init__(self, polygons: list, areas: dict, size: float) -> None:
        """Index each block in every grid cell touched by its extent."""
        self.size = size
        self.cells: dict[tuple[int, int], set[int]] = defaultdict(set)
        self.polygons = polygons
        self.areas = areas
        for i, (_, poly) in enumerate(polygons):
            for key in self.keys(poly.extent):
                self.cells[key].add(i)

    def keys(self, box: Any) -> Iterator[tuple[int, int]]:
        """Yield square cells overlapping a geometry extent."""
        for x in range(math.floor(box.XMin / self.size), math.floor(box.XMax / self.size) + 1):
            for y in range(math.floor(box.YMin / self.size), math.floor(box.YMax / self.size) + 1):
                yield x, y

    def shares(self, zone: Any, point: Any = None) -> tuple[float, float, float, str]:
        """Return minority, unpopulated and uncovered fractions, plus any containing ID."""
        candidates: set[int] = set()
        for key in self.keys(zone.extent):
            candidates.update(self.cells.get(key, ()))
        by_class: Counter = Counter()
        containing = ""
        for i in sorted(candidates):
            code, poly = self.polygons[i]
            if poly.disjoint(zone):
                continue
            if point is not None and not containing and not poly.disjoint(point):
                containing = code
            by_class[self.areas[code]["classification"]] += poly.intersect(zone, 4).area
        covered = sum(by_class.values())
        total = max(covered, zone.area)
        if not total:
            raise ValueError("Empty measurement polygon. Check projected_epsg.")
        return (
            by_class["minority"] / total,
            by_class["no residents"] / total,
            (total - covered) / total,
            containing,
        )


def strip(arc: Any, piece: Any, width: float, crs: Any) -> Any:
    """Trim the two round caps using endpoint tangents without an Advanced license."""
    points = list(piece.getPart(0))
    if len(points) < 2:
        raise ValueError("Degenerate segment. Check shapes.txt and projected_epsg.")
    zone = piece.buffer(width)
    for end, adjacent in ((points[0], points[1]), (points[-1], points[-2])):
        dx, dy = end.X - adjacent.X, end.Y - adjacent.Y
        distance = math.hypot(dx, dy)
        if not distance:
            raise ValueError("Zero-length end segment. Check shapes.txt.")
        x, y = dx * width / distance, dy * width / distance
        corners = [
            arc.Point(end.X + u * x - v * y, end.Y + u * y + v * x)
            for u, v in ((0, 1), (1, 1), (1, -1), (0, -1), (0, 1))
        ]
        zone = zone.difference(arc.Polygon(arc.Array(corners), crs))
    return zone


def path_lengths(arc: Any, coords: tuple, index: Index, crs: Any, units: float) -> Counter:
    """Allocate each equal-length piece by the shares of its flat-ended corridor."""
    if len(set(coords)) < 2:
        return Counter()
    points = arc.Array([arc.Point(x, y) for x, y in coords])
    line = arc.Polyline(points, arc.SpatialReference(4326)).projectAs(crs)
    if not line.length:
        return Counter()
    count = math.ceil(line.length * units / PIECE_FT)
    step = line.length / count
    miles = step * units / 5280
    result = Counter(revenue_miles=miles * count)
    for i in range(count):
        part = line.segmentAlongLine(i * step, min(line.length, (i + 1) * step))
        zone = strip(arc, part, TOLERANCE_FT / units, crs)
        minority, empty, outside, _ = index.shares(zone)
        result["minority_miles"] += minority * miles
        result["empty"] += empty * miles
        result["outside"] += outside * miles
    return result


def vote(flags: list[bool | None]) -> bool | None:
    """Count each served stop once and withhold results if any classification is unknown."""
    if not flags or None in flags:
        return None
    return flags.count(True) * 2 >= len(flags)


def stop_record(
    row: dict, point: Any, index: Index, radius: float, serving: list[str], labels: dict[str, str]
) -> dict:
    """Classify the covered portion of the stop circle with three-decimal boundary ties."""
    minority, _, outside, code = index.shares(point.buffer(radius), point)
    share = minority / (1 - outside) if outside < 1 else None
    rounded = round(share, 3) if share is not None else None
    flag = rounded >= 0.5 if rounded is not None else None
    label = "minority area" if flag else "non-minority area"
    return dict(
        stop_id=row["stop_id"],
        stop_code=row.get("stop_code", ""),
        stop_name=row.get("stop_name", ""),
        stop_lat=row["stop_lat"],
        stop_lon=row["stop_lon"],
        route_ids="; ".join(serving),
        route_short_names="; ".join(labels[key] for key in serving),
        n_routes=len(serving),
        area_id=code,
        share_minority_circle=share,
        share_circle_outside_census=outside,
        near_boundary=rounded is not None and 0 < rounded < 1,
        classification=label if flag is not None else "unclassified",
        is_minority_area_stop=flag,
        stop_method="containing_area",
        boundary_tolerance_ft=TOLERANCE_FT,
    )


def route_record(
    row: dict,
    lengths: Counter,
    total: int,
    mapped: int,
    traced: int,
    votes: list[bool | None] | None,
) -> dict:
    """Produce a joinable route flag plus mileage and classification diagnostics."""
    miles = lengths["revenue_miles"]
    share = lengths["minority_miles"] / miles if miles else None
    flag = share >= MILE_SHARE - 1e-9 if share is not None else None
    notes = []
    if traced:
        notes.append(f"{traced} trip(s) traced stop to stop.")
    if mapped != total:
        notes.append(f"{total - mapped} trip(s) without a usable path.")
    if miles and lengths["outside"] >= miles * (1 - 1e-9):
        flag = None
    if lengths["outside"] > 0.0001:
        notes.append("Check mileage outside the Census layer.")
    if votes is not None:
        flag = vote(votes)
        notes.append(
            f"{votes.count(True)}/{len(votes)} minority stops, "
            f"{votes.count(None)} unknown. Ties qualify."
        )
    label = "minority" if flag else "non-minority"
    return dict(
        route_id=row["route_id"],
        route_short_name=row.get("route_short_name", ""),
        route_long_name=row.get("route_long_name", ""),
        route_type=row.get("route_type", ""),
        n_trips=total,
        n_trips_mapped=mapped,
        revenue_miles=miles,
        minority_miles=lengths["minority_miles"],
        share_minority_miles=share,
        share_miles_no_residents=lengths["empty"] / miles if miles else None,
        share_miles_outside_census=lengths["outside"] / miles if miles else None,
        classification=label if flag is not None else "unclassified",
        is_minority_route=flag,
        route_method="revenue_miles" if votes is None else "stop_count",
        route_minority_mile_share=MILE_SHARE if votes is None else None,
        boundary_tolerance_ft=TOLERANCE_FT,
        note=" ".join(notes),
    )


def schedule(feed: Path, trips: set[str], read: Reader) -> tuple[dict, dict, dict, dict]:
    """Collect passenger calls, stop details and the ordered vertices of relevant shapes."""
    selected = {
        r["trip_id"]: r
        for r in read(feed, "trips.txt", "trip_id route_id")
        if r["trip_id"] in trips
    }
    calls: dict[str, list] = defaultdict(list)
    used = set()
    for row in read(feed, "stop_times.txt", "trip_id stop_id stop_sequence"):
        trip = row["trip_id"]
        if trip not in trips or row.get("pickup_type") == row.get("drop_off_type") == "1":
            continue
        calls[trip].append((int(row["stop_sequence"]), row["stop_id"]))
        used.add(row["stop_id"])
    stops = {
        r["stop_id"]: r
        for r in read(feed, "stops.txt", "stop_id stop_lat stop_lon")
        if r["stop_id"] in used
    }
    if used - stops.keys():
        raise ValueError(f"Missing passenger stops in stops.txt: {sorted(used - stops.keys())[:5]}")
    shape_ids = {r.get("shape_id") for r in selected.values()}
    vertices: dict[str, list] = defaultdict(list)
    for row in read(feed, "shapes.txt", "shape_id shape_pt_sequence shape_pt_lon shape_pt_lat"):
        shape = row["shape_id"]
        if shape in shape_ids:
            vertices[shape].append(
                (
                    int(row["shape_pt_sequence"]),
                    float(row["shape_pt_lon"]),
                    float(row["shape_pt_lat"]),
                )
            )
    paths = {key: tuple((x, y) for _, x, y in sorted(seq)) for key, seq in vertices.items()}
    return selected, calls, stops, paths


def write_table(folder: Path, name: str, records: list[dict], basis: dict) -> None:
    """Persist text IDs and nullable flags with the monitoring basis in every record."""
    if not records:
        raise ValueError(f"No records for {name}. Check the selected service.")
    path = folder / name
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=[*records[0], *basis])
        writer.writeheader()
        for row in records:
            writer.writerow({**row, **basis})
    logging.info("Wrote %d records to %s", len(records), path)


def run(config: dict, active: set[str], trips: set[str], read: Reader) -> None:
    """Measure each distinct path once, weighting its mileage by scheduled trip count."""
    import arcpy as arc  # ty: ignore[import-not-found]  # ArcGIS Pro interpreter only

    feed = Path(config["gtfs"])
    crs = arc.SpatialReference(int(config["crs"].split(":")[-1]))
    if crs.type != "Projected" or not crs.metersPerUnit:
        raise ValueError("Set projected_epsg to a projected CRS with known linear units.")
    units = crs.metersPerUnit / 0.3048
    polygons, totals, benchmark = area_totals(arc, config, crs)
    threshold = config.get("area_threshold")
    areas = classify_areas(totals, benchmark, threshold)
    index = Index(polygons, areas, 2640 / units)
    basis = dict(
        geography_level=config["geography"],
        service_area_method="polygon",
        service_area_share_minority=benchmark,
        service_ids="; ".join(sorted(active)),
        census_vintage=config.get("vintage", ""),
        census_source=Path(config["census"]).name,
        reference_layer=Path(config["area"]).name,
        area_threshold_inclusive=threshold,
    )
    logging.info("Reference share %.6f, %d Census areas. %s", benchmark, len(areas), basis)
    selected, calls, stops, paths = schedule(feed, trips, read)
    coords = {key: (float(r["stop_lon"]), float(r["stop_lat"])) for key, r in stops.items()}
    serving: dict[str, set] = defaultdict(set)
    route_stops: dict[str, set] = defaultdict(set)
    usage: dict[str, Counter] = defaultdict(Counter)
    traced: Counter = Counter()
    usable = {key for key, path in paths.items() if len(set(path)) >= 2}
    for trip, info in selected.items():
        route = info["route_id"]
        ids = [stop for _, stop in sorted(calls[trip])]
        for stop in ids:
            serving[stop].add(route)
            route_stops[route].add(stop)
        shape = info.get("shape_id", "")
        if shape in usable:
            path = paths[shape]
        else:
            path = tuple(coords[key] for key in ids)
            traced[route] += 1
        usage[route][path] += 1
    routes = {
        r["route_id"]: r for r in read(feed, "routes.txt", "route_id") if r["route_id"] in usage
    }
    if usage.keys() - routes.keys():
        raise ValueError(f"Missing route IDs in routes.txt: {sorted(usage.keys() - routes.keys())}")
    labels = {key: r.get("route_short_name") or key for key, r in routes.items()}
    stop_rows = {}
    wgs84 = arc.SpatialReference(4326)
    for key, row in sorted(stops.items()):
        pt = arc.PointGeometry(arc.Point(*coords[key]), wgs84).projectAs(crs)
        stop_rows[key] = stop_record(
            row,
            pt,
            index,
            TOLERANCE_FT / units,
            sorted(serving[key], key=labels.__getitem__),
            labels,
        )
        if len(stop_rows) % 250 == 0:
            logging.info("Classified %d of %d stops.", len(stop_rows), len(stops))
    logging.info("Classified %d stops. Measuring %d routes.", len(stop_rows), len(routes))
    cache: dict[tuple, Counter] = {}
    route_rows = []
    for key, counts in sorted(usage.items()):
        lengths: Counter = Counter()
        mapped = 0
        for path, count in counts.items():
            if path not in cache:
                cache[path] = path_lengths(arc, path, index, crs, units)
            if cache[path]:
                mapped += count
                lengths.update({col: value * count for col, value in cache[path].items()})
        votes = None
        if key in config.get("stop_routes", []):
            votes = [stop_rows[stop]["is_minority_area_stop"] for stop in route_stops[key]]
        route_rows.append(
            route_record(routes[key], lengths, sum(counts.values()), mapped, traced[key], votes)
        )
        if len(route_rows) % 10 == 0:
            logging.info("Measured %d of %d routes.", len(route_rows), len(routes))
    dest = Path(config["output"])
    dest.mkdir(parents=True, exist_ok=True)
    write_table(dest, "minority_routes.csv", route_rows, basis)
    write_table(dest, "minority_area_stops.csv", list(stop_rows.values()), basis)
    write_table(dest, "minority_areas.csv", list(areas.values()), basis)
    logging.info("Title VI screen complete. Results in %s", dest)


def main() -> int:
    """Direct users to the runner that supplies the service dates and passenger trips."""
    logging.error(
        "This ArcPy worker requires a planning profile. "
        "Run python run_planning_tools.py --only title_vi from the repository root."
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
