"""Exercise the projected ArcGIS coverage contract on machines without ArcGIS."""

from __future__ import annotations

import csv
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

import planning_area as area
import run_planning_tools as runner


def reference(code: int = 2248, **fields: object) -> SimpleNamespace:
    values: dict[str, object] = dict(
        name="Example",
        type="Projected",
        factoryCode=code,
        PCSCode=code,
        metersPerUnit=1200 / 3937,
        exportToString=lambda: "PROJCS[example];xy-domain",
    )
    values.update(fields)
    return SimpleNamespace(**values)


def test_project_private_copy_and_verify_definition() -> None:
    """A custom source can lack a factory code. Measure only the projected copy."""
    target = reference()
    layers = {"source": reference(0), "working": target}
    requested = []
    arc = SimpleNamespace(
        SpatialReference=lambda _: target,
        Describe=lambda path: SimpleNamespace(spatialReference=layers[path]),
        EnvManager=lambda **opts: nullcontext(requested.append(opts["outputCoordinateSystem"])),
    )
    gis = SimpleNamespace(
        arcpy=arc, PROCESS_CRS_WKID=2248, prepare_working_demographics=lambda _: "working"
    )
    assert area.prepare(gis, "source") == (target, "working")
    assert requested == [target] and layers["source"].factoryCode == 0
    area.check_reference(
        reference(0, exportToString=lambda: "PROJCS[example];other"), target, "clip"
    )
    for wrong in (
        reference(0, exportToString=lambda: "PROJCS[different]"),
        reference(0, type="Geographic"),
        reference(0, name="Unknown"),
        reference(0, metersPerUnit=1.0),
        reference(2249),
        reference(PCSCode=2249),
    ):
        with pytest.raises(ValueError, match="clip"):
            area.check_reference(wrong, target, "clip")
    layers["source"] = reference(0, type="Unknown")
    with pytest.raises(ValueError, match="source"):
        area.prepare(gis, "source")


def geometry(size: float, legacy: float | None = None) -> SimpleNamespace:
    def get_area(method: str, units: str) -> float:
        assert units == "SQUAREMETERS" and method in {"PLANAR", "GEODESIC"}
        return size if method == "PLANAR" or legacy is None else legacy

    return SimpleNamespace(getArea=get_area, JSON=f"shape-{size}")


def mock_arc(tables: dict) -> SimpleNamespace:
    return SimpleNamespace(
        Describe=lambda _: SimpleNamespace(spatialReference=reference()),
        SpatialReference=lambda _: reference(),
        GetInstallInfo=lambda: {"Version": "3.1"},
        Exists=lambda p: p in tables,
        management=SimpleNamespace(
            CreateFileGDB=lambda p, name: (Path(p) / name).mkdir(),
            Dissolve=lambda *args: None,
        ),
        da=SimpleNamespace(SearchCursor=lambda path, fields: nullcontext(iter(tables[path]))),
    )


def read(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def test_network_audit_rejects_real_overlap_and_keeps_diagnostics(tmp_path: Path) -> None:
    union = str(tmp_path / "network_union")
    tables = {
        "zone": [(geometry(100, 99),)],
        "clip": [(geometry(50),), (geometry(50),)],
        union: [(geometry(100),)],
    }
    arc = mock_arc(tables)
    assert area.network(arc, tmp_path, tmp_path, "zone", "clip", reference()) == 1
    (row,) = read(tmp_path / "network_area_audit.csv")
    assert row["status"] == "Covered" and row["old_method_would_fail"] == "True"
    tables[union] = [(geometry(98),)]
    with pytest.raises(ValueError, match="network_area_audit"):
        area.network(arc, tmp_path, tmp_path, "zone", "clip", reference())
    (row,) = read(tmp_path / "network_area_audit.csv")
    assert row["status"] == "Review" and float(row["sum_minus_union_m2"]) == 2


def test_route_checks_isolate_overlap_from_neighbours(tmp_path: Path) -> None:
    tables = {
        "zones": [(i, geometry(100)) for i in (3, 1, 2, 0)],
        "pieces": [
            (0, geometry(100), 15, 0),
            (1, geometry(60), 9, 1),
            (2, geometry(50), 6, 8),
            (1, geometry(40), 7, 2),
        ],
        str(tmp_path / "route_area_union"): [
            (2, geometry(50)),
            (1, geometry(97)),
            (0, geometry(100)),
        ],
    }
    gis = SimpleNamespace(arcpy=mock_arc(tables), PROCESS_CRS_WKID=2248)
    area.finish_routes(
        dict(output=tmp_path, jobs_year="2024"),
        gis,
        tmp_path,
        "zones",
        "pieces",
        ["001", "002", "003", "004"],
        [99, 100, 100, 100],
        {"residents": "total_pop", "jobs": "all_jobs"},
    )
    rows = read(tmp_path / "route_coverage.csv")
    assert [row["status"] for row in rows] == ["Covered", "Review", "Partial", "Unavailable"]
    assert [row["residents"] for row in rows] == ["15", "", "6", ""]
    assert [row["jobs"] for row in rows] == ["0", "", "", ""]
    audit = read(tmp_path / "route_area_audit.csv")
    assert audit[0]["old_method_would_fail"] == "True"
    assert [r["route_id"] for r in audit if r["issue"]] == ["002"]


@pytest.mark.parametrize("index", [-1, True, None, 2, 1.2])
def test_invalid_zone_index(index) -> None:
    with pytest.raises(ValueError, match="tp_zone"):
        area.zone_key(index, 2)


def test_footprint_reuse_requires_the_same_buffers_and_saved_geometry(tmp_path: Path) -> None:
    tables = {"buffers": [(geometry(25), "A"), (geometry(30), "B")]}
    calls = []

    def dissolve(src: str, path: str, what: str) -> str:
        calls.append(path)
        tables[path] = [(geometry(50),)]
        return path

    gis = SimpleNamespace(
        arcpy=mock_arc(tables),
        __file__=__file__,
        BUFFER_DISTANCE_MILES=0.25,
        RUN_TAG="test",
        dissolve_buffers=dissolve,
        check_geometry=lambda *a, **kw: None,
    )

    def run(index: int) -> str:
        folder = tmp_path / f"run_{index}" / "coverage"
        folder.mkdir(parents=True)
        return area.footprint(gis, "buffers", folder, tmp_path, reference())

    original = run(1)
    tables["buffers"].reverse()
    assert run(2) == original and len(calls) == 1
    assert (tmp_path / "run_2/coverage/footprint_source.txt").is_file()
    tables[original] = [(geometry(51),)]
    assert run(3) != original and len(calls) == 2
    tables["buffers"][0] = (geometry(29), "B")
    run(4)
    assert len(calls) == 3
    gis.BUFFER_DISTANCE_MILES = 0.5
    run(5)
    assert len(calls) == 4


def test_progress_uses_last_complete_gis_message(tmp_path: Path) -> None:
    path = tmp_path / "console.log"
    assert runner.gis_message(path) == ""
    path.write_bytes(b"INFO | Measuring polygons\r\nINFO | Measured 10 of 20 routes.\nINFO | Writ")
    assert runner.gis_message(path) == "Measured 10 of 20 routes."
