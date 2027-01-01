"""Exercise the monthly monitoring contract without an ArcGIS installation."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import planning_coverage as coverage
import run_planning_tools as runner
from scripts.service_coverage import title_vi_minority_classifier_arcpy as native

ROOT = Path(__file__).resolve().parents[1]
FEED = ROOT / "tests/fixtures/gtfs/gtfs_basic"


def configured(folder: Path) -> dict[str, str]:
    runner.templates(folder)
    paths = folder / "input_paths.txt"
    paths.write_text(paths.read_text().replace("gtfs = ", f"gtfs = {FEED}", 1))
    cfg = runner.settings_from(folder)
    for name in ("population.shp", "reference.shp"):
        (folder / name).touch()
    cfg.update(
        gis_backend="arcpy",
        title_vi_census=str(folder / "population.shp"),
        title_vi_service_area="reference.shp",
        gis_python_exe="pro-python",
    )
    return cfg


def test_native_dispatch_without_geopandas(tmp_path: Path, monkeypatch) -> None:
    cfg = configured(tmp_path)
    inv = runner.Inventory(
        runner.Feed(),
        period=("20261001", "20261031"),
        excluded=["R3"],
        routes={"express_routes": ["R2"]},
    )
    monkeypatch.setattr(runner, "packages", lambda _: {"arcpy", "pandas"})
    cfg.update(title_vi_express_by_stops="true", title_vi_area_minority_pct="52.5")
    exe, script, args = runner.command("title_vi", cfg, inv, ROOT, tmp_path, tmp_path / "out")
    assert exe == "pro-python" and Path(script).name == "planning_coverage.py"
    config = json.loads(args)
    assert config["area_threshold"] == 0.525
    assert config["stop_routes"] == ["R2"]
    assert config["backend"] == "arcpy"
    calls = []
    monkeypatch.setitem(sys.modules, "geopandas", None)
    monkeypatch.setattr(native, "run", lambda *args: calls.append(args))
    coverage.monitoring(FEED, config)
    assert calls == [(config, {"WKDY"}, {f"T{n}" for n in range(1, 7)}, runner.rows)]


@pytest.mark.parametrize("value", ["nan", "0", "-1", "101", "52 percent"])
def test_bad_override(tmp_path: Path, monkeypatch, value: str) -> None:
    cfg = configured(tmp_path)
    cfg["title_vi_area_minority_pct"] = value
    monkeypatch.setattr(runner, "packages", lambda _: {"arcpy", "pandas"})
    with pytest.raises(ValueError, match="title_vi_area_minority_pct"):
        runner.command("title_vi", cfg, runner.Inventory(runner.Feed()), ROOT, tmp_path, tmp_path)


def test_prepared_layer_required_only_for_arcpy(tmp_path: Path, monkeypatch) -> None:
    cfg = configured(tmp_path)
    cfg["title_vi_census"] = str(tmp_path)
    inv = runner.Inventory(runner.Feed())
    monkeypatch.setattr(
        runner, "packages", lambda _: {"arcpy", "pandas", "geopandas", "pyproj", "shapely"}
    )
    with pytest.raises(ValueError, match="prepared polygon.*title_vi_census"):
        runner.command("title_vi", cfg, inv, ROOT, tmp_path, tmp_path)
    cfg["gis_backend"] = "auto"
    opts = json.loads(runner.command("title_vi", cfg, inv, ROOT, tmp_path, tmp_path)[-1])
    assert opts["backend"] == "gpd"
    assert opts["area_threshold"] is None and opts["stop_routes"] == []


def test_area_rules_and_fields() -> None:
    assert list(native.census_fields(["GEOID", "POP_TOT", "MINOR_CNT"]).values()) == [
        "GEOID",
        "POP_TOT",
        "MINOR_CNT",
    ]
    with pytest.raises(ValueError, match="minority"):
        native.census_fields(["FIPS", "total_pop"])
    counts = {"001": {"pop": 200, "minority": 105}, "002": {"pop": 0, "minority": 0}}
    assert native.classify_areas(counts, 0.525, None)["001"]["classification"] == "non-minority"
    fixed = native.classify_areas(counts, 0.6, 0.525)
    assert fixed["001"]["is_predominantly_minority"]
    assert fixed["002"]["classification"] == "no residents"


def test_unknowns_and_exact_route_threshold() -> None:
    row = {"route_id": "002"}
    lengths = Counter(revenue_miles=3, minority_miles=1)
    assert native.route_record(row, lengths, 3, 3, 0, None)["is_minority_route"]
    assert not native.route_record(row, lengths, 3, 3, 0, [False])["is_minority_route"]
    assert native.vote([True, False])
    assert native.vote([True, None]) is None
    assert native.vote([]) is None
    outside = Counter(revenue_miles=3, outside=3)
    assert native.route_record(row, outside, 3, 3, 0, None)["is_minority_route"] is None


def test_arc_worker_trip_weight_and_stop_votes(tmp_path: Path, monkeypatch) -> None:
    """Run the complete feed selection and CSV path with deterministic geometry measures."""
    crs = SimpleNamespace(type="Projected", metersPerUnit=0.3048)
    point = SimpleNamespace(projectAs=lambda _: SimpleNamespace(buffer=lambda radius: radius))
    arc = SimpleNamespace(
        SpatialReference=lambda _: crs,
        Point=lambda x, y: (x, y),
        PointGeometry=lambda xy, sr: point,
    )
    monkeypatch.setitem(sys.modules, "arcpy", arc)
    counts = {"001": {"pop": 200, "minority": 105}}
    monkeypatch.setattr(native, "area_totals", lambda *_: ([], counts, 0.525))
    shares = iter([1, 1, 1, 0, 0, 0])
    monkeypatch.setattr(native.Index, "shares", lambda *_: (next(shares), 0, 0, "001"))
    measured = []

    def measure(*args: object) -> Counter:
        measured.append(args[1])
        return Counter(revenue_miles=5, minority_miles=1)

    monkeypatch.setattr(native, "path_lengths", measure)
    config = dict(
        gtfs=str(FEED),
        period=["20261001", "20261031"],
        excluded=["R2", "R3"],
        backend="arcpy",
        output=str(tmp_path),
        crs="EPSG:2283",
        geography="block_group",
        census="counts.shp",
        area="reference.shp",
        stop_routes=["R1"],
    )
    coverage.monitoring(FEED, config)
    table = pd.read_csv(tmp_path / "minority_routes.csv")
    assert len(measured) == 1 and len(table) == 1
    assert table.loc[0, "n_trips_mapped"] == 3
    assert table.loc[0, "revenue_miles"] == 15 and table.loc[0, "minority_miles"] == 3
    assert table.loc[0, "is_minority_route"] and table.loc[0, "route_method"] == "stop_count"
    assert len(pd.read_csv(tmp_path / "minority_area_stops.csv")) == 6
    assert len(pd.read_csv(tmp_path / "minority_areas.csv")) == 1


def test_geopandas_reads_arc_fields_and_counts_distinct_stops(tmp_path: Path) -> None:
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    source = tmp_path / "counts.shp"
    frame = gpd.GeoDataFrame(
        {"GEOID": ["010010001001", "010010001002"], "POP_TOT": [200, 200], "MINOR_CNT": [105, 0]},
        geometry=[box(-77.3, 38.6, -76.9, 38.755), box(-77.3, 38.755, -76.9, 38.9)],
        crs=4326,
    )
    frame.to_file(source, index=False)
    config = dict(
        backend="gpd",
        gtfs=str(FEED),
        period=["20261001", "20261031"],
        excluded=["R2", "R3"],
        output=str(tmp_path),
        crs="EPSG:2283",
        geography="block_group",
        census=str(source),
        area=str(source),
        year=2023,
        area_threshold=0.525,
        stop_routes=["R1"],
    )
    coverage.monitoring(FEED, config)
    result = pd.read_csv(tmp_path / "minority_routes.csv")
    assert result.loc[0, "is_minority_route"] and result.loc[0, "route_method"] == "stop_count"
    assert "3/6 minority stops" in str(result.loc[0, "note"])
