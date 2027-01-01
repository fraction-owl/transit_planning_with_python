"""Native ArcGIS tests for scripts/service_coverage/gtfs_service_demographics_arcpy.py.

These run real geoprocessing (Buffer, Dissolve, PairwiseClip, Check Geometry), so
they need ArcGIS Pro's ``arcpy`` and are skipped wherever it cannot be imported,
CI included. The mocked tests in test_gtfs_service_demographics_arcpy.py check the
script's Python logic against a stand-in ``arcpy``; only these can show that
ArcGIS itself produces the buffers, dissolves, clips, and allocations the script
relies on.

Run from ArcGIS Pro's Python environment, at the repository root:

    python -m pytest tests/test_gtfs_service_demographics_arcpy_native.py -v
"""

from __future__ import annotations

import csv
import importlib
import logging
import math
import os
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

arcpy = pytest.importorskip("arcpy", reason="native geoprocessing tests need ArcGIS Pro's arcpy")

MODULE = "scripts.service_coverage.gtfs_service_demographics_arcpy"
WKID = 2248  # NAD83 / Maryland (ftUS): the repo's default projected CRS
STOP = (1_300_000.0, 450_000.0)  # a point in Maryland state plane feet
RADIUS_FT = 0.25 * 5_280.0  # the script's default 0.25-mile buffer
FIELDS = ["POP_TOT", "HH_TOT", "HH_LOWINC", "MINOR_CNT", "EMP_LO", "EMP_TOT", "CNT_ALLOC"]

# Block layout around STOP (feet): A sits wholly inside the buffer, C is cut by it
# along a chord 100 ft east of the stop, and B is far outside it.
SX, SY = STOP
BLOCK_A = (SX - 100.0, SY - 100.0, SX + 100.0, SY + 100.0)
BLOCK_C = (SX + 100.0, SY - 3_000.0, SX + 3_000.0, SY + 3_000.0)
BLOCK_B = (SX + 10_000.0, SY - 500.0, SX + 11_000.0, SY + 500.0)
POP = {"A": 100.0, "C": 1_000.0, "B": 500.0}


def _segment_area(radius: float, chord_offset: float) -> float:
    """Area of the circular segment beyond a chord *chord_offset* from the centre."""
    d = chord_offset
    return radius**2 * math.acos(d / radius) - d * math.sqrt(radius**2 - d**2)


def _expected_total_pop() -> float:
    c_area = (BLOCK_C[2] - BLOCK_C[0]) * (BLOCK_C[3] - BLOCK_C[1])
    return POP["A"] + POP["C"] * _segment_area(RADIUS_FT, 100.0) / c_area


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    """Import the script against the real arcpy (the mocked tests swap in a stand-in)."""
    monkeypatch.setitem(sys.modules, "arcpy", arcpy)
    sys.modules.pop(MODULE, None)
    module = importlib.import_module(MODULE)
    yield module
    sys.modules.pop(MODULE, None)


@pytest.fixture()
def gdb(tmp_path: Path) -> Iterator[str]:
    """A fresh file geodatabase, with scratch output kept under *tmp_path*."""
    with arcpy.EnvManager(scratchWorkspace=str(tmp_path), overwriteOutput=True):
        arcpy.management.CreateFileGDB(str(tmp_path), "native.gdb")
        yield str(tmp_path / "native.gdb")


def _rectangle(bounds: tuple[float, float, float, float]) -> object:
    xmin, ymin, xmax, ymax = bounds
    corners = [(xmin, ymin), (xmin, ymax), (xmax, ymax), (xmax, ymin), (xmin, ymin)]
    ring = arcpy.Array([arcpy.Point(x, y) for x, y in corners])
    return arcpy.Polygon(ring, arcpy.SpatialReference(WKID))


def _make_blocks(
    gdb: str,
    name: str,
    *,
    overrides: dict[str, dict[str, object]] | None = None,
    stale_area: dict[str, object] | None = None,
) -> str:
    """Write blocks A, C, B with allocated counts; optionally a pre-existing area_ac_og."""
    sr = arcpy.SpatialReference(WKID)
    arcpy.management.CreateFeatureclass(gdb, name, "POLYGON", spatial_reference=sr)
    fc = os.path.join(gdb, name)
    fields = list(FIELDS)
    if stale_area is not None:
        fields.append("area_ac_og")
    for field in fields:
        arcpy.management.AddField(fc, field, "DOUBLE")
    layout = {"A": BLOCK_A, "C": BLOCK_C, "B": BLOCK_B}
    with arcpy.da.InsertCursor(fc, ["SHAPE@", *fields]) as cur:
        for key, bounds in layout.items():
            attrs: dict[str, object] = {f: 0.0 for f in FIELDS}
            attrs.update({"POP_TOT": POP[key], "CNT_ALLOC": 1.0})
            attrs.update((overrides or {}).get(key, {}))
            if stale_area is not None:
                attrs["area_ac_og"] = stale_area.get(key)
            cur.insertRow([_rectangle(bounds), *[attrs[f] for f in fields]])
    return fc


def _make_stops(gdb: str, name: str, points: list[tuple[float, float]]) -> str:
    sr = arcpy.SpatialReference(WKID)
    arcpy.management.CreateFeatureclass(gdb, name, "POINT", spatial_reference=sr)
    fc = os.path.join(gdb, name)
    with arcpy.da.InsertCursor(fc, ["SHAPE@XY"]) as cur:
        for xy in points:
            cur.insertRow([xy])
    return fc


def _run(mod: types.ModuleType, source: str, stops: str, out_dir: Path) -> dict[str, int]:
    mod.DEMOGRAPHICS_FC = source
    work = mod.prepare_working_demographics(source, run_tag="native")
    totals, _ = mod._process_service_area_from_stops_layer(
        stops_layer=stops,
        run_tag="native",
        export_final=False,
        final_export_target=str(out_dir),
        demographics_fc=work,
    )
    return totals


def _area_values(fc: str) -> list[object]:
    with arcpy.da.SearchCursor(fc, ["area_ac_og"], sql_clause=(None, "ORDER BY OBJECTID")) as cur:
        return [row[0] for row in cur]


def test_allocation_matches_geometry_and_leaves_the_source_untouched(
    mod: types.ModuleType, gdb: str, tmp_path: Path
) -> None:
    source = _make_blocks(gdb, "blocks")
    stops = _make_stops(gdb, "stops", [STOP])
    totals = _run(mod, source, stops, tmp_path)
    assert totals["total_pop"] == pytest.approx(_expected_total_pop(), abs=1.0)
    assert not mod.field_exists(source, "area_ac_og")  # nothing written to the input


def test_stale_partial_source_areas_are_ignored_and_left_alone(
    mod: types.ModuleType, gdb: str, tmp_path: Path
) -> None:
    # What earlier versions left in their input: half-size areas for some blocks,
    # blank for others. Once read back, they doubled block A and zeroed block C.
    acres_a = (200.0 * 1_200.0 / 3_937.0) ** 2 / 4_046.86  # 200 ftUS square, as the script
    stale = {"A": acres_a / 2, "C": None, "B": None}
    source = _make_blocks(gdb, "blocks_stale", stale_area=stale)
    stops = _make_stops(gdb, "stops", [STOP])
    totals = _run(mod, source, stops, tmp_path)
    assert totals["total_pop"] == pytest.approx(_expected_total_pop(), abs=1.0)
    assert _area_values(source) == [pytest.approx(acres_a / 2), None, None]


def test_missing_required_count_stops_the_run(
    mod: types.ModuleType, gdb: str, tmp_path: Path
) -> None:
    source = _make_blocks(gdb, "blocks_null", overrides={"A": {"POP_TOT": None}})
    stops = _make_stops(gdb, "stops", [STOP])
    with pytest.raises(mod.AllocationInputError, match="missing or blank 'POP_TOT'"):
        _run(mod, source, stops, tmp_path)


def test_service_area_outside_the_census_geography_is_reported_not_rejected(
    mod: types.ModuleType, gdb: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = _make_blocks(gdb, "blocks")
    stops = _make_stops(gdb, "stops_far", [(SX - 50_000.0, SY)])
    with caplog.at_level(logging.WARNING):
        totals = _run(mod, source, stops, tmp_path)
    assert all(value == 0 for value in totals.values())
    assert "No demographic features intersect this service area" in caplog.text


def test_buffer_check_catches_a_buffer_moved_off_its_stop(mod: types.ModuleType, gdb: str) -> None:
    stops = _make_stops(gdb, "stops", [STOP])
    buffers = os.path.join(gdb, "buffers")
    arcpy.analysis.Buffer(stops, buffers, "0.25 Miles")
    mod.check_buffers_contain_stops(stops, buffers, what="native")  # real output passes
    with arcpy.da.UpdateCursor(buffers, ["SHAPE@"]) as cur:
        for _row in cur:
            cur.updateRow([_rectangle((SX + 5_000, SY, SX + 6_000, SY + 1_000))])
    with pytest.raises(mod.ServiceAreaGeometryError, match="do not contain|fall outside"):
        mod.check_buffers_contain_stops(stops, buffers, what="native")


def test_dissolve_check_catches_lost_coverage(
    mod: types.ModuleType, gdb: str, tmp_path: Path
) -> None:
    mod.FINAL_EXPORT_TARGET = str(tmp_path)
    stops = _make_stops(gdb, "stops_two", [STOP, (SX + 20_000.0, SY)])
    buffers = os.path.join(gdb, "buffers_two")
    arcpy.analysis.Buffer(stops, buffers, "0.25 Miles")
    dissolved = os.path.join(gdb, "dissolved_two")
    arcpy.management.Dissolve(buffers, dissolved)
    mod.check_dissolve_preserves_coverage(buffers, dissolved, what="native")  # real output

    partial = os.path.join(gdb, "dissolved_partial")
    lyr = arcpy.management.MakeFeatureLayer(buffers, "first_buffer_only", "OBJECTID = 1")
    arcpy.management.CopyFeatures(lyr, partial)
    with pytest.raises(mod.ServiceAreaGeometryError, match="lost coverage"):
        mod.check_dissolve_preserves_coverage(buffers, partial, what="native")


def test_private_workspace_from_shapefile_and_projected_stops(
    mod: types.ModuleType, gdb: str, tmp_path: Path
) -> None:
    """Exercise the shapefile copy and Project paths used by the batch runner."""
    layer = str(tmp_path / "joined.shp")
    arcpy.management.CopyFeatures(_make_blocks(gdb, "raw"), layer)
    stops = _make_stops(gdb, "stops", [STOP])
    geographic = os.path.join(gdb, "geographic")
    arcpy.management.Project(stops, geographic, arcpy.SpatialReference(4326))
    mod.PROCESS_CRS_WKID = WKID
    original = {f.name for f in arcpy.ListFields(layer)}
    with mod._coverage_workspace() as workspace:
        work = mod.prepare_working_demographics(layer, run_tag="native")
        assert os.path.dirname(work) == workspace
        assert int(arcpy.management.GetCount(work).getOutput(0)) == 3
        with mod._processing_input(geographic, "stops") as projected:
            assert os.path.dirname(projected) == workspace
            assert arcpy.Describe(projected).spatialReference.factoryCode == WKID
        assert not arcpy.Exists(projected)
        mod._PREPARED_WORKING_FCS.discard(work)
    assert {f.name for f in arcpy.ListFields(layer)} == original


def test_buffer_covered_by_two_tiles(mod: types.ModuleType, gdb: str, tmp_path: Path) -> None:
    """Neither individual tile covers the test buffer. Together they cover it exactly."""
    mod.FINAL_EXPORT_TARGET = str(tmp_path)

    def layer(name: str, bounds: list[tuple[float, float, float, float]]) -> str:
        arcpy.management.CreateFeatureclass(
            gdb, name, "POLYGON", spatial_reference=arcpy.SpatialReference(WKID)
        )
        path = os.path.join(gdb, name)
        with arcpy.da.InsertCursor(path, ["SHAPE@"]) as rows:
            for rect in bounds:
                rows.insertRow([_rectangle(rect)])
        return path

    buffer_fc = layer("whole", [(SX, SY, SX + 200, SY + 100)])
    tiles = layer("tiles", [(SX, SY, SX + 100, SY + 100), (SX + 100, SY, SX + 200, SY + 100)])
    mod.check_dissolve_preserves_coverage(buffer_fc, tiles, what="split")
    gap = layer("gap", [(SX, SY, SX + 99, SY + 100), (SX + 100, SY, SX + 200, SY + 100)])
    with pytest.raises(mod.DissolveCoverageLoss, match="lost coverage"):
        mod.check_dissolve_preserves_coverage(buffer_fc, gap, what="gap")


def test_cached_audit_matches_original_on_curved_buffers(
    mod: types.ModuleType,
    gdb: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Compare every candidate with a full subtraction across multiple windows."""
    mod.FINAL_EXPORT_TARGET = str(tmp_path)
    points = [(SX + i * 3_500, SY) for i in range(51)]
    stops = _make_stops(gdb, "audit_stops", points)
    buffers = os.path.join(gdb, "audit_buffers")
    arcpy.analysis.Buffer(stops, buffers, "0.25 Miles")
    # Omit one isolated circle so a real gap must survive both paths.
    kept = arcpy.management.MakeFeatureLayer(buffers, "keep_buffers", "OBJECTID <> 26")
    dissolved = os.path.join(gdb, "audit_dissolved")
    arcpy.management.Dissolve(kept, dissolved)
    assert mod._count(dissolved) == 1

    def audit(tag: str) -> dict[str, dict[str, str]]:
        # Force measurement of every buffer independent of WITHIN's selection.
        with pytest.raises(mod.DissolveCoverageLoss, match="1 of 51"):
            mod._audit_remainders(buffers, buffers, dissolved, 51, tag, "standard")
        with (tmp_path / f"{tag}_dissolve_standard.csv").open(encoding="utf-8-sig") as handle:
            return {row["buffer_oid"]: row for row in csv.DictReader(handle)}

    with caplog.at_level(logging.INFO):
        actual = audit("cached")
    assert "checked 51/51 flagged buffers" in caplog.text
    assert "checked 51/51 flagged buffers, 0 local" not in caplog.text
    monkeypatch.setattr(mod, "_local_footprint", lambda footprint: None)
    original = audit("full")
    assert len(original) == 51
    assert actual.keys() == original.keys()
    for oid, row in original.items():
        assert actual[oid]["status"] == row["status"]
        assert float(actual[oid]["uncovered_m2"]) == pytest.approx(
            float(row["uncovered_m2"]), abs=1e-6
        )
