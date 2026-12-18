"""Tests for land_use_intensity_gpd.py: allocation, coverage, grid, settings, and main()."""

from __future__ import annotations

import argparse
import json
import math
import sys
import types
import zipfile
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from pyproj import CRS
from shapely.geometry import Point, Polygon, box

import scripts.national_data_tools.land_use_intensity_gpd as target

CRS_FT = "EPSG:2248"  # the script's default: NAD83 / Maryland, US survey feet
FT_US = CRS(CRS_FT).axis_info[0].unit_conversion_factor  # meters per CRS unit
ACRES_PER_SQ_UNIT = FT_US**2 / 4046.8564224
STEP = 500 * 0.3048 / FT_US  # default 500-ft cell in CRS units
RADIUS = 0.25 * 1609.344 / FT_US  # default quarter-mile radius in CRS units
# The script's neighborhood is a 128-sided polygon; its area, not the circle's, is the denominator.
WINDOW_ACRES = 64 * (0.25 * 1609.344) ** 2 * math.sin(2 * math.pi / 128) / 4046.8564224
CIRCLE_ACRES = math.pi * (0.25 * 1609.344) ** 2 / 4046.8564224

X0, Y0 = 1_300_000.0, 450_000.0  # DC-area coordinates in EPSG:2248
SIDE = 1_000.0  # synthetic block side, CRS units
N = 8  # 8 x 8 blocks: enough halo around every study area below
POP_PER_ACRE, JOBS_PER_ACRE = 10.0, 5.0
# Edges sit off the grid lines, so no cell is a floating-point sliver.
STUDY = box(X0 + 3_123, Y0 + 3_123, X0 + 4_623, Y0 + 4_623)
ONE_CELL = box(X0 + 3_200, Y0 + 3_200, X0 + 3_300, Y0 + 3_300)  # inside a single grid cell
GAP = (5, 4)  # block column/row left out or zeroed in the coverage tests
OUTPUT = "land_use_intensity.shp"
RUNLOG = "land_use_intensity_runlog.txt"


def _settings(**overrides: object) -> argparse.Namespace:
    settings = target.build_arg_parser().parse_args([])
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def _raw_blocks(geoms, pops, jobs, crs=CRS_FT) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "GEOID20": [f"11001000100{k:04d}" for k in range(len(geoms))],
            "total_pop": pops,
            "tot_empl": jobs,
        },
        geometry=list(geoms),
        crs=crs,
    )


def _uniform_raw(skip=(), zero=(), gradient=False) -> gpd.GeoDataFrame:
    """Build N x N square blocks; ``skip`` omits blocks and ``zero`` keeps them with no activity."""
    acres = SIDE**2 * ACRES_PER_SQ_UNIT
    geoms, pops, jobs = [], [], []
    for i in range(N):
        for j in range(N):
            if (i, j) in skip:
                continue
            scale = 0.0 if (i, j) in zero else (1.0 + i + 2.0 * j if gradient else 1.0)
            geoms.append(
                box(X0 + i * SIDE, Y0 + j * SIDE, X0 + (i + 1) * SIDE, Y0 + (j + 1) * SIDE)
            )
            pops.append(POP_PER_ACRE * acres * scale)
            jobs.append(JOBS_PER_ACRE * acres * scale)
    return _raw_blocks(geoms, pops, jobs)


def _prepared(raw) -> gpd.GeoDataFrame:
    return target.prepare_blocks(raw, _settings())


def _grid(raw=None, study=STUDY, **overrides: object) -> gpd.GeoDataFrame:
    blocks = _prepared(_uniform_raw() if raw is None else raw)
    return target.build_intensity_grid(blocks, study, _settings(**overrides))


def _strip_blocks(pops, jobs=None) -> gpd.GeoDataFrame:
    """Prepare 100 x 100 blocks laid side by side along x, starting at the origin."""
    geoms = [box(k * 100.0, 0, (k + 1) * 100.0, 100) for k in range(len(pops))]
    return _prepared(_raw_blocks(geoms, pops, jobs if jobs is not None else [0.0] * len(pops)))


def _two_blocks(**columns: object) -> gpd.GeoDataFrame:
    frame = _raw_blocks([box(0, 0, 100, 100), box(100, 0, 200, 100)], [1.0, 2.0], [3.0, 4.0])
    for name, values in columns.items():
        frame[name] = values
    return frame


def _write_shp(frame, folder: Path, name: str = "blocks") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.shp"
    frame.to_file(path)
    return path


def _cli(tmp_path: Path, raw=None) -> list[str]:
    folder = tmp_path / "in"
    blocks = _write_shp(_uniform_raw() if raw is None else raw, folder, "blocks")
    study = gpd.GeoDataFrame({"id": [1]}, geometry=[STUDY], crs=CRS_FT)
    return [
        "--blocks-path",
        str(blocks),
        "--study-area-path",
        str(_write_shp(study, folder, "study")),
        "--output-dir",
        str(tmp_path / "out"),
        "--jobs-vintage",
        "2023",
        "--class-breaks",
        "5",
        "30",
    ]


def _write_runlog(tmp_path: Path, settings: dict) -> Path:
    path = tmp_path / "previous_runlog.txt"
    text = f"HEADER\nEFFECTIVE_SETTINGS_JSON\n{json.dumps(settings)}\nEND_SETTINGS\nMETHOD\n"
    path.write_text(text, encoding="utf-8")
    return path


def _default_settings_dict() -> dict:
    return {k: v for k, v in vars(_settings()).items() if k != "config"}


# ---------------------------------------------------------------------------
# summarize_window: areal allocation, coverage, coarse-source share
# ---------------------------------------------------------------------------


def test_summarize_window_allocates_by_share_of_full_block_area() -> None:
    blocks = _strip_blocks([10.0, 10.0, 10.0], [4.0, 4.0, 4.0])
    # Half of the first block, all of the second, half of the third.
    pop, jobs, cover, big_pct = target.summarize_window(box(50, 0, 250, 100), blocks, 1.0)
    assert pop == pytest.approx(20.0)
    assert jobs == pytest.approx(8.0)
    assert cover == pytest.approx(1.0)
    assert big_pct == 0.0


def test_summarize_window_reports_partial_coverage_without_renormalizing() -> None:
    blocks = _strip_blocks([10.0, 10.0, 10.0])
    pop, _, cover, _ = target.summarize_window(box(250, 0, 350, 100), blocks, 1.0)
    assert pop == pytest.approx(5.0)
    assert cover == pytest.approx(0.5)


def test_summarize_window_with_no_blocks_is_all_zero() -> None:
    blocks = _strip_blocks([10.0])
    window = box(5_000, 5_000, 5_100, 5_100)
    assert target.summarize_window(window, blocks, 1.0) == (0.0, 0.0, 0.0, 0.0)


def test_big_pct_is_the_activity_share_from_blocks_larger_than_the_window() -> None:
    big = box(0, 0, 1_000, 1_000)  # 1,000,000 sq units: larger than the 5,000 sq unit window
    small = box(1_000, 0, 1_050, 50)
    window = box(950, 0, 1_050, 50)
    blocks = _prepared(_raw_blocks([big, small], [100.0, 10.0], [0.0, 0.0]))
    pop, _, _, big_pct = target.summarize_window(window, blocks, 1.0)
    # The big block contributes 100 * 2,500 / 1,000,000 = 0.25 of its residents.
    assert pop == pytest.approx(10.25)
    assert big_pct == pytest.approx(100 * 0.25 / 10.25)

    # Weighted jobs count as activity; no activity at all reports zero.
    blocks = _prepared(_raw_blocks([big, small], [0.0, 10.0], [100.0, 0.0]))
    assert target.summarize_window(window, blocks, 2.0)[3] == pytest.approx(100 * 0.5 / 10.5)
    blocks = _prepared(_raw_blocks([big, small], [0.0, 0.0], [0.0, 0.0]))
    assert target.summarize_window(window, blocks, 1.0)[3] == 0.0


# ---------------------------------------------------------------------------
# prepare_blocks / read_polygons: input QA
# ---------------------------------------------------------------------------


def test_prepare_blocks_keeps_touching_blocks_and_leading_zeroes() -> None:
    blocks = _prepared(_two_blocks(GEOID20=[" 010010201001000", "010010201001001 "]))
    assert blocks["block_id"].tolist() == ["010010201001000", "010010201001001"]
    assert blocks["pop"].tolist() == [1.0, 2.0]
    assert blocks["jobs"].tolist() == [3.0, 4.0]
    assert blocks["src_area"].tolist() == pytest.approx([10_000.0, 10_000.0])


@pytest.mark.parametrize(
    "ids",
    [
        [10010201001000, 10010201001001],  # read as integers: the leading zero is gone
        ["110010001001000", "110010001001000"],  # duplicate
        ["11001000100100", "110010001001001"],  # 14 digits
        ["110010001001000", None],
    ],
)
def test_prepare_blocks_rejects_bad_block_ids(ids) -> None:
    with pytest.raises(ValueError, match="15-digit"):
        _prepared(_two_blocks(GEOID20=ids))


@pytest.mark.parametrize(
    "column, values",
    [
        ("total_pop", [1.0, -1.0]),
        ("total_pop", [1.0, float("nan")]),
        ("tot_empl", [1.0, float("inf")]),
        ("tot_empl", ["3", "n/a"]),
    ],
)
def test_prepare_blocks_rejects_bad_counts(column, values) -> None:
    with pytest.raises(ValueError, match=column):
        _prepared(_two_blocks(**{column: values}))


def test_prepare_blocks_rejects_missing_field() -> None:
    with pytest.raises(ValueError, match="Missing block fields"):
        _prepared(_two_blocks().drop(columns="tot_empl"))


@pytest.mark.parametrize(
    "second",
    [box(50, 50, 150, 150), box(25, 25, 75, 75)],
    ids=["partial-overlap", "contained"],
)
def test_prepare_blocks_rejects_overlapping_blocks(second) -> None:
    raw = _raw_blocks([box(0, 0, 100, 100), second], [1.0, 1.0], [0.0, 0.0])
    with pytest.raises(ValueError, match="Overlapping"):
        _prepared(raw)


def test_read_polygons_reads_a_nested_zip_and_reprojects(tmp_path: Path) -> None:
    lonlat = _raw_blocks(
        [box(-77.05, 38.90, -77.04, 38.91), box(-77.04, 38.90, -77.03, 38.91)],
        [1.0, 2.0],
        [0.0, 0.0],
        crs="EPSG:4269",
    )
    shp = _write_shp(lonlat, tmp_path / "src")
    archive = tmp_path / "blocks.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        for part in shp.parent.iterdir():
            handle.write(part, f"download/2020/{part.name}")

    frame = target.read_polygons(str(archive), CRS_FT)
    assert frame.crs == CRS(CRS_FT)
    assert frame.geometry.area.sum() == pytest.approx(lonlat.to_crs(CRS_FT).area.sum())


@pytest.mark.filterwarnings("ignore:'crs' was not provided")
def test_read_polygons_rejects_missing_crs(tmp_path: Path) -> None:
    frame = _raw_blocks([box(0, 0, 100, 100)], [1.0], [0.0], crs=None)
    with pytest.raises(ValueError, match="declared CRS"):
        target.read_polygons(str(_write_shp(frame, tmp_path)), CRS_FT)


def test_read_polygons_rejects_invalid_geometry(tmp_path: Path) -> None:
    bowtie = Polygon([(0, 0), (100, 100), (100, 0), (0, 100)])
    frame = _raw_blocks([bowtie], [1.0], [0.0])
    with pytest.raises(ValueError, match="repair"):
        target.read_polygons(str(_write_shp(frame, tmp_path)), CRS_FT)


def test_read_polygons_rejects_points(tmp_path: Path) -> None:
    frame = gpd.GeoDataFrame({"id": [1]}, geometry=[Point(0, 0)], crs=CRS_FT)
    with pytest.raises(ValueError, match="nonpolygon"):
        target.read_polygons(str(_write_shp(frame, tmp_path)), CRS_FT)


def test_read_polygons_geopackage_must_hold_exactly_one_layer(tmp_path: Path) -> None:
    gpkg = tmp_path / "blocks.gpkg"
    _two_blocks().to_file(gpkg, layer="blocks")
    assert len(target.read_polygons(str(gpkg), CRS_FT)) == 2
    _two_blocks().to_file(gpkg, layer="extra")
    with pytest.raises(ValueError, match="exactly one"):
        target.read_polygons(str(gpkg), CRS_FT)


# ---------------------------------------------------------------------------
# build_intensity_grid: measurement
# ---------------------------------------------------------------------------


def test_uniform_blocks_give_uniform_intensity_and_tile_the_study_area() -> None:
    grid = _grid()
    assert len(grid) >= 9
    assert (grid["valid"] == 1).all()
    assert (grid["lu_class"] == 0).all()  # valid, no breaks configured
    assert (grid["big_pct"] == 0).all()
    for field in ("int_ac", "act_ac"):
        assert grid[field].to_numpy() == pytest.approx(POP_PER_ACRE + JOBS_PER_ACRE, rel=1e-9)
    for field in ("cover_pct", "cell_cov"):
        assert grid[field].to_numpy() == pytest.approx(100.0)
    assert grid.geometry.union_all().symmetric_difference(STUDY).area == pytest.approx(0, abs=1e-3)
    assert grid["area_ac"].sum() == pytest.approx(STUDY.area * ACRES_PER_SQ_UNIT)


def test_neighborhood_counts_use_the_128_sided_polygon_area() -> None:
    grid = _grid()
    assert WINDOW_ACRES != pytest.approx(CIRCLE_ACRES, rel=1e-4)
    assert grid["pop_near"].to_numpy() == pytest.approx(POP_PER_ACRE * WINDOW_ACRES, rel=1e-9)
    assert grid["job_near"].to_numpy() == pytest.approx(JOBS_PER_ACRE * WINDOW_ACRES, rel=1e-9)


def test_job_weight_scales_jobs_in_both_intensities() -> None:
    grid = _grid(job_weight=2.0)
    expected = POP_PER_ACRE + 2 * JOBS_PER_ACRE
    for field in ("int_ac", "act_ac"):
        assert grid[field].to_numpy() == pytest.approx(expected, rel=1e-9)


def test_cell_ids_index_a_grid_anchored_at_the_crs_origin() -> None:
    grid = _grid()
    full = grid[np.isclose(grid.geometry.area, STEP**2)]
    assert not full.empty
    for cell_id, geom in zip(grid["cell_id"], grid.geometry, strict=True):
        col, row = map(int, cell_id.split("_"))
        square = box(col * STEP, row * STEP, (col + 1) * STEP, (row + 1) * STEP)
        assert square.buffer(1e-6).contains(geom)  # clipped cells keep their square's index
        if np.isclose(geom.area, STEP**2):
            assert geom.bounds == pytest.approx(square.bounds)


def test_cells_keep_ids_and_values_when_the_study_area_moves() -> None:
    blocks = _prepared(_uniform_raw(gradient=True))
    settings = _settings()
    xmin, ymin, xmax, ymax = STUDY.bounds
    shifted = box(xmin + 777, ymin + 333, xmax + 777, ymax + 333)
    first = target.build_intensity_grid(blocks, STUDY, settings).set_index("cell_id")
    second = target.build_intensity_grid(blocks, shifted, settings).set_index("cell_id")
    shared = first.index.intersection(second.index)
    assert len(shared) >= 4
    # Some shared cells are clipped differently, yet their neighborhoods are identical.
    area_change = (first.loc[shared, "area_ac"] - second.loc[shared, "area_ac"]).abs()
    assert (area_change > 0.1).any()
    np.testing.assert_allclose(first.loc[shared, "int_ac"], second.loc[shared, "int_ac"])


def test_clipped_edge_cell_is_measured_at_its_original_square_center() -> None:
    blocks = _prepared(_uniform_raw(gradient=True))
    grid = target.build_intensity_grid(blocks, STUDY, _settings())
    widths = grid.geometry.bounds["maxx"] - grid.geometry.bounds["minx"]
    edge = grid[widths < 0.9 * STEP].iloc[0]
    col, row = map(int, edge["cell_id"].split("_"))

    def intensity_at(point: Point) -> float:
        pop, jobs, _, _ = target.summarize_window(point.buffer(RADIUS, 32), blocks, 1.0)
        return (pop + jobs) / WINDOW_ACRES

    center = Point((col + 0.5) * STEP, (row + 0.5) * STEP)
    assert edge["int_ac"] == pytest.approx(intensity_at(center), rel=1e-9)
    assert edge["int_ac"] != pytest.approx(intensity_at(edge.geometry.centroid), rel=1e-6)


# ---------------------------------------------------------------------------
# build_intensity_grid: coverage, unknowns, classification
# ---------------------------------------------------------------------------


def test_missing_source_blocks_give_unknown_not_zero() -> None:
    grid = _grid(_uniform_raw(skip={GAP}), class_breaks=[5.0, 30.0])
    bad, good = grid[grid["valid"] == 0], grid[grid["valid"] == 1]
    assert not bad.empty and not good.empty
    assert (bad["cover_pct"] < 99).all()
    for field in ("pop_near", "job_near", "int_ac", "lu_class"):
        assert (bad[field] == -1).all()
    assert (good["lu_class"] == 2).all()  # 5 <= int_ac < 30


def test_raw_cell_counts_need_their_own_coverage() -> None:
    inside_gap = box(X0 + 5_100, Y0 + 4_100, X0 + 5_900, Y0 + 4_900)
    grid = _grid(_uniform_raw(skip={GAP}), study=inside_gap)
    assert (grid["cell_cov"] == 0).all()
    for field in ("pop_cell", "job_cell", "act_ac"):
        assert (grid[field] == -1).all()


def test_tolerated_gap_stays_in_the_denominator() -> None:
    grid = _grid(_uniform_raw(skip={GAP}), min_coverage=0.5)
    partial = grid[(grid["valid"] == 1) & (grid["cover_pct"] < 99.999)]
    assert not partial.empty
    expected = (POP_PER_ACRE + JOBS_PER_ACRE) * partial["cover_pct"] / 100
    np.testing.assert_allclose(partial["int_ac"], expected, rtol=1e-9)


def test_zero_activity_blocks_count_as_coverage() -> None:
    missing = _grid(_uniform_raw(skip={GAP}), min_coverage=0.5).set_index("cell_id")
    zeros = _grid(_uniform_raw(zero={GAP})).set_index("cell_id")
    assert (zeros["valid"] == 1).all()
    assert zeros["cover_pct"].to_numpy() == pytest.approx(100.0)
    np.testing.assert_allclose(zeros["int_ac"], missing.loc[zeros.index, "int_ac"], rtol=1e-9)


def test_class_breaks_bin_upward_and_a_tie_enters_the_upper_bin() -> None:
    blocks = _prepared(_uniform_raw(gradient=True))
    value = float(target.build_intensity_grid(blocks, ONE_CELL, _settings())["int_ac"].iloc[0])

    def lu_class(breaks: list[float]) -> int:
        grid = target.build_intensity_grid(blocks, ONE_CELL, _settings(class_breaks=breaks))
        assert len(grid) == 1
        return int(grid["lu_class"].iloc[0])

    assert lu_class([]) == 0
    assert lu_class([value * 2]) == 1
    assert lu_class([value]) == 2
    assert lu_class([value / 2, value * 2]) == 2
    assert lu_class([value / 4, value / 2]) == 3


def test_max_cells_guards_the_bounding_grid() -> None:
    with pytest.raises(ValueError, match="candidate cells"):
        _grid(max_cells=4)


# ---------------------------------------------------------------------------
# validate_settings / parse_settings
# ---------------------------------------------------------------------------


def _valid_settings(tmp_path: Path, **overrides: object) -> argparse.Namespace:
    blocks = tmp_path / "blocks.shp"
    blocks.write_bytes(b"")  # validate_settings checks only that the file exists
    paths = {"blocks_path": str(blocks), "output_dir": str(tmp_path / "out")}
    return _settings(**(paths | overrides))


def test_validate_settings_accepts_defaults_with_real_paths(tmp_path: Path) -> None:
    target.validate_settings(_valid_settings(tmp_path))


def test_validate_settings_rejects_placeholder_paths() -> None:
    with pytest.raises(ValueError, match="Set BLOCKS_PATH"):
        target.validate_settings(_settings())


def test_validate_settings_rejects_missing_study_area(tmp_path: Path) -> None:
    settings = _valid_settings(tmp_path, study_area_path=str(tmp_path / "missing.shp"))
    with pytest.raises(ValueError, match="not found"):
        target.validate_settings(settings)


def test_validate_settings_rejects_output_over_an_input(tmp_path: Path) -> None:
    settings = _valid_settings(tmp_path, output_dir=str(tmp_path), output_filename="blocks.shp")
    with pytest.raises(ValueError, match="overwrite"):
        target.validate_settings(settings)


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"projected_crs": "EPSG:4326"}, "projected"),
        ({"output_filename": "sub/out.shp"}, "OUTPUT_FILENAME"),
        ({"output_filename": "out.gpkg"}, "OUTPUT_FILENAME"),
        ({"cell_size_ft": 0.0}, "cell_size_ft"),
        ({"radius_miles": float("nan")}, "radius_miles"),
        ({"job_weight": -1.0}, "job_weight"),
        ({"min_coverage": 1.5}, "MIN_COVERAGE"),
        ({"max_cells": 0}, "MAX_CELLS"),
        ({"class_breaks": [5.0, 5.0]}, "CLASS_BREAKS"),
        ({"class_breaks": [15.0, 5.0]}, "CLASS_BREAKS"),
        ({"class_breaks": [0.0, 5.0]}, "CLASS_BREAKS"),
    ],
)
def test_validate_settings_rejects_bad_parameters(tmp_path: Path, overrides, message) -> None:
    with pytest.raises(ValueError, match=message):
        target.validate_settings(_valid_settings(tmp_path, **overrides))


def test_parse_settings_reads_a_runlog_and_cli_flags_win(tmp_path: Path) -> None:
    saved = _default_settings_dict() | {
        "radius_miles": 0.125,
        "cell_size_ft": 250.0,
        "jobs_vintage": "2022",
        "class_breaks": [5.0, 30.0],
    }
    path = _write_runlog(tmp_path, saved)
    settings = target.parse_settings(["--config", str(path), "--radius-miles", "0.5"])
    assert settings.radius_miles == 0.5
    assert settings.cell_size_ft == 250.0
    assert settings.jobs_vintage == "2022"
    assert settings.class_breaks == [5.0, 30.0]


def test_parse_settings_rejects_a_file_that_is_not_a_runlog(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="run log"):
        target.parse_settings(["--config", str(path)])
    assert target.main(["--config", str(path)]) == 2


def test_parse_settings_rejects_a_runlog_from_another_version(tmp_path: Path) -> None:
    saved = _default_settings_dict()
    saved.pop("max_cells")
    saved["new_setting"] = 1
    with pytest.raises(ValueError, match="do not match"):
        target.parse_settings(["--config", str(_write_runlog(tmp_path, saved))])


# ---------------------------------------------------------------------------
# source_snapshot: script file or pasted notebook cell
# ---------------------------------------------------------------------------


def test_source_snapshot_reads_the_latest_jupyter_config_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = "# === BEGIN CONFIG ===\nCELL_SIZE_FT = 400.0\n# === END CONFIG ==="
    new = old.replace("400.0", "250.0")
    shell = types.SimpleNamespace(user_ns={"In": ["", old, "x = 1", new, "main()"]})
    monkeypatch.delattr(target, "__file__")
    monkeypatch.setitem(sys.modules, "IPython", types.SimpleNamespace(get_ipython=lambda: shell))
    assert target.source_snapshot() == (new, "<Jupyter configuration cell>")


def test_source_snapshot_without_a_file_or_notebook_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(target, "__file__")
    monkeypatch.delitem(sys.modules, "IPython", raising=False)
    with pytest.raises(RuntimeError, match="CONFIGURATION cell"):
        target.source_snapshot()


# ---------------------------------------------------------------------------
# main / end-to-end
# ---------------------------------------------------------------------------


def test_main_placeholders_exit_2() -> None:
    assert target.main([]) == 2


def test_main_end_to_end_writes_contract_fields_and_runlog(tmp_path: Path) -> None:
    assert target.main(_cli(tmp_path)) == 0
    out = tmp_path / "out"
    grid = gpd.read_file(out / OUTPUT)
    assert list(grid.columns) == [*target.FIELDS, "geometry"]
    assert all(len(name) <= 10 for name in target.FIELDS)  # shapefile field-name limit
    assert grid.crs == CRS(CRS_FT)
    assert grid["int_ac"].to_numpy() == pytest.approx(POP_PER_ACRE + JOBS_PER_ACRE, rel=1e-9)
    assert set(grid["lu_class"]) == {2}
    assert not list(out.glob("intensity_*"))  # staging folder cleaned up

    log = (out / RUNLOG).read_text(encoding="utf-8")
    assert "CELL_SIZE_FT: float = 500.0" in log  # verbatim CONFIGURATION block
    settings = json.loads(log.split("EFFECTIVE_SETTINGS_JSON\n")[1].split("\nEND_SETTINGS")[0])
    assert settings["jobs_vintage"] == "2023"
    assert settings["class_breaks"] == [5.0, 30.0]
    assert f"Input blocks: {N * N}; cells: {len(grid)}; unknown neighborhoods: 0" in log
    hashes = json.loads(log.split("SOURCE SHA256\n")[1].split("\nVersions:")[0])
    names = {Path(name).name for name in hashes}
    assert {"blocks.shp", "blocks.dbf", "study.shp", "land_use_intensity_gpd.py"} <= names


def test_main_rerun_replaces_outputs_and_drops_stale_indexes(tmp_path: Path) -> None:
    argv = _cli(tmp_path)
    assert target.main(argv) == 0
    out = tmp_path / "out"
    (out / "land_use_intensity.qix").write_bytes(b"stale")
    assert target.main(argv) == 0
    assert not (out / "land_use_intensity.qix").exists()
    assert (out / RUNLOG).exists()
    assert not list(out.glob("intensity_*"))


def test_main_replays_a_previous_runlog(tmp_path: Path) -> None:
    assert target.main(_cli(tmp_path)) == 0
    replay = tmp_path / "replay"
    log = tmp_path / "out" / RUNLOG
    assert target.main(["--config", str(log), "--output-dir", str(replay)]) == 0
    first = gpd.read_file(tmp_path / "out" / OUTPUT)
    second = gpd.read_file(replay / OUTPUT)
    assert first["cell_id"].tolist() == second["cell_id"].tolist()
    np.testing.assert_array_equal(first["int_ac"], second["int_ac"])
    assert '"jobs_vintage": "2023"' in (replay / RUNLOG).read_text(encoding="utf-8")


def test_main_overlapping_blocks_exit_1_without_output(tmp_path: Path) -> None:
    extra = _raw_blocks([box(X0 + 500, Y0 + 500, X0 + 1_500, Y0 + 1_500)], [1.0], [0.0])
    extra["GEOID20"] = ["110019999999999"]
    raw = gpd.GeoDataFrame(pd.concat([_uniform_raw(), extra], ignore_index=True), crs=CRS_FT)
    assert target.main(_cli(tmp_path, raw)) == 1
    assert not (tmp_path / "out" / OUTPUT).exists()


def test_main_required_runlog_failure_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_source() -> tuple[str, str]:
        raise RuntimeError("no source")

    monkeypatch.setattr(target, "source_snapshot", no_source)
    assert target.main(_cli(tmp_path)) == 1
    out = tmp_path / "out"
    assert not (out / OUTPUT).exists()
    assert not list(out.glob("intensity_*"))


def test_main_optional_runlog_failure_still_writes_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_source() -> tuple[str, str]:
        raise RuntimeError("no source")

    monkeypatch.setattr(target, "source_snapshot", no_source)
    assert target.main([*_cli(tmp_path), "--no-require-run-log"]) == 0
    assert (tmp_path / "out" / OUTPUT).exists()
    assert not (tmp_path / "out" / RUNLOG).exists()
