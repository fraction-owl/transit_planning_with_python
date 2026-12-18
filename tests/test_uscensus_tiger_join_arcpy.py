"""Tests for scripts/national_data_tools/uscensus_tiger_join_arcpy.py.

ArcPy is unavailable outside ArcGIS Pro, so a minimal stand-in module is installed
for the import. Tests exercise the CSV stage, exit codes and layer selection
with simulated geoprocessing calls. One additional test requires ArcGIS Pro.
"""

from __future__ import annotations

import importlib
import logging
import sys
import types
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

MODULE = "scripts.national_data_tools.uscensus_tiger_join_arcpy"

_BLOCKS = ("1000000US110010001001001", "1000000US110010001001002", "1000000US240310001001001")
_TRACTS = ("1400000US11001000100", "1400000US24031000100")
FIPS_FIXTURE = Path("tests/fixtures/planning_settings/county_fips.txt")


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    """Import the script against a stand-in ``arcpy`` without leaking either module."""
    stub = types.ModuleType("arcpy")
    stub.env = types.SimpleNamespace(overwriteOutput=False)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "arcpy", stub)
    sys.modules.pop(MODULE, None)
    yield importlib.import_module(MODULE)
    sys.modules.pop(MODULE, None)


def _write_csv(path: Path, header: str, *rows: str) -> None:
    labels = ",".join(["label"] * len(header.split(",")))
    path.write_text("\n".join([header, labels, *rows]) + "\n", encoding="utf-8")


def _write_pop(folder: Path) -> None:
    _write_csv(
        folder / "DECENNIALPL2020.P1-Data.csv",
        "GEO_ID,NAME,P1_001N",
        *[f"{geo},Block,{100 * (i + 1)}" for i, geo in enumerate(_BLOCKS)],
    )


def test_county_filter_uses_block_id_after_tract_merge(
    mod: types.ModuleType, tmp_path: Path
) -> None:
    # A tract table makes the block<->tract merge suffix GEO_ID into GEO_ID_blk /
    # GEO_ID_trt; the county filter used to read the vanished GEO_ID and raise KeyError.
    _write_pop(tmp_path)
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    _write_csv(
        tmp_path / "ACSDT5Y2024.B19001-Data.csv",
        f"GEO_ID,NAME,{bands}",
        *[f"{tract},Tract," + ",".join(["10"] * 11) for tract in _TRACTS],
    )
    df = mod.build_joined_table_from_folder(tmp_path, county_fips_filter=["11001"])
    assert sorted(df["GEO_ID_blk"]) == sorted(_BLOCKS[:2])


def test_county_filter_without_tract_tables(mod: types.ModuleType, tmp_path: Path) -> None:
    _write_pop(tmp_path)
    df = mod.build_joined_table_from_folder(tmp_path, county_fips_filter=["24031"])
    assert df["GEO_ID"].tolist() == [_BLOCKS[2]]


def test_county_filter_from_fips_file_replaces_inline_list(
    mod: types.ModuleType, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # tests/fixtures/planning_settings/county_fips.txt lists 11001, 24031 and 51059. The file
    # replaces the inline list (51013 here), so the 24033 block is dropped and the rest kept.
    _write_csv(
        tmp_path / "DECENNIALPL2020.P1-Data.csv",
        "GEO_ID,NAME,P1_001N",
        *[f"{geo},Block,100" for geo in (*_BLOCKS, "1000000US240330001001001")],
    )
    with caplog.at_level(logging.WARNING):
        codes = mod.resolve_fips_filter(["51013"], FIPS_FIXTURE)
    assert codes == ["11001", "24031", "51059"]
    assert "ignoring the inline list" in caplog.text
    df = mod.build_joined_table_from_folder(tmp_path, county_fips_filter=codes)
    assert sorted(df["GEO_ID"]) == sorted(_BLOCKS)


def _configure_main(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **overrides: Any
) -> list[str]:
    """Point the path settings under *tmp_path*, apply *overrides*, and collect AddError calls.

    The census folder is never created, so a run that gets past configuration fails
    in the CSV stage, before any geoprocessing call.
    """
    settings = {
        "INPUT_CSV_DIR": str(tmp_path / "census"),
        "INPUT_SHP_DIR": str(tmp_path / "tiger"),
        "INTERMEDIATE_COMBINED_CSV": str(tmp_path / "out" / "combined_blocks.csv"),
        "INTERMEDIATE_MERGED_SHP": str(tmp_path / "out" / "merged_blocks.shp"),
        "FINAL_JOINED_FEATURES": str(tmp_path / "out" / "blocks_with_attrs.shp"),
        **overrides,
    }
    for name, value in settings.items():
        monkeypatch.setattr(mod, name, value)
    gp_errors: list[str] = []
    monkeypatch.setattr(mod.arcpy, "AddError", gp_errors.append, raising=False)
    return gp_errors


def test_main_returns_2_when_fips_file_is_unusable(
    mod: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The fixture lists no codes, so the run stops before the CSV stage.
    gp_errors = _configure_main(
        mod,
        monkeypatch,
        tmp_path,
        FIPS_FILE="tests/fixtures/planning_settings/county_fips_no_codes.txt",
    )
    with caplog.at_level(logging.ERROR):
        assert mod.main() == 2
    assert "lists no codes" in caplog.text
    assert any("lists no codes" in msg for msg in gp_errors)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "setting",
    [
        "INPUT_CSV_DIR",
        "INPUT_SHP_DIR",
        "INTERMEDIATE_COMBINED_CSV",
        "INTERMEDIATE_MERGED_SHP",
        "FINAL_JOINED_FEATURES",
    ],
)
def test_main_returns_2_when_a_path_is_a_placeholder(
    mod: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setting: str,
) -> None:
    # run_pipeline() checks all five paths. An output placeholder used to make it
    # return None, so main() reported success (0) after doing nothing.
    _configure_main(mod, monkeypatch, tmp_path, **{setting: getattr(mod, f"_DEFAULT_{setting}")})
    with caplog.at_level(logging.INFO):
        assert mod.main() == 2
    assert f"{setting} is still the placeholder value" in caplog.text
    assert "Script completed successfully" not in caplog.text


def test_main_returns_1_when_a_pipeline_stage_fails(
    mod: types.ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    gp_errors = _configure_main(mod, monkeypatch, tmp_path)
    with caplog.at_level(logging.INFO):
        assert mod.main() == 1
    assert "No POP_FILES (P1) found" in caplog.text
    assert any(msg.startswith("Pipeline failed:") for msg in gp_errors)
    assert "Script completed successfully" not in caplog.text


def test_duplicated_inputs_do_not_multiply_rows(mod: types.ModuleType, tmp_path: Path) -> None:
    # The same block and tract rows supplied twice used to fan out to 2 x 2 rows per
    # block; identical repeats now collapse before any merge.
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    for sub in ("a", "b"):
        folder = tmp_path / sub
        folder.mkdir()
        _write_pop(folder)
        _write_csv(
            folder / "ACSDT5Y2024.B19001-Data.csv",
            f"GEO_ID,NAME,{bands}",
            *[f"{tract},Tract," + ",".join(["10"] * 11) for tract in _TRACTS],
        )
    df = mod.build_joined_table_from_folder(tmp_path)
    assert sorted(df["GEO_ID_blk"].dropna()) == sorted(_BLOCKS)


def test_conflicting_vintages_are_rejected(mod: types.ModuleType, tmp_path: Path) -> None:
    _write_pop(tmp_path)
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    for vintage, value in (("ACSDT5Y2023", "10"), ("ACSDT5Y2024", "12")):
        _write_csv(
            tmp_path / f"{vintage}.B19001-Data.csv",
            f"GEO_ID,NAME,{bands}",
            f"{_TRACTS[0]},Tract," + ",".join([value] * 11),
        )
    with pytest.raises(ValueError, match="conflicting"):
        mod.build_joined_table_from_folder(tmp_path)


def test_lep_counts_every_less_than_very_well_row(mod: types.ModuleType, tmp_path: Path) -> None:
    # Each C16001 estimate holds a distinct value, so a missing LEP row (_029E,
    # Tagalog) or a stray "very well" row (_037E) changes the total.
    _write_pop(tmp_path)
    codes = [f"C16001_{n:03d}E" for n in range(1, 39)]
    _write_csv(
        tmp_path / "ACSDT5Y2024.C16001-Data.csv",
        "GEO_ID,NAME," + ",".join(codes),
        f"{_TRACTS[0]},Tract," + ",".join(str(n) for n in range(1, 39)),
    )
    df = mod.build_joined_table_from_folder(tmp_path, county_fips_filter=["11001"])
    lep_rows = (5, 8, 11, 14, 17, 20, 23, 26, 29, 32, 35, 38)
    # The tract's LEP total, split across its two blocks by population (100 vs 200).
    assert df["LEP_CNT"].sum() == pytest.approx(sum(lep_rows))
    assert sorted(df["LEP_CNT"]) == pytest.approx([sum(lep_rows) / 3, sum(lep_rows) * 2 / 3])
    assert "TGL_NWELL" in df.columns


def test_tract_counts_are_split_across_blocks(mod: types.ModuleType, tmp_path: Path) -> None:
    # Count allocation: a tract count is split by block households (income) or block
    # population (everything else), summing back to the tract total, and the table
    # is marked so the demographics script reads the counts as block counts.
    _write_pop(tmp_path)
    _write_csv(
        tmp_path / "DECENNIALDHC2020.H9-Data.csv",
        "GEO_ID,H9_001N",
        f"{_BLOCKS[0]},10",
        f"{_BLOCKS[1]},30",
        f"{_BLOCKS[2]},50",
    )
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    _write_csv(
        tmp_path / "ACSDT5Y2024.B19001-Data.csv",
        f"GEO_ID,NAME,{bands}",
        f"{_TRACTS[0]},Tract,100," + ",".join(["8"] * 10),
    )
    df = mod.build_joined_table_from_folder(tmp_path, county_fips_filter=["11001"])
    df = df.sort_values("GEO_ID_blk")
    assert df["HH_LOWINC"].tolist() == pytest.approx([20.0, 60.0])  # 80 split 10:30
    assert df["PCT_LOWINC"].tolist() == pytest.approx([0.8, 0.8])  # tract rate kept
    assert set(df[mod.COUNT_ALLOCATION_FIELD]) == {1}


def _write_b19001(path: Path, *rows: tuple[str, int, int]) -> None:
    """Write a B19001 file of (GEO_ID, total households, households under $10k) rows."""
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    _write_csv(
        path,
        f"GEO_ID,NAME,{bands}",
        *[f"{geo},Area,{hh},{low}," + ",".join(["0"] * 9) for geo, hh, low in rows],
    )


def test_block_group_rows_roll_up_to_tract(mod: types.ModuleType, tmp_path: Path) -> None:
    # Issue #181: block-group rows (12-digit key) used to match no block. Summed to
    # the tract first, they split across the tract's blocks like a tract download.
    _write_pop(tmp_path)
    _write_b19001(
        tmp_path / "ACSDT5Y2024.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    df = mod.build_joined_table_from_folder(tmp_path, county_fips_filter=["11001"])
    df = df.sort_values("GEO_ID_blk")
    # 80 split by block population 100:200 (no H9, so households fall back to population).
    assert df["HH_LOWINC"].tolist() == pytest.approx([80 / 3, 160 / 3])
    assert df["PCT_LOWINC"].tolist() == pytest.approx([0.8, 0.8])


def test_tract_and_block_group_of_same_table_are_rejected(
    mod: types.ModuleType, tmp_path: Path
) -> None:
    _write_pop(tmp_path)
    _write_b19001(tmp_path / "tract.B19001-Data.csv", (_TRACTS[0], 100, 80))
    _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    with pytest.raises(ValueError, match="more than one geography level"):
        mod.build_joined_table_from_folder(tmp_path)


def test_block_group_download_missing_part_of_a_tract_warns(
    mod: types.ModuleType, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Both DC blocks (with residents) sit in block group 1; the download has only group 2.
    _write_pop(tmp_path)
    _write_b19001(tmp_path / "ACSDT5Y2024.B19001-Data.csv", ("1500000US110010001002", 40, 30))
    with caplog.at_level(logging.WARNING):
        mod.build_joined_table_from_folder(tmp_path, county_fips_filter=["11001"])
    assert "INCOME_FILES: 1 tract(s) (e.g. 11001000100)" in caplog.text
    assert "110010001001" in caplog.text and "300 residents" in caplog.text


@pytest.mark.parametrize("matched", [True, False])
def test_prefilter_layers_before_arcgis_merge(
    mod: Any, monkeypatch: pytest.MonkeyPatch, matched: bool
) -> None:
    layers: dict[str, str] = {}
    deleted = []

    def make_layer(path: str, name: str, query: str) -> None:
        assert "STATEFP20 = '01' AND COUNTYFP20 IN ('001','003')" in query
        assert "STATEFP20 = '51' AND COUNTYFP20 IN ('059')" in query
        layers[name] = path

    def merge(names: list[str]) -> str:
        assert not deleted
        assert [layers[n] for n in names] == ["va.shp"]
        return "merged"

    mod.arcpy.ListFields = lambda _: [
        types.SimpleNamespace(name=n) for n in ("STATEFP20", "COUNTYFP20")
    ]
    mod.arcpy.AddFieldDelimiters = lambda _, name: name
    mod.arcpy.management = types.SimpleNamespace(
        MakeFeatureLayer=make_layer,
        GetCount=lambda name: types.SimpleNamespace(
            getOutput=lambda _: "1" if matched and layers[name] == "va.shp" else "0"
        ),
        Delete=deleted.append,
    )
    monkeypatch.setattr(mod, "merge_shapefiles", merge)
    paths = ["dc.shp", "va.shp"]
    codes = ["01001", "01003", "51059"]
    if matched:
        assert mod.merge_county_blocks(paths, codes) == "merged"
    else:
        with pytest.raises(ValueError, match="No TIGER blocks"):
            mod.merge_county_blocks(paths, codes)
    assert deleted == list(layers)
    assert list(layers.values()) == paths


def test_native_tiger_county_selection(tmp_path: Path) -> None:
    """Check actual definition queries and Merge against the repository fixtures."""
    arcpy = pytest.importorskip("arcpy", reason="Requires ArcGIS Pro")
    job = importlib.import_module(MODULE)
    paths = []
    for state in ("11", "24"):
        stem = f"tl_2025_{state}_tabblock20_sample"
        with zipfile.ZipFile(Path("tests/fixtures/census") / f"{stem}.zip") as archive:
            archive.extractall(tmp_path)
        paths.append(str(tmp_path / f"{stem}.shp"))
    with arcpy.EnvManager(overwriteOutput=True, extent=None):
        merged = job.merge_county_blocks(paths, ["11001"])
        try:
            with arcpy.da.SearchCursor(merged, ["GEOID20"]) as cursor:
                codes = [str(row[0])[:5] for row in cursor]
            assert codes == ["11001"] * 14
        finally:
            arcpy.management.Delete(merged)
