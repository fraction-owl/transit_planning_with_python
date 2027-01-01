"""Audit network and route coverage on the actual saved ArcGIS geometry.

Only the projected areas enter the published coverage checks. The former
geodesic comparison is retained as a diagnostic and cannot change a result.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Any

import planning_access as access

LOG = logging.getLogger(__name__)
LIMIT = 0.0001


def check_reference(sr: Any, target: Any, path: str) -> None:
    """Check stored outputs against the configured projection, including linear units."""
    kind = str(getattr(sr, "type", "")).strip()
    name = getattr(sr, "name", "")
    code = getattr(sr, "factoryCode", 0)
    pcs = getattr(sr, "PCSCode", 0)
    scale = getattr(sr, "metersPerUnit", None)
    expected = int(target.factoryCode)
    detail = (
        f"{path} | name={name!r} type={kind!r} factoryCode={code!r} "
        f"PCSCode={pcs!r} metersPerUnit={scale!r} expected={expected}"
    )
    LOG.info("CRS | %s", detail)
    if kind.casefold() != "projected" or not name or name.lower() == "unknown":
        raise ValueError(f"Expected projected coordinates on {detail}")
    if not scale or not math.isclose(scale, target.metersPerUnit, rel_tol=1e-10):
        raise ValueError(f"Missing or inconsistent linear units on {detail}")
    codes = {int(c) for c in (code, pcs) if c}
    if codes:
        if codes != {expected}:
            raise ValueError(f"Unexpected projected CRS on {detail}")
        return
    # ArcGIS may preserve a custom projection without assigning a factory code.
    # Compare the definitions, excluding dataset-specific XY domains and tolerances.
    if sr != target:
        actual = sr.exportToString().split(";", 1)[0].strip()
        wanted = target.exportToString().split(";", 1)[0].strip()
        if not actual or actual != wanted:
            raise ValueError(f"Unverified projected CRS on {detail}")
    LOG.info("Verified projected definition without numeric ID on %s", path)


def assert_projected(arc: Any, paths: list[str], target: Any) -> None:
    """Require a common measurement system for all sides of an area comparison."""
    for path in paths:
        check_reference(arc.Describe(path).spatialReference, target, path)


def prepare(gis: Any, source: str) -> tuple:
    """Project the working copy before measuring full source polygons."""
    arc = gis.arcpy
    target = arc.SpatialReference(int(gis.PROCESS_CRS_WKID))
    if target.type != "Projected" or not target.metersPerUnit or not target.factoryCode:
        raise ValueError(f"Invalid projected_epsg {gis.PROCESS_CRS_WKID}.")
    sr = arc.Describe(source).spatialReference
    if sr.type not in {"Geographic", "Projected"} or not sr.name or sr.name == "Unknown":
        raise ValueError(f"Unknown source CRS on {source}. Check the layer projection.")
    LOG.info("Source CRS | %s | %s | factoryCode=%s", source, sr.name, sr.factoryCode)
    # Let CopyFeatures transform a defined geographic or custom source into
    # the configured projection. Never assign a new CRS to the source data.
    with arc.EnvManager(outputCoordinateSystem=target):
        working = gis.prepare_working_demographics(source)
    assert_projected(arc, [working], target)
    return target, working


def probe(arc: Any, workspace: Path, working: str, buffers: str, target: Any) -> None:
    """Exercise both actual overlay tools on one real stop before network dissolve."""
    assert_projected(arc, [buffers], target)
    mask, clip, pairs, union = (
        str(workspace / ("probe_" + stem)) for stem in ("stop", "clip", "pairs", "union")
    )
    with arc.da.SearchCursor(buffers, ["SHAPE@"]) as rows:
        first = next(iter(rows), (None,))[0]
    if first is None:
        raise ValueError("No stop buffer for the ArcGIS projection test.")
    arc.management.CopyFeatures([first], mask)
    arc.analysis.PairwiseClip(working, mask, clip)
    arc.analysis.PairwiseIntersect([working, mask], pairs)
    assert_projected(arc, [mask, clip, pairs], target)
    for path in (clip, pairs):
        with arc.da.SearchCursor(path, ["SHAPE@"]) as rows:
            part = next(iter(rows), (None,))[0]
        if part is None:
            # The selected geography may legitimately cover just part of the service.
            LOG.info("First stop outside the layer. Checking the full network for overlap.")
            return
        planar(part)
    arc.management.Dissolve(clip, union)
    assert_projected(arc, [union], target)
    LOG.info(
        "CRS probe passed | Clip, intersection, dissolve and planar areas verified for one stop."
    )


def _signature(arc: Any, path: str, *, stops: bool = False) -> str:
    """Fingerprint actual projected curves, units and stop IDs, independent of row order."""
    columns = ["SHAPE@", "stop_id"] if stops else ["SHAPE@"]
    sr = arc.Describe(path).spatialReference
    h = hashlib.sha256(sr.exportToString().encode())
    with arc.da.SearchCursor(path, columns) as rows:
        records = sorted(
            hashlib.sha256(
                json.dumps([ids, geom.JSON, planar(geom)], ensure_ascii=True).encode()
            ).digest()
            for geom, *ids in rows
        )
    if not records:
        raise ValueError(f"Cannot checkpoint empty geometry at {path}.")
    for row in records:
        h.update(row)
    return h.hexdigest()


def footprint(gis: Any, buffers: str, folder: Path, workspace: Path, target: Any) -> str:
    """Reuse only an unchanged, previously audited native network footprint."""
    arc = gis.arcpy
    default = str(workspace / "network_area")
    recovery_errors = (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        getattr(arc, "ExecuteError", RuntimeError),
    )
    try:
        key = {
            "audit": hashlib.sha256(Path(gis.__file__).read_bytes()).hexdigest(),
            "worker": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "version": arc.GetInstallInfo()["Version"],
            "wkid": int(target.factoryCode),
            "miles": float(gis.BUFFER_DISTANCE_MILES),
            "buffers": _signature(arc, buffers, stops=True),
        }
    except recovery_errors as exc:
        LOG.warning("Checkpoint disabled (%s). Running all buffer checks.", exc)
        return gis.dissolve_buffers(buffers, default, what=gis.RUN_TAG)

    for manifest in sorted(
        folder.parent.parent.glob("run_*/coverage/verified_footprint.json"),
        reverse=True,
    ):
        previous = str(manifest.parent / "footprint.gdb" / "network_area")
        try:
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("inputs") != key:
                continue
            if not arc.Exists(previous):
                continue
            assert_projected(arc, [previous], target)
            if saved["verified_geometry"] != _signature(arc, previous):
                LOG.warning("Changed footprint ignored at %s.", previous)
                continue
            gis.check_geometry(previous, what="Previously verified footprint")
            LOG.info("Reusing verified network footprint | %s", previous)
            (folder / "footprint_source.txt").write_text(str(manifest), encoding="utf-8")
            return previous
        except recovery_errors as exc:
            LOG.warning("Ignoring unusable footprint at %s (%s)", previous, exc)
    try:
        arc.management.CreateFileGDB(str(folder), "footprint.gdb")
        dest = str(folder / "footprint.gdb" / "network_area")
    except recovery_errors as exc:
        LOG.warning("No persistent footprint (%s). Continuing in scratch.", exc)
        dest = default
    LOG.info("Dissolving buffers with full coverage checks.")
    saved_path = gis.dissolve_buffers(buffers, dest, what=gis.RUN_TAG)
    assert_projected(arc, [saved_path], target)
    if dest != default:
        try:
            meta = {"inputs": key, "verified_geometry": _signature(arc, saved_path)}
            path = folder / "verified_footprint.json"
            path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            LOG.info("Verified footprint saved for repeat runs | %s", path)
        except recovery_errors as exc:
            LOG.warning("Could not record the checkpoint (%s). Using this verified run.", exc)
    return saved_path


def native_network(
    gis: Any, layer: str, working: str, workspace: Path, folder: Path, target: Any
) -> tuple:
    """Keep the GTFS points in WGS84 until the explicit stop projection."""
    arc = gis.arcpy
    if working not in gis._PREPARED_WORKING_FCS:
        raise ValueError("Unverified working demographics.")
    LOG.info("Buffering and checking passenger stops.")
    buffers = gis.buffer_stops(
        layer,
        str(workspace / "network_buffer"),
        gis.BUFFER_DISTANCE_MILES,
        what=gis.RUN_TAG,
    )
    with arc.EnvManager(outputCoordinateSystem=target):
        probe(arc, workspace, working, buffers, target)
        dissolved = footprint(gis, buffers, folder, workspace, target)
        LOG.info("Clipping demographics to the verified network.")
        clipped = gis.clip_demographics_to_buffers(
            working, dissolved, str(workspace / "network_clip")
        )
        assert_projected(arc, [clipped], target)
        gis.add_clipped_area_and_percentage(clipped)
        fields, _ = gis.add_synthetic_fields(
            clipped, area_pct_field="area_perc", demographics_fc_for_schema=working
        )
        totals = gis.summarize_fields(
            clipped, gis.resolved_clipped_fields(working) if fields else []
        )
        share = network(arc, folder, workspace, dissolved, clipped, target)
    return totals, clipped, share


def planar(shape: Any) -> float:
    """Measure the stored polygon with the same planar units as allocation."""
    a = float(shape.getArea("PLANAR", "SQUAREMETERS"))
    if not math.isfinite(a) or a <= 0:
        raise ValueError(f"Invalid polygon area {a} square metres.")
    return a


def geodesic(shape: Any) -> float:
    """Retain the original measurement for comparison only."""
    try:
        value = float(shape.getArea("GEODESIC", "SQUAREMETERS"))
        return value if math.isfinite(value) else math.nan
    except (ValueError, RuntimeError, TypeError):
        return math.nan


def ratio(numerator: float, denominator: float) -> float | None:
    """Do not manufacture a percentage from an invalid denominator."""
    if not (math.isfinite(denominator) and denominator > 0 and math.isfinite(numerator)):
        return None
    return numerator / denominator


def audit_row(
    rid: str,
    footprint: float,
    clipped: float,
    union: float,
    n: int,
    legacy_size: float,
    legacy_clipped: float,
    stored_geodesic: float,
) -> dict:
    """Check overlap and footprint coverage separately before publishing counts."""
    share = ratio(clipped, footprint)
    old = ratio(legacy_clipped, legacy_size)
    issue = ""
    if share is None or share < 0 or not math.isfinite(union) or union < 0:
        issue = "Missing or invalid area"
    elif (n > 0) != (clipped > 0) or (clipped > 0) != (union > 0):
        issue = "Inconsistent piece count or dissolved area"
    elif clipped > union * (1 + LIMIT):
        issue = "Sum of pieces exceeds their union"
    elif union > clipped * (1 + LIMIT):
        issue = "Union exceeds sum of pieces"
    elif max(clipped, union) > footprint * (1 + LIMIT):
        issue = "Clips exceed the saved footprint"
    status = (
        "Review"
        if issue
        else "Unavailable"
        if not share
        else "Partial"
        if min(clipped, union) / footprint < access.FULL
        else "Covered"
    )
    return {
        "route_id": rid,
        "pieces": n,
        "footprint_m2": footprint,
        "clipped_m2": clipped,
        "union_m2": union,
        "sum_minus_union_m2": clipped - union,
        "planar_pct": 100 * share if share is not None else None,
        "old_footprint_geodesic_m2": legacy_size,
        "stored_geodesic_m2": stored_geodesic,
        "clipped_geodesic_m2": legacy_clipped,
        "old_method_pct": 100 * old if old is not None else None,
        "old_method_would_fail": old is None or not 0 <= old <= 1 + LIMIT,
        "status": status,
        "issue": issue,
    }


def save_audit(folder: Path, stem: str, rows: list[dict]) -> None:
    """Write the evidence before any route values reach the workbook."""
    path = folder / (stem + ".csv")
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, fieldnames=list(rows[0]))
        out.writeheader()
        out.writerows(rows)
    flagged = [r for r in rows if r["issue"]]
    old = [r for r in rows if r["old_method_would_fail"]]
    LOG.info(
        "%s | %d checked, %d outside the previous area check, %d withheld. %s",
        stem,
        len(rows),
        len(old),
        len(flagged),
        path,
    )
    for row in flagged:
        LOG.warning(
            "%s | Counts withheld. %s. Planar percent %s. See %s.",
            row["route_id"],
            row["issue"],
            row["planar_pct"],
            path.name,
        )


def network(
    arc: Any, folder: Path, workspace: Path, dissolved: str, clipped: str, target: Any
) -> float:
    """Use the same stored projected layers for network area and overlap checks."""
    assert_projected(arc, [dissolved, clipped], target)
    with arc.da.SearchCursor(dissolved, ["SHAPE@"]) as cursor:
        sizes = [(planar(g), geodesic(g)) for (g,) in cursor]
    with arc.da.SearchCursor(clipped, ["SHAPE@"]) as cursor:
        parts = [(planar(g), geodesic(g)) for (g,) in cursor]
    unique = 0.0
    if parts:
        dest = str(workspace / "network_union")
        LOG.info("Checking the network for duplicate polygon area.")
        arc.management.Dissolve(clipped, dest)
        assert_projected(arc, [dissolved, dest], target)
        with arc.da.SearchCursor(dest, ["SHAPE@"]) as cursor:
            unique = math.fsum(planar(g) for (g,) in cursor)
    old = math.fsum(x[1] for x in sizes)
    result = audit_row(
        "NETWORK",
        math.fsum(x[0] for x in sizes),
        math.fsum(x[0] for x in parts),
        unique,
        len(parts),
        old,
        math.fsum(x[1] for x in parts),
        old,
    )
    save_audit(folder, "network_area_audit", [result])
    if result["issue"]:
        raise ValueError(f"{result['issue']}. See network_area_audit.csv.")
    return min(result["clipped_m2"], unique) / result["footprint_m2"]


def zone_key(index: int, n: int) -> int:
    """Reject absent, out-of-range or invalid zone IDs before indexing results."""
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < n:
        raise ValueError(f"Unrecognized tp_zone {index!r}.")
    return index


def finish_routes(
    config: dict,
    gis: Any,
    workspace: Path,
    zones: str,
    pieces: str,
    order: list[str],
    legacy_sizes: list[float],
    fields: dict,
) -> None:
    """Compare the saved footprint to both summed and unduplicated clipped area."""
    arc = gis.arcpy
    target = arc.SpatialReference(int(gis.PROCESS_CRS_WKID))
    assert_projected(arc, [zones, pieces], target)
    n = len(order)
    stored = {}
    with arc.da.SearchCursor(zones, ["tp_zone", "SHAPE@"]) as cursor:
        for key, g in cursor:
            i = zone_key(key, n)
            if i in stored:
                raise ValueError(f"Repeated zone for {order[i]}.")
            stored[i] = (planar(g), geodesic(g))
    if len(stored) != n:
        raise ValueError(f"Expected {n} stored footprints and found {len(stored)}.")
    metrics = {key: fields[key] for key in ("residents", "jobs") if key in fields}
    amounts = [dict.fromkeys(metrics, 0.0) for _ in order]
    totals = [0.0] * n
    sums_geo = [0.0] * n
    number = [0] * n
    with arc.da.SearchCursor(pieces, ["tp_zone", "SHAPE@", *metrics.values()]) as cursor:
        for key, g, *values in cursor:
            i = zone_key(key, n)
            number[i] += 1
            totals[i] += planar(g)
            sums_geo[i] += geodesic(g)
            for name, value in zip(metrics, values):
                if value is None or not math.isfinite(value) or value < 0:
                    raise ValueError(f"Invalid {name} count for route {order[i]}.")
                amounts[i][name] += value
    unique = [0.0] * n
    if sum(number):
        LOG.info("Checking %d clipped polygons for overlap within each route.", sum(number))
        dissolved = str(workspace / "route_area_union")
        arc.management.Dissolve(pieces, dissolved, ["tp_zone"])
        assert_projected(arc, [zones, dissolved], target)
        with arc.da.SearchCursor(dissolved, ["tp_zone", "SHAPE@"]) as cursor:
            for key, g in cursor:
                unique[zone_key(key, n)] += planar(g)
    stats = [
        audit_row(
            rid,
            stored[i][0],
            totals[i],
            unique[i],
            number[i],
            legacy_sizes[i],
            sums_geo[i],
            stored[i][1],
        )
        for i, rid in enumerate(order)
    ]
    folder = Path(config["output"])
    save_audit(folder, "route_area_audit", stats)
    year = config.get("jobs_year", "")
    rows = []
    for i, rid in enumerate(order):
        if stats[i]["issue"]:
            rows.append(
                {
                    "route_id": rid,
                    "residents": None,
                    "layer_pct": None,
                    "status": "Review",
                    "jobs": None,
                    "jobs_status": "Review",
                    "jobs_year": year,
                }
            )
            continue
        share = min(totals[i], unique[i]) / stored[i][0]
        jobs = (
            access.employment(amounts[i].get("jobs"), share, year)
            if "jobs" in metrics
            else access.employment()
        )
        rows.append(access.route_row(rid, amounts[i].get("residents"), share, jobs))
    access.write_routes(folder, rows)


def arc_union(gis: Any, pieces: list, tolerance: float) -> Any:
    """Combine nearby stop buffers in balanced pairs and verify no coverage was lost."""
    parts = sorted(pieces, key=lambda geom: (geom.extent.XMin, geom.extent.YMin))
    while len(parts) > 1:
        parts = [
            parts[i].union(parts[i + 1]) if i + 1 < len(parts) else parts[i]
            for i in range(0, len(parts), 2)
        ]
    zone = parts[0]
    if not zone or not zone.pointCount:
        raise ValueError("Empty ArcGIS route footprint.")
    for piece in pieces:
        if not piece.within(zone):
            _, lost, limit = gis._remaining_area(piece, [zone], "PLANAR", tolerance)
            if lost > limit:
                raise ValueError("ArcGIS route footprint lost part of a passenger buffer.")
    return zone


def arc_routes(
    config: dict, gis: Any, workspace: Path, working: str, routes: dict[str, set[str]], fields: dict
) -> None:
    """Overlay all independent route polygons in one native pairwise intersection."""
    if not routes:
        return
    arc = gis.arcpy
    buffers = str(workspace / "network_buffer")
    zones = str(workspace / "route_zones")
    pieces = str(workspace / "route_clips")
    crs = arc.Describe(buffers).spatialReference
    tolerance, projected = gis._xy_tolerance_m(buffers)
    if not projected:
        raise ValueError("Route coverage requires a projected analysis CRS.")
    with arc.da.SearchCursor(buffers, ["stop_id", "SHAPE@"]) as cursor:
        polygons = {sid: geom for sid, geom in cursor}
    if len(polygons) != int(
        arc.management.GetCount(buffers).getOutput(0)
    ) or polygons.keys() != set().union(*routes.values()):
        raise ValueError("Stop IDs in ArcGIS buffers differ from the active passenger stops.")
    arc.management.CreateFeatureclass(
        str(workspace), "route_zones", "POLYGON", spatial_reference=crs
    )
    arc.management.AddField(zones, "tp_zone", "LONG")
    order = sorted(routes)
    sizes = []
    with arc.da.InsertCursor(zones, ["tp_zone", "SHAPE@"]) as cursor:
        for i, rid in enumerate(order):
            zone = arc_union(gis, [polygons[sid] for sid in sorted(routes[rid])], tolerance)
            sizes.append(geodesic(zone))
            cursor.insertRow([i, zone])
            if (i + 1) % 10 == 0 or i + 1 == len(order):
                logging.info("Built %d of %d route footprints.", i + 1, len(order))
    gis.check_geometry(zones, what="Dissolved route footprints")
    arc.management.AddSpatialIndex(zones)
    logging.info("Intersecting %d route footprints with the population layer.", len(order))
    with arc.EnvManager(maintainCurveSegments=True):
        arc.analysis.PairwiseIntersect([working, zones], pieces)
    gis.add_clipped_area_and_percentage(pieces)
    gis.add_synthetic_fields(pieces, demographics_fc_for_schema=working)
    finish_routes(config, gis, workspace, zones, pieces, order, sizes, fields)
