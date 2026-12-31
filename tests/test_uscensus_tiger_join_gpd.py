"""Tests for scripts/national_data_tools/uscensus_tiger_join_gpd.py."""

from __future__ import annotations

import gzip
import logging
import shutil
import zipfile
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point, box

from scripts.national_data_tools import uscensus_tiger_join_gpd as mod

FIXTURE_DIR = Path("tests/fixtures")
FIXTURE_ZIPS = (
    "tl_2025_11_tabblock20_sample.zip",
    "tl_2025_24_tabblock20_sample.zip",
    "tl_2025_51_tabblock20_sample.zip",
)
EXPECTED_COUNTS = (14, 40, 59)
EXPECTED_TOTAL = sum(EXPECTED_COUNTS)

# Block GEO_ID: positions [9:20] → "11001000100" (tract), [9:24] → "110010001001001" (block)
_BLOCK_GEO_ID = "1000000US110010001001001"
_TRACT_GEO_ID = "1400000US11001000100"
_COUNTY_FIPS = "11001"


# =============================================================================
# Helpers
# =============================================================================


def _census_csv(header: str, label: str, *data_rows: str) -> str:
    """Return a Census-style CSV string with a human-readable label row at index 1."""
    return "\n".join([header, label, *data_rows]) + "\n"


def _write_plain_csv(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def _write_gz_csv(path: Path, content: str) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(content)


def _write_zip_csv(zip_path: Path, csv_name: str, content: str) -> None:
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(csv_name, content)


# =============================================================================
# Shared fixtures
# =============================================================================


@pytest.fixture()
def tiger_dir(tmp_path: Path) -> Path:
    """Stage all three TIGER zip fixtures in an isolated directory."""
    staged = tmp_path / "tiger"
    staged.mkdir()
    for name in FIXTURE_ZIPS:
        shutil.copy(FIXTURE_DIR / "census" / name, staged / name)
    return staged


@pytest.fixture()
def minimal_block_files(tmp_path: Path) -> dict[str, list[str]]:
    """Minimal block-level CSV fixtures for build_joined_table."""
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    wac_path = tmp_path / "wac_S000_JT00.csv.gz"

    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geography,Geographic Area Name,!!Total:",
            f"{_BLOCK_GEO_ID},Test Block,100",
        ),
    )
    _write_plain_csv(
        hh_path,
        _census_csv("GEO_ID,H9_001N", "Geography,!!Total:", f"{_BLOCK_GEO_ID},40"),
    )
    _write_gz_csv(wac_path, "w_geocode,C000,CE01,CE02,CE03\n110010001001001,50,10,15,25\n")
    return {
        "pop_files": [str(pop_path)],
        "hh_files": [str(hh_path)],
        "jobs_files": [str(wac_path)],
    }


# =============================================================================
# _token_match
# =============================================================================


def test_token_match_single_token_present() -> None:
    assert mod._token_match("DECENNIALPL2020.P1-Data.csv", ("P1",)) is True


def test_token_match_single_token_absent() -> None:
    assert mod._token_match("DECENNIALPL2020.P1-Data.csv", ("H9",)) is False


def test_token_match_is_case_insensitive() -> None:
    assert mod._token_match("dc_wac_S000_JT00_2023.csv.gz", ("_s000_jt00_",)) is True


def test_token_match_all_tokens_must_match() -> None:
    assert mod._token_match("ACSDT5Y2024.B19001-Data.csv", ("B19001", "ACSDT5Y2024")) is True


def test_token_match_partial_tokens_fails() -> None:
    assert mod._token_match("ACSDT5Y2024.B19001-Data.csv", ("B19001", "DECENNIAL")) is False


def test_token_match_string_token_treated_as_single() -> None:
    assert mod._token_match("my_P1_file-Data.csv", "P1") is True


# =============================================================================
# discover_census_files
# =============================================================================


def test_discover_census_files_finds_data_csv(tmp_path: Path) -> None:
    (tmp_path / "DECENNIALPL2020.P1-Data.csv").write_text("x")
    result = mod.discover_census_files(tmp_path, {"POP": ("P1",)})
    assert len(result["POP"]) == 1
    assert result["POP"][0].endswith("P1-Data.csv")


def test_discover_census_files_finds_csv_gz(tmp_path: Path) -> None:
    (tmp_path / "dc_wac_S000_JT00_2023.csv.gz").write_bytes(b"")
    result = mod.discover_census_files(tmp_path, {"JOBS": ("_S000_JT00_",)})
    assert len(result["JOBS"]) == 1


def test_discover_census_files_finds_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "ACSDT5Y2024.B19001-Data.zip"
    _write_zip_csv(zip_path, "ACSDT5Y2024.B19001-Data.csv", "GEO_ID\n")
    result = mod.discover_census_files(tmp_path, {"INCOME": ("B19001",)})
    assert len(result["INCOME"]) == 1


def test_discover_census_files_ignores_unmatched_files(tmp_path: Path) -> None:
    (tmp_path / "README.txt").write_text("hello")
    (tmp_path / "some_other-Data.csv").write_text("x")
    result = mod.discover_census_files(tmp_path, {"POP": ("P1",)})
    assert result["POP"] == []


def test_discover_census_files_results_are_sorted(tmp_path: Path) -> None:
    for name in ["z_P1-Data.csv", "a_P1-Data.csv", "m_P1-Data.csv"]:
        (tmp_path / name).write_text("x")
    result = mod.discover_census_files(tmp_path, {"POP": ("P1",)})
    assert result["POP"] == sorted(result["POP"])


def test_discover_census_files_recurses_into_subdirs(tmp_path: Path) -> None:
    sub = tmp_path / "sub" / "deeper"
    sub.mkdir(parents=True)
    (sub / "P1-Data.csv").write_text("x")
    result = mod.discover_census_files(tmp_path, {"POP": ("P1",)})
    assert len(result["POP"]) == 1


def test_discover_census_files_drops_in_place_zip_extraction(tmp_path: Path) -> None:
    """A ZIP plus its in-place unzip must resolve to a single source (no double read)."""
    content = "GEO_ID,val\n1400000US11001000100,5\n"
    zip_path = tmp_path / "ACSST5Y2024.S0801_20260613T122436.zip"
    _write_zip_csv(zip_path, "ACSST5Y2024.S0801-Data.csv", content)
    extracted = tmp_path / zip_path.stem / "ACSST5Y2024.S0801-Data.csv"
    extracted.parent.mkdir(parents=True)
    extracted.write_text(content, encoding="utf-8")

    result = mod.discover_census_files(tmp_path, {"COMMUTE": ("S0801",)})
    assert len(result["COMMUTE"]) == 1
    assert result["COMMUTE"][0].endswith(".zip")


def test_discover_census_files_keeps_distinct_csv_with_same_basename(tmp_path: Path) -> None:
    """A different-sized table sharing a base name (e.g. another geography) is kept."""
    zip_path = tmp_path / "geoA" / "ACSST5Y2024.S0801_a.zip"
    zip_path.parent.mkdir(parents=True)
    _write_zip_csv(zip_path, "ACSST5Y2024.S0801-Data.csv", "GEO_ID,val\n1400000US11001,5\n")
    loose = tmp_path / "geoB" / "ACSST5Y2024.S0801-Data.csv"
    loose.parent.mkdir(parents=True)
    loose.write_text("GEO_ID,val\n1400000US24031,999999\n", encoding="utf-8")

    result = mod.discover_census_files(tmp_path, {"COMMUTE": ("S0801",)})
    assert len(result["COMMUTE"]) == 2


# =============================================================================
# _read_csv_any
# =============================================================================


def test_read_csv_any_plain_csv(tmp_path: Path) -> None:
    p = tmp_path / "test-Data.csv"
    _write_plain_csv(p, "a,b\n1,2\n3,4\n")
    df = mod._read_csv_any(p)
    assert list(df.columns) == ["a", "b"]
    assert len(df) == 2


def test_read_csv_any_csv_gz(tmp_path: Path) -> None:
    p = tmp_path / "test.csv.gz"
    _write_gz_csv(p, "a,b\n1,2\n")
    df = mod._read_csv_any(p)
    assert len(df) == 1
    assert df["a"].iloc[0] == 1


def test_read_csv_any_zip_with_data_csv(tmp_path: Path) -> None:
    zip_path = tmp_path / "bundle.zip"
    _write_zip_csv(zip_path, "bundle-Data.csv", "x,y\n10,20\n")
    df = mod._read_csv_any(zip_path)
    assert list(df.columns) == ["x", "y"]
    assert df["x"].iloc[0] == 10


def test_read_csv_any_zip_missing_data_csv_raises(tmp_path: Path) -> None:
    zip_path = tmp_path / "empty.zip"
    _write_zip_csv(zip_path, "notes.txt", "no csv here")
    with pytest.raises(FileNotFoundError):
        mod._read_csv_any(zip_path)


# =============================================================================
# _fill_numeric_only
# =============================================================================


def test_fill_numeric_only_fills_numeric_nans() -> None:
    df = pd.DataFrame({"a": [1.0, float("nan")], "b": [float("nan"), 3.0]})
    result = mod._fill_numeric_only(df)
    assert result["a"].iloc[1] == 0
    assert result["b"].iloc[0] == 0


def test_fill_numeric_only_leaves_object_columns_untouched() -> None:
    df = pd.DataFrame({"a": [1.0, float("nan")], "name": ["Alice", None]})
    result = mod._fill_numeric_only(df)
    assert pd.isna(result["name"].iloc[1])


# =============================================================================
# _clean_name_cols
# =============================================================================


def test_clean_name_cols_strips_control_chars() -> None:
    df = pd.DataFrame({"NAME": ["foo\r\nbar", "baz\ttab"]})
    mod._clean_name_cols(df)
    assert df["NAME"].iloc[0] == "foo bar"
    assert df["NAME"].iloc[1] == "baz tab"


def test_clean_name_cols_only_touches_name_prefixed_columns() -> None:
    df = pd.DataFrame({"NAME": ["a\nb"], "OTHER": ["c\nd"]})
    mod._clean_name_cols(df)
    assert df["OTHER"].iloc[0] == "c\nd"


# =============================================================================
# _merge_on_geo_id
# =============================================================================


def test_merge_on_geo_id_outer_merges_on_geo_id() -> None:
    left = pd.DataFrame({"GEO_ID": ["A", "B"], "pop": [10, 20]})
    right = pd.DataFrame({"GEO_ID": ["B", "C"], "jobs": [5, 15]})
    result = mod._merge_on_geo_id(left, right)
    assert set(result["GEO_ID"]) == {"A", "B", "C"}
    assert result.loc[result["GEO_ID"] == "B", "pop"].iloc[0] == 20
    assert result.loc[result["GEO_ID"] == "B", "jobs"].iloc[0] == 5


def test_merge_on_geo_id_left_empty_returns_right() -> None:
    right = pd.DataFrame({"GEO_ID": ["A"], "pop": [5]})
    result = mod._merge_on_geo_id(pd.DataFrame(), right)
    assert len(result) == 1
    assert "pop" in result.columns


def test_merge_on_geo_id_right_empty_returns_left() -> None:
    left = pd.DataFrame({"GEO_ID": ["A"], "pop": [5]})
    result = mod._merge_on_geo_id(left, pd.DataFrame())
    assert len(result) == 1


def test_merge_on_geo_id_drops_duplicate_columns() -> None:
    left = pd.DataFrame({"GEO_ID": ["A"], "NAME": ["Left"], "pop": [5]})
    right = pd.DataFrame({"GEO_ID": ["A"], "NAME": ["Right"], "jobs": [10]})
    result = mod._merge_on_geo_id(left, right)
    assert result.columns.tolist().count("NAME") == 1


# =============================================================================
# _drop_unfriendly_cols
# =============================================================================


def test_drop_unfriendly_cols_removes_raw_census_codes() -> None:
    # NP001E matches ^[A-Z]{2,}\d{3,}.*
    df = pd.DataFrame({"GEO_ID": ["A"], "NP001E": [100], "total_pop": [200]})
    result = mod._drop_unfriendly_cols(df)
    assert "NP001E" not in result.columns
    assert "total_pop" in result.columns
    assert "GEO_ID" in result.columns


def test_drop_unfriendly_cols_keeps_friendly_columns() -> None:
    df = pd.DataFrame({"GEO_ID": ["A"], "low_income": [5], "perc_lep": [0.1]})
    result = mod._drop_unfriendly_cols(df)
    assert list(result.columns) == ["GEO_ID", "low_income", "perc_lep"]


# =============================================================================
# _load_and_concat
# =============================================================================


def test_load_and_concat_empty_list_returns_empty_df() -> None:
    result = mod._load_and_concat([])
    assert result.empty


def test_load_and_concat_reads_and_skips_label_row(tmp_path: Path) -> None:
    p = tmp_path / "p1-Data.csv"
    _write_plain_csv(p, "GEO_ID,NAME,P1_001N\nlabel,label,label\nA,Area A,50\n")
    result = mod._load_and_concat([str(p)], skiprows=[1])
    assert len(result) == 1
    assert result["P1_001N"].iloc[0] == 50


def test_load_and_concat_concatenates_multiple_files(tmp_path: Path) -> None:
    for i, name in enumerate(["a-Data.csv", "b-Data.csv"]):
        (tmp_path / name).write_text(f"GEO_ID,val\nGEO_{i},{i * 10}\n", encoding="utf-8")
    result = mod._load_and_concat([str(tmp_path / "a-Data.csv"), str(tmp_path / "b-Data.csv")])
    assert len(result) == 2


def test_load_and_concat_applies_column_rename(tmp_path: Path) -> None:
    p = tmp_path / "pop-Data.csv"
    _write_plain_csv(p, "GEO_ID,NAME,P1_001N\nlabel,label,label\nA,Area A,42\n")
    result = mod._load_and_concat([str(p)], skiprows=[1], rename={"P1_001N": "total_pop"})
    assert "total_pop" in result.columns
    assert result["total_pop"].iloc[0] == 42


def test_load_and_concat_rejects_conflicting_duplicate_geo_ids(tmp_path: Path) -> None:
    # Two vintages of one table disagree on a GEO_ID: keeping either would silently
    # pick a vintage, so the load fails and names both files.
    a = tmp_path / "ACSDT5Y2023.B19001-Data.csv"
    b = tmp_path / "ACSDT5Y2024.B19001-Data.csv"
    _write_plain_csv(a, "GEO_ID,val\n1400000US11001000100,10\n")
    _write_plain_csv(b, "GEO_ID,val\n1400000US11001000100,99\n")
    with pytest.raises(ValueError, match="conflicting") as excinfo:
        mod._load_and_concat([str(a), str(b)])
    assert a.name in str(excinfo.value)
    assert b.name in str(excinfo.value)


def test_load_and_concat_collapses_identical_duplicate_rows(tmp_path: Path) -> None:
    # The same data supplied twice (NAME label aside) is harmless: one row survives.
    a = tmp_path / "copy1.B19001-Data.csv"
    b = tmp_path / "copy2.B19001-Data.csv"
    _write_plain_csv(a, "GEO_ID,NAME,val\n1400000US11001000100,Tract 1; DC,10\n")
    _write_plain_csv(b, "GEO_ID,NAME,val\n1400000US11001000100,Census Tract 1 (DC),10\n")
    result = mod._load_and_concat([str(a), str(b)])
    assert len(result) == 1
    assert result["val"].iloc[0] == 10
    assert mod._SOURCE_COL not in result.columns


def test_load_and_concat_keeps_distinct_geo_ids(tmp_path: Path) -> None:
    a = tmp_path / "a-Data.csv"
    b = tmp_path / "b-Data.csv"
    _write_plain_csv(a, "GEO_ID,val\nX,1\n")
    _write_plain_csv(b, "GEO_ID,val\nY,2\n")
    assert len(mod._load_and_concat([str(a), str(b)])) == 2


def test_load_and_concat_dedupe_key_none_disables(tmp_path: Path) -> None:
    a = tmp_path / "a-Data.csv"
    _write_plain_csv(a, "GEO_ID,val\nX,1\nX,2\n")
    assert len(mod._load_and_concat([str(a)], dedupe_key=None)) == 2


def test_load_and_concat_checks_duplicates_on_alternate_key(tmp_path: Path) -> None:
    # LODES files key on w_geocode, not GEO_ID: two WAC vintages that disagree on a
    # block are rejected there, while an identical repeat collapses.
    a = tmp_path / "wac_2021.csv"
    b = tmp_path / "wac_2022.csv"
    _write_plain_csv(a, "w_geocode,C000\n110010001001001,50\n")
    _write_plain_csv(b, "w_geocode,C000\n110010001001001,77\n")
    with pytest.raises(ValueError, match="w_geocode"):
        mod._load_and_concat([str(a), str(b)], dedupe_key="w_geocode")

    _write_plain_csv(b, "w_geocode,C000\n110010001001001,50\n")
    result = mod._load_and_concat([str(a), str(b)], dedupe_key="w_geocode")
    assert result["C000"].tolist() == [50]


def test_token_match_requires_whole_table_code() -> None:
    # Race-iteration tables and longer codes sharing a prefix are different tables.
    assert mod._token_match("ACSDT5Y2024.B19001A-Data.csv", ("B19001",)) is False
    assert mod._token_match("DECENNIALDHC2020.P12-Data.csv", ("P1",)) is False
    assert mod._token_match("DECENNIALDP2020.DP1-Data.csv", ("P1",)) is False
    assert mod._token_match("ACSDT5Y2024.B19001_2026-05-23T135307.zip", ("B19001",)) is True


def test_token_match_pins_vintage_with_product_code() -> None:
    sig = ("ACSDT5Y2024", "B19001")
    assert mod._token_match("ACSDT5Y2024.B19001-Data.csv", sig) is True
    assert mod._token_match("ACSDT5Y2023.B19001-Data.csv", sig) is False


def test_discover_census_files_keeps_same_size_csv_with_different_content(
    tmp_path: Path,
) -> None:
    # Same base name and byte size as the ZIP member, but different bytes: not a
    # copy of the archive, so it must not be dropped as one.
    zip_path = tmp_path / "ACSST5Y2024.S0801_a.zip"
    _write_zip_csv(zip_path, "ACSST5Y2024.S0801-Data.csv", "GEO_ID,val\n1400000US11001,5\n")
    loose = tmp_path / "other" / "ACSST5Y2024.S0801-Data.csv"
    loose.parent.mkdir()
    loose.write_text("GEO_ID,val\n1400000US11001,7\n", encoding="utf-8")

    result = mod.discover_census_files(tmp_path, {"COMMUTE": ("S0801",)})
    assert len(result["COMMUTE"]) == 2


# =============================================================================
# _ensure_fips_column_df  (DataFrame version)
# =============================================================================


def test_ensure_fips_column_df_creates_five_digit_fips() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID]})
    mod._ensure_fips_column_df(df)
    assert "FIPS" in df.columns
    assert df["FIPS"].iloc[0] == _COUNTY_FIPS


def test_ensure_fips_column_df_is_idempotent() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "FIPS": ["99999"]})
    mod._ensure_fips_column_df(df)
    assert df["FIPS"].iloc[0] == "99999"


def test_ensure_fips_column_df_uses_fallback_geo_id_column() -> None:
    df = pd.DataFrame({"GEO_ID_blk": [_BLOCK_GEO_ID]})
    mod._ensure_fips_column_df(df)
    assert df["FIPS"].iloc[0] == _COUNTY_FIPS


def test_ensure_fips_column_df_raises_when_no_geo_col() -> None:
    df = pd.DataFrame({"other": [1]})
    with pytest.raises(KeyError):
        mod._ensure_fips_column_df(df)


# =============================================================================
# _apply_fips_filter_df
# =============================================================================


def test_apply_fips_filter_df_keeps_only_matching_rows() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [_BLOCK_GEO_ID, "1000000US240310001001001"],
            "pop": [10, 20],
        }
    )
    result = mod._apply_fips_filter_df(df, fips=[_COUNTY_FIPS])
    assert len(result) == 1
    assert result["pop"].iloc[0] == 10


def test_apply_fips_filter_df_empty_fips_returns_unchanged() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "pop": [10]})
    assert len(mod._apply_fips_filter_df(df, fips=[])) == 1


def test_apply_fips_filter_df_none_returns_unchanged() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "pop": [10]})
    assert len(mod._apply_fips_filter_df(df, fips=None)) == 1


def test_apply_fips_filter_df_zero_pads_short_fips() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "pop": [10]})
    result = mod._apply_fips_filter_df(df, fips=["11001"])
    assert len(result) == 1


# =============================================================================
# Derivation functions
# =============================================================================


def test_derive_income_computes_low_income_sum_and_percentage() -> None:
    bands = [
        "sub_10k",
        "10k_15k",
        "15k_20k",
        "20k_25k",
        "25k_30k",
        "30k_35k",
        "35k_40k",
        "40k_45k",
        "45k_50k",
        "50k_60k",
    ]
    data: dict[str, Any] = {b: [10] for b in bands}
    data["total_hh"] = [100]
    data["GEO_ID"] = [_TRACT_GEO_ID]
    result = mod._derive_income(pd.DataFrame(data))
    assert result["low_income"].iloc[0] == 100
    assert result["perc_low_income"].iloc[0] == pytest.approx(1.0)
    assert "total_hh" not in result.columns


def test_derive_ethnicity_computes_minority_sum_and_percentage() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [_TRACT_GEO_ID],
            "total_pop": [200],
            "white": [110],
            "all_hisp": [30],
            "black": [30],
            "native": [5],
            "asian": [15],
            "pac_isl": [2],
            "other": [3],
            "multi": [5],
        }
    )
    result = mod._derive_ethnicity(df)
    # minority = total_pop - white = 90 = all_hisp(30) + the non-white NH race
    # categories (60): Hispanic/Latino residents must be included, not dropped.
    assert result["minority"].iloc[0] == 90
    assert result["perc_minority"].iloc[0] == pytest.approx(0.45)
    assert "total_pop" not in result.columns


def test_derive_language_computes_lep_percentage() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [_TRACT_GEO_ID],
            "total_lang_pop": [200],
            "spanish_engnwell": [20],
            "korean_engnwell": [10],
        }
    )
    result = mod._derive_language(df)
    assert result["all_nwell"].iloc[0] == 30
    assert result["perc_lep"].iloc[0] == pytest.approx(0.15)


def test_derive_language_zero_lang_pop_yields_zero_lep() -> None:
    df = pd.DataFrame({"GEO_ID": [_TRACT_GEO_ID], "total_lang_pop": [0], "spanish_engnwell": [0]})
    result = mod._derive_language(df)
    assert result["perc_lep"].iloc[0] == pytest.approx(0.0)


# Every C16001 "Speak English less than 'very well'" estimate -- the LEP rows. The
# "very well" rows (e.g. _037E, other languages) must never be counted as LEP.
_C16001_LEP_CODES = [f"C16001_{n:03d}E" for n in (5, 8, 11, 14, 17, 20, 23, 26, 29, 32, 35, 38)]


def _c16001_fixture() -> Path:
    return next((FIXTURE_DIR / "census").glob("ACSDT5Y2024.C16001_*.zip"))


def test_c16001_lep_codes_match_fixture_metadata() -> None:
    with zipfile.ZipFile(_c16001_fixture()) as zf:
        meta = zf.read("ACSDT5Y2024.C16001-Column-Metadata.csv").decode("utf-8-sig")
    # The metadata does not escape the quotes around "very well", so match on text.
    lep_codes = [
        line.split(",", 1)[0].strip('"')
        for line in meta.splitlines()
        if line.startswith('"C16001_') and "Estimate!!" in line and "less than" in line
    ]
    assert lep_codes == _C16001_LEP_CODES


def test_build_tract_df_lep_counts_every_less_than_very_well_row(tmp_path: Path) -> None:
    # Each estimate column holds a distinct value, so a missing LEP row or a stray
    # "very well" row changes the total.
    codes = [f"C16001_{n:03d}E" for n in range(1, 39)]
    values = {code: n for n, code in enumerate(codes, start=1)}
    path = tmp_path / "ACSDT5Y2024.C16001-Data.csv"
    _write_plain_csv(
        path,
        _census_csv(
            "GEO_ID,NAME," + ",".join(codes),
            "Geo,Name," + ",".join(["l"] * len(codes)),
            f"{_TRACT_GEO_ID},Tract," + ",".join(str(values[c]) for c in codes),
        ),
    )
    inputs = mod._TractInputs(
        income_files=[],
        ethnicity_files=[],
        language_files=[str(path)],
        vehicle_files=[],
        age_files=[],
        commute_files=[],
    )
    result = mod._build_tract_df(inputs)
    assert result["all_nwell"].iloc[0] == sum(values[c] for c in _C16001_LEP_CODES)


def test_build_tract_df_lep_matches_real_fixture() -> None:
    raw = mod._read_csv_any(_c16001_fixture(), skiprows=[1])
    expected = raw[_C16001_LEP_CODES].apply(pd.to_numeric, errors="coerce").fillna(0).sum().sum()
    inputs = mod._TractInputs(
        income_files=[],
        ethnicity_files=[],
        language_files=[str(_c16001_fixture())],
        vehicle_files=[],
        age_files=[],
        commute_files=[],
    )
    assert mod._build_tract_df(inputs)["all_nwell"].sum() == pytest.approx(expected)


def test_derive_vehicle_computes_low_vehicle_metrics() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [_TRACT_GEO_ID],
            "all_hhs": [100],
            "veh_0_all_hh": [20],
            "veh_1_all_hh": [40],
            "veh_1_hh_1": [15],
        }
    )
    result = mod._derive_vehicle(df)
    assert result["all_lo_veh_hh"].iloc[0] == 60
    assert result["perc_lo_veh"].iloc[0] == pytest.approx(0.6)
    assert result["perc_0_veh"].iloc[0] == pytest.approx(0.2)
    assert result["perc_1_veh"].iloc[0] == pytest.approx(0.4)
    assert result["perc_lo_veh_mod"].iloc[0] == pytest.approx(round(0.6 - 0.15, 3))


def test_derive_commute_reconstructs_counts_and_drops_mean() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [_TRACT_GEO_ID],
            "commute_workers": [1000],
            "perc_drove_alone": [80.0],
            "perc_carpool": [10.0],
            "perc_transit": [5.0],
            "perc_wfh": [4.0],
            "mean_travel_time": [22.5],
        }
    )
    result = mod._derive_commute(df)
    assert result["commute_transit"].iloc[0] == pytest.approx(50.0)
    assert result["commute_drove"].iloc[0] == pytest.approx(800.0)
    # The Census mean excludes the 40 home workers: 960 commuters x 22.5 min.
    assert result["commute_timed"].iloc[0] == pytest.approx(960.0)
    assert result["commute_person_min"].iloc[0] == pytest.approx(21_600.0)
    # Non-additive mean is dropped from this block-bound path (recoverable as
    # commute_person_min / commute_timed); the percentages ride along.
    assert "mean_travel_time" not in result.columns
    assert "perc_transit" in result.columns


def test_derive_commute_suppressed_mean_leaves_numerator_and_denominator() -> None:
    # Tract B's mean is suppressed: it must drop out of the minutes AND their
    # denominator, so the pooled mean still equals tract A's published 20 minutes.
    df = pd.DataFrame(
        {
            "GEO_ID": [_TRACT_GEO_ID, "1400000US11001000200"],
            "commute_workers": [1000, 500],
            "perc_drove_alone": [80.0, 80.0],
            "perc_carpool": [10.0, 10.0],
            "perc_transit": [5.0, 5.0],
            "perc_wfh": [10.0, 20.0],
            "mean_travel_time": ["20.0", "(X)"],
        }
    )
    result = mod._derive_commute(df)
    assert result["commute_timed"].tolist() == pytest.approx([900.0, 0.0])
    assert result["commute_person_min"].tolist() == pytest.approx([18_000.0, 0.0])
    pooled = result["commute_person_min"].sum() / result["commute_timed"].sum()
    assert pooled == pytest.approx(20.0)


def test_derive_age_computes_youth_and_elderly() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [_TRACT_GEO_ID],
            "total_pop": [1000],
            "m_15_17": [20],
            "f_15_17": [18],
            "m_18_19": [10],
            "f_18_19": [10],
            "m_20": [5],
            "f_20": [5],
            "m_21": [4],
            "f_21": [4],
            "m_65_66": [30],
            "f_65_66": [32],
            "m_67_69": [15],
            "f_67_69": [17],
            "m_70_74": [10],
            "f_70_74": [10],
            "m_75_79": [8],
            "f_75_79": [9],
            "m_80_84": [5],
            "f_80_84": [6],
            "m_a_85": [4],
            "f_a_85": [5],
        }
    )
    result = mod._derive_age(df)
    expected_youth = 20 + 18 + 10 + 10 + 5 + 5 + 4 + 4
    expected_elderly = 30 + 32 + 15 + 17 + 10 + 10 + 8 + 9 + 5 + 6 + 4 + 5
    assert result["all_youth"].iloc[0] == expected_youth
    assert result["all_elderly"].iloc[0] == expected_elderly
    assert result["perc_youth"].iloc[0] == pytest.approx(round(expected_youth / 1000, 3))
    assert "total_pop" not in result.columns


def test_derive_age_without_total_pop_skips_percentages() -> None:
    df = pd.DataFrame({"GEO_ID": [_TRACT_GEO_ID], "m_15_17": [10], "f_15_17": [10]})
    result = mod._derive_age(df)
    assert "perc_youth" not in result.columns
    assert result["all_youth"].iloc[0] == 20


# =============================================================================
# build_joined_table  (Stage 1 integration)
# =============================================================================


def test_build_joined_table_block_only_produces_rows(
    minimal_block_files: dict[str, list[str]],
) -> None:
    df = mod.build_joined_table(**minimal_block_files)
    assert len(df) >= 1
    assert "total_pop" in df.columns
    assert df["total_pop"].iloc[0] == 100


def test_build_joined_table_no_unfriendly_cols(
    minimal_block_files: dict[str, list[str]],
) -> None:
    df = mod.build_joined_table(**minimal_block_files)
    unfriendly = [c for c in df.columns if len(c) >= 5 and c[:2].isupper() and c[2:5].isdigit()]
    assert unfriendly == [], f"Raw Census codes leaked into output: {unfriendly}"


def test_build_joined_table_fips_filter_removes_other_counties(
    tmp_path: Path,
    minimal_block_files: dict[str, list[str]],
) -> None:
    pop2 = _census_csv(
        "GEO_ID,NAME,P1_001N",
        "Geography,Geographic Area Name,!!Total:",
        "1000000US240310001001001,Block 2,999",
    )
    pop_path2 = tmp_path / "P1b-Data.csv"
    _write_plain_csv(pop_path2, pop2)
    files = dict(minimal_block_files)
    files["pop_files"] = files["pop_files"] + [str(pop_path2)]

    df = mod.build_joined_table(**files, county_fips_filter=[_COUNTY_FIPS])
    assert all(df["FIPS"] == _COUNTY_FIPS)


def test_build_joined_table_keeps_leading_zero_in_lodes_geocode(tmp_path: Path) -> None:
    # Alabama (state FIPS 01): pandas reads w_geocode as an integer and drops the 0.
    pop_path = tmp_path / "P1-Data.csv"
    wac_path = tmp_path / "al_wac_S000_JT00_2023.csv.gz"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geography,Geographic Area Name,!!Total:",
            "1000000US010010201001000,Test Block,100",
        ),
    )
    _write_gz_csv(wac_path, "w_geocode,C000,CE01,CE02,CE03\n010010201001000,50,10,15,25\n")

    df = mod.build_joined_table(pop_files=[str(pop_path)], hh_files=[], jobs_files=[str(wac_path)])

    assert df[mod.GEO_ID_COL].tolist() == ["1000000US010010201001000"]
    assert df["total_pop"].iloc[0] == 100
    assert df["tot_empl"].iloc[0] == 50


def test_build_joined_table_with_income_files(tmp_path: Path) -> None:
    """Adding income files produces low_income and perc_low_income columns."""
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    income_path = tmp_path / "B19001-Data.csv"

    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geography,Area,!!Total:",
            f"{_BLOCK_GEO_ID},Block,100",
        ),
    )
    _write_plain_csv(
        hh_path,
        _census_csv(
            "GEO_ID,H9_001N",
            "Geography,!!Total:",
            f"{_BLOCK_GEO_ID},40",
        ),
    )
    bands = ",".join(
        [
            "B19001_001E",
            "B19001_002E",
            "B19001_003E",
            "B19001_004E",
            "B19001_005E",
            "B19001_006E",
            "B19001_007E",
            "B19001_008E",
            "B19001_009E",
            "B19001_010E",
            "B19001_011E",
            "B19001_012E",
            "B19001_013E",
            "B19001_014E",
            "B19001_015E",
            "B19001_016E",
        ]
    )
    _write_plain_csv(
        income_path,
        _census_csv(
            f"GEO_ID,NAME,{bands}",
            "Geography,Area Name," + ",".join(["label"] * 16),
            f"{_TRACT_GEO_ID},Test Tract,130,10,10,10,10,10,10,10,10,10,10,1,2,3,4,5",
        ),
    )
    df = mod.build_joined_table(
        pop_files=[str(pop_path)],
        hh_files=[str(hh_path)],
        jobs_files=[],
        income_files=[str(income_path)],
    )
    assert "low_income" in df.columns
    assert "perc_low_income" in df.columns
    assert df["low_income"].sum() == pytest.approx(100)
    assert df["60k_75k"].sum() == pytest.approx(1)
    assert df["150k_200k"].sum() == pytest.approx(5)


def test_build_joined_table_duplicate_topic_files_do_not_explode(tmp_path: Path) -> None:
    """Several files for one topic must not fan rows out into duplicate block keys.

    Regression: when a topic bucket gathered more than one file for the same
    geography (e.g. two ACS vintages, or race-iteration tables matched by the same
    signature), the repeated rows multiplied through the GEO_ID and block<->tract
    merges. That produced duplicate block keys, which aborted the Stage 3 ``1:1``
    join and left demographics absent from the bundle. Each block must stay unique.
    """
    blocks = ["1000000US110010001001001", "1000000US110010001001002"]
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geo,Name,!!Total:",
            f"{blocks[0]},Block 1,100",
            f"{blocks[1]},Block 2,200",
        ),
    )
    hh_path = tmp_path / "H9-Data.csv"
    _write_plain_csv(
        hh_path,
        _census_csv("GEO_ID,H9_001N", "Geo,!!Total:", f"{blocks[0]},40", f"{blocks[1]},80"),
    )
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    income_row = f"{_TRACT_GEO_ID},Tract,{','.join(['100'] * 11)}"
    income_csv = _census_csv(
        f"GEO_ID,NAME,{bands}", "Geo,Name," + ",".join(["lab"] * 11), income_row
    )
    # Two vintages of the same income table covering the same tract.
    inc1 = tmp_path / "ACSDT5Y2023.B19001-Data.csv"
    inc2 = tmp_path / "ACSDT5Y2024.B19001-Data.csv"
    _write_plain_csv(inc1, income_csv)
    _write_plain_csv(inc2, income_csv)

    df = mod.build_joined_table(
        pop_files=[str(pop_path)],
        hh_files=[str(hh_path)],
        jobs_files=[],
        income_files=[str(inc1), str(inc2)],
    )
    normalized = mod.normalize_attribute_keys(df)
    assert not normalized[mod.RIGHT_KEY].duplicated().any()
    assert normalized[mod.RIGHT_KEY].nunique() == len(blocks)
    # The kept income row still attaches to every block in the tract.
    assert "low_income" in df.columns


def test_build_joined_table_disaggregates_tract_count_to_blocks(tmp_path: Path) -> None:
    """A tract-level count is split across its blocks by population and sums back.

    The two blocks share one tract carrying 40 minority residents. Disaggregation must
    apportion that by block population (100 vs 300) into 10 and 30 -- not copy 40 onto
    each block -- so the parts still total the tract figure.
    """
    blocks = [("1000000US110010001001001", 100), ("1000000US110010001001002", 300)]
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geo,Name,!!Total:",
            *[f"{g},Block,{p}" for g, p in blocks],
        ),
    )
    hh_path = tmp_path / "H9-Data.csv"
    _write_plain_csv(
        hh_path,
        _census_csv("GEO_ID,H9_001N", "Geo,!!Total:", *[f"{g},{p // 2}" for g, p in blocks]),
    )
    eth_cols = "P9_001N,P9_002N,P9_005N,P9_006N,P9_007N,P9_008N,P9_009N,P9_010N,P9_011N"
    eth_path = tmp_path / "P9-Data.csv"
    _write_plain_csv(
        eth_path,
        _census_csv(
            f"GEO_ID,NAME,{eth_cols}",
            "Geo,Name," + ",".join(["lab"] * 9),
            # total_pop=200, all_hisp=0, white=160, black=40, rest 0 -> minority=40.
            f"{_TRACT_GEO_ID},Tract,200,0,160,40,0,0,0,0,0",
        ),
    )
    df = mod.build_joined_table(
        pop_files=[str(pop_path)],
        hh_files=[str(hh_path)],
        jobs_files=[],
        ethnicity_files=[str(eth_path)],
    ).sort_values("total_pop")
    assert df["minority"].tolist() == pytest.approx([10.0, 30.0])
    assert df["minority"].sum() == pytest.approx(40.0)


# =============================================================================
# disaggregate_tract_counts_to_blocks
# =============================================================================


def test_disaggregate_splits_count_by_weight_and_sums_back() -> None:
    df = pd.DataFrame(
        {
            "tract_id_synth": ["T", "T", "T"],
            "total_pop": [100, 300, 0],
            "minority": [40, 40, 40],  # tract total copied onto each block
        }
    )
    out = mod.disaggregate_tract_counts_to_blocks(df)
    assert out["minority"].tolist() == pytest.approx([10.0, 30.0, 0.0])
    assert out["minority"].sum() == pytest.approx(40.0)


def test_disaggregate_renames_source_to_output_column() -> None:
    df = pd.DataFrame({"tract_id_synth": ["T", "T"], "total_pop": [1, 1], "all_youth": [10, 10]})
    out = mod.disaggregate_tract_counts_to_blocks(df)
    assert "youth" in out.columns
    assert "all_youth" not in out.columns
    assert out["youth"].tolist() == pytest.approx([5.0, 5.0])


def test_disaggregate_commute_count_splits_by_population() -> None:
    df = pd.DataFrame(
        {
            "tract_id_synth": ["T", "T", "T"],
            "total_pop": [100, 300, 0],
            "commute_transit": [40, 40, 40],  # tract total copied onto each block
        }
    )
    out = mod.disaggregate_tract_counts_to_blocks(df)
    # weighted by population share, renamed to the <=10-char shapefile column
    assert "cmt_trnst" in out.columns
    assert "commute_transit" not in out.columns
    assert out["cmt_trnst"].tolist() == pytest.approx([10.0, 30.0, 0.0])
    assert out["cmt_trnst"].sum() == pytest.approx(40.0)


def test_disaggregate_zero_weight_tract_yields_zero() -> None:
    df = pd.DataFrame({"tract_id_synth": ["Z", "Z"], "total_pop": [0, 0], "minority": [10, 10]})
    out = mod.disaggregate_tract_counts_to_blocks(df)
    assert out["minority"].tolist() == [0.0, 0.0]


def test_disaggregate_skips_field_when_weight_column_missing() -> None:
    df = pd.DataFrame({"tract_id_synth": ["T"], "minority": [40]})  # no total_pop weight
    out = mod.disaggregate_tract_counts_to_blocks(df)
    assert out["minority"].tolist() == [40]


def test_disaggregate_noop_without_tract_key() -> None:
    df = pd.DataFrame({"total_pop": [100], "minority": [40]})
    out = mod.disaggregate_tract_counts_to_blocks(df)
    assert out["minority"].tolist() == [40]


# =============================================================================
# build_tract_attributes / build_block_jobs / attach_demographics_to_blocks
# =============================================================================


def test_build_tract_attributes_keys_by_tract_and_drops_perc(tmp_path: Path) -> None:
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    p = tmp_path / "B19001-Data.csv"
    _write_plain_csv(
        p,
        _census_csv(
            f"GEO_ID,NAME,{bands}",
            "Geo,Name," + ",".join(["l"] * 11),
            f"{_TRACT_GEO_ID},Tract," + ",".join(["100"] * 11),
        ),
    )
    out = mod.build_tract_attributes(income_files=[str(p)])
    assert len(out) == 1  # one row per tract
    assert out["tract_fips"].iloc[0] == "11001000100"
    assert out["low_income"].iloc[0] == 1000  # 10 income bands x 100
    assert not any(str(c).startswith("perc_") for c in out.columns)


def _write_b19001(path: Path, *rows: tuple[str, int, int]) -> str:
    """Write a B19001 file of (GEO_ID, total households, households under $10k) rows."""
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    _write_plain_csv(
        path,
        _census_csv(
            f"GEO_ID,NAME,{bands}",
            "Geo,Name," + ",".join(["l"] * 11),
            *[f"{geo},Area,{hh},{low}," + ",".join(["0"] * 9) for geo, hh, low in rows],
        ),
    )
    return str(path)


def test_build_tract_attributes_sums_block_groups_to_tract(tmp_path: Path) -> None:
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    out = mod.build_tract_attributes(income_files=[bg])
    assert out["tract_fips"].tolist() == ["11001000100"]
    assert out["low_income"].tolist() == [80]


def test_roll_up_to_tracts_sums_block_rows_and_keeps_other_levels() -> None:
    df = pd.DataFrame(
        {
            "GEO_ID": [
                "1000000US110010001001001",
                "1000000US110010001001002",
                "0500000US11001",
            ],
            "NAME": ["Block 1", "Block 2", "County"],
            "total_pop": [10, 15, 999],
        }
    )
    out = mod._roll_up_to_tracts(df, "sum").sort_values("GEO_ID")
    assert out["GEO_ID"].tolist() == ["0500000US11001", "1400000US11001000100"]
    assert out["total_pop"].tolist() == [999, 25]


def test_roll_up_to_tracts_rejects_block_and_block_group_in_same_tract() -> None:
    df = pd.DataFrame(
        {"GEO_ID": ["1000000US110010001001001", "1500000US110010001002"], "total_pop": [1, 2]}
    )
    with pytest.raises(ValueError, match=r"\(block, block group\)"):
        mod._roll_up_to_tracts(df, "sum")


_TWO_BG_POP = pd.Series(
    {"110010001001001": 10, "110010001002001": 20, "110010001002002": 5},
    name="pop",
)


def test_warn_partial_tract_coverage_flags_missing_populated_block_group(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bg = _write_b19001(tmp_path / "bg.B19001-Data.csv", ("1500000US110010001001", 60, 50))
    with caplog.at_level(logging.WARNING):
        mod._warn_partial_tract_coverage({"INCOME_FILES": [bg]}, _TWO_BG_POP)
    assert "11001000100" in caplog.text
    assert "110010001002" in caplog.text  # the missing block group
    assert "25 residents" in caplog.text
    assert bg in caplog.text


def test_warn_partial_tract_coverage_quiet_when_every_populated_part_is_present(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    tract = _write_b19001(tmp_path / "tract.B19001-Data.csv", ("1400000US11001000200", 10, 1))
    # Block group 3 exists in the block layer but has no residents (e.g. water only).
    pop = pd.concat([_TWO_BG_POP, pd.Series({"110010001003001": 0})])
    with caplog.at_level(logging.WARNING):
        mod._warn_partial_tract_coverage({"INCOME_FILES": [bg, tract]}, pop)
    assert caplog.text == ""


def test_warn_partial_tract_coverage_flags_missing_block(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    eth_cols = "P9_001N,P9_002N,P9_005N,P9_006N,P9_007N,P9_008N,P9_009N,P9_010N,P9_011N"
    p = tmp_path / "DECENNIALDHC2020.P9-Data.csv"
    _write_plain_csv(
        p,
        _census_csv(
            f"GEO_ID,NAME,{eth_cols}",
            "Geo,Name," + ",".join(["l"] * 9),
            "1000000US110010001001001,Block,10,0,10,0,0,0,0,0,0",
            "1000000US110010001002001,Block,20,0,20,0,0,0,0,0,0",
        ),
    )
    with caplog.at_level(logging.WARNING):
        mod._warn_partial_tract_coverage({"ETHNICITY_FILES": [str(p)]}, _TWO_BG_POP)
    assert "were summed from block rows" in caplog.text
    assert "110010001002002" in caplog.text
    assert "5 residents" in caplog.text


def test_run_warns_when_block_group_download_misses_part_of_a_tract(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    csv_dir = tmp_path / "census"
    csv_dir.mkdir()
    shp_dir = tmp_path / "tiger"
    shp_dir.mkdir()
    shutil.copy(FIXTURE_DIR / "census" / FIXTURE_ZIPS[0], shp_dir / FIXTURE_ZIPS[0])
    # Tract 11001000201's residents live in block group 2; the download has only group 1.
    _write_b19001(csv_dir / "ACSDT5Y2024.B19001-Data.csv", ("1500000US110010002011", 60, 50))
    with caplog.at_level(logging.WARNING):
        assert (
            mod.run(
                input_csv_dir=str(csv_dir),
                input_shp_dir=str(shp_dir),
                final_joined_features=str(tmp_path / "out" / "blocks.gpkg"),
                tiger_input_glob="tl_*_*_*.shp",
                fips_to_filter=["11001"],
                intermediate_combined_csv="",
                intermediate_merged_shp="",
            )
            == 0
        )
    assert "INCOME_FILES: 1 tract(s) (e.g. 11001000201)" in caplog.text
    assert "110010002012" in caplog.text


def test_build_tract_attributes_rejects_tract_and_block_group_of_same_table(
    tmp_path: Path,
) -> None:
    # Issue #181: both files roll up to tract 11001000100, which used to double its
    # low-income count to 160.
    tract = _write_b19001(tmp_path / "tract.B19001-Data.csv", (_TRACT_GEO_ID, 100, 80))
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    with pytest.raises(ValueError, match="more than one geography level") as err:
        mod.build_tract_attributes(income_files=[tract, bg])
    assert "11001000100" in str(err.value)
    assert tract in str(err.value) and bg in str(err.value)


def test_build_tract_attributes_allows_different_levels_for_different_tracts(
    tmp_path: Path,
) -> None:
    tract = _write_b19001(tmp_path / "tract.B19001-Data.csv", (_TRACT_GEO_ID, 100, 80))
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010002001", 60, 5),
        ("1500000US110010002002", 40, 7),
    )
    out = mod.build_tract_attributes(income_files=[tract, bg]).sort_values("tract_fips")
    assert out["tract_fips"].tolist() == ["11001000100", "11001000200"]
    assert out["low_income"].tolist() == [80, 12]


def test_build_tract_attributes_rejects_block_group_commute(tmp_path: Path) -> None:
    # S0801 holds percentages and a mean, which cannot be summed to a tract.
    cols = "S0801_C01_001E,S0801_C01_003E,S0801_C01_004E,S0801_C01_009E,S0801_C01_013E"
    p = tmp_path / "ACSST5Y2024.S0801-Data.csv"
    _write_plain_csv(
        p,
        _census_csv(
            f"GEO_ID,NAME,{cols},S0801_C01_046E",
            "Geo,Name," + ",".join(["l"] * 6),
            "1500000US110010001001,BG,100,80.0,10.0,5.0,4.0,22.5",
        ),
    )
    with pytest.raises(ValueError, match="below the tract level"):
        mod.build_tract_attributes(commute_files=[str(p)])


def test_build_joined_table_rolls_block_groups_up_to_tract(
    minimal_block_files: dict[str, list[str]], tmp_path: Path
) -> None:
    # The legacy block-table path keys tracts on GEO_ID[9:]; a block-group row's 12
    # digits used to match no block. Summed to the tract first, it now joins.
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    df = mod.build_joined_table(**minimal_block_files, income_files=[bg])
    assert len(df) == 1
    assert df["low_income"].tolist() == pytest.approx([80.0])
    assert df["perc_low_income"].tolist() == pytest.approx([0.8])


def test_build_block_jobs_keys_on_block_fips(tmp_path: Path) -> None:
    wac = tmp_path / "wac_S000_JT00.csv"
    _write_plain_csv(wac, "w_geocode,C000,CE01,CE02,CE03\n110010001001001,50,10,15,25\n")
    jobs = mod.build_block_jobs([str(wac)])
    assert jobs["block_fips"].iloc[0] == "110010001001001"
    assert jobs["tot_empl"].iloc[0] == 50
    assert "w_geocode" not in jobs.columns


def test_build_block_jobs_applies_fips_filter(tmp_path: Path) -> None:
    wac = tmp_path / "wac.csv"
    _write_plain_csv(
        wac,
        "w_geocode,C000,CE01,CE02,CE03\n110010001001001,50,10,15,25\n240010001001001,99,9,9,9\n",
    )
    jobs = mod.build_block_jobs([str(wac)], county_fips_filter=["11001"])
    assert jobs["block_fips"].tolist() == ["110010001001001"]


def test_attach_demographics_uses_pop20_and_disaggregates() -> None:
    # Three blocks in one tract; total_pop/total_hh come from POP20/HOUSING20, and the
    # tract counts split across them by those weights (sum back to the tract total).
    blocks = gpd.GeoDataFrame(
        {
            "GEOID20": ["110010001001001", "110010001001002", "110010001001003"],
            "POP20": [100, 300, 0],
            "HOUSING20": [40, 120, 0],
            "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)],
        },
        crs="EPSG:4326",
    )
    tract_attrs = pd.DataFrame(
        {"tract_fips": ["11001000100"], "minority": [40.0], "low_income": [16.0]}
    )
    result = mod.attach_demographics_to_blocks(blocks, tract_attrs, None).sort_values("POP20")
    assert result["total_pop"].tolist() == [0.0, 100.0, 300.0]
    assert result["total_hh"].tolist() == [0.0, 40.0, 120.0]
    assert result["minority"].tolist() == pytest.approx([0.0, 10.0, 30.0])  # 40 split by POP20
    assert result["low_income"].tolist() == pytest.approx([0.0, 4.0, 12.0])  # 16 split by HOUSING20


def _three_blocks(housing_units: list[int], population: list[int]) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "GEOID20": ["110010001001001", "110010001001002", "110010001001003"],
            "POP20": population,
            "HOUSING20": housing_units,
            "geometry": [Point(0, 0), Point(1, 1), Point(2, 2)],
        },
        crs="EPSG:4326",
    )


def test_build_block_households_keeps_block_rows(tmp_path: Path) -> None:
    path = tmp_path / "DECENNIALDHC2020.H9-Data.csv"
    _write_plain_csv(
        path,
        _census_csv(
            "GEO_ID,NAME,H9_001N",
            "Geography,Geographic Area Name,!!Total:",
            "1000000US110010001001001,Block 1001,30",
            "1000000US240310001001001,Block 1001 (MD),12",
            f"{_TRACT_GEO_ID},Tract 1,500",
        ),
    )
    out = mod.build_block_households([str(path)], county_fips_filter=["11001"])
    assert out["block_fips"].tolist() == ["110010001001001"]
    assert out["households"].tolist() == [30]


def test_attach_demographics_uses_h9_households_over_housing_units(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # H9 covers two of three blocks: those take households (occupied units); the third
    # falls back to HOUSING20 with a warning. Household counts split by total_hh.
    blocks = _three_blocks(housing_units=[40, 120, 10], population=[100, 300, 20])
    households = pd.DataFrame(
        {"block_fips": ["110010001001001", "110010001001002"], "households": [30, 90]}
    )
    tract_attrs = pd.DataFrame({"tract_fips": ["11001000100"], "low_income": [26.0]})
    with caplog.at_level(logging.WARNING):
        result = mod.attach_demographics_to_blocks(
            blocks, tract_attrs, None, block_households=households
        ).sort_values("GEOID20")
    assert result["total_hh"].tolist() == [30.0, 90.0, 10.0]
    assert result["hh_source"].tolist() == ["H9", "H9", "HOUSING20"]
    assert result["low_income"].tolist() == pytest.approx([6.0, 18.0, 2.0])
    assert "1 of 3 block(s) have no H9 household count" in caplog.text


def test_attach_demographics_warns_on_housing_unit_proxy(
    caplog: pytest.LogCaptureFixture,
) -> None:
    blocks = _three_blocks(housing_units=[40, 120, 0], population=[100, 300, 0])
    with caplog.at_level(logging.WARNING):
        result = mod.attach_demographics_to_blocks(blocks, pd.DataFrame(), None)
    assert sorted(result["total_hh"]) == [0.0, 40.0, 120.0]
    assert "vacant ones included" in caplog.text


def test_attach_demographics_full_tract_recovers_acs_total() -> None:
    # Review example: 400 low-income households of 1,000 ACS households, but 800
    # households in the 2020 block counts. Count allocation keeps the ACS figure.
    blocks = _three_blocks(housing_units=[250, 350, 300], population=[500, 700, 600])
    households = pd.DataFrame(
        {
            "block_fips": ["110010001001001", "110010001001002", "110010001001003"],
            "households": [200, 300, 300],
        }
    )
    tract_attrs = pd.DataFrame({"tract_fips": ["11001000100"], "low_income": [400.0]})
    result = mod.attach_demographics_to_blocks(
        blocks, tract_attrs, None, block_households=households
    )
    assert result["low_income"].sum() == pytest.approx(400.0)


def test_zero_weight_warning_counts_each_tract_once_per_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The first tract has two sampled blocks but only one copy of its counts
    # should contribute to the reported loss. The last tract has no counts.
    rows = pd.DataFrame(
        {
            "tract_fips": [
                "11001000100",
                "11001000100",
                "11001000200",
                "11001000300",
                "11001000400",
            ],
            "total_pop": [10, 0, 0, 20, 0],
            "total_hh": [0, 0, 5, 0, 0],
            "minority": [8, 8, 17, 6, 0],
            "low_income": [4, 4, 3, 5, 0],
            "all_hhs": [10, 10, 11, 7, 0],
        }
    )
    with caplog.at_level(logging.WARNING):
        result = mod.disaggregate_tract_counts_to_blocks(
            rows, tract_key="tract_fips", other_counts=["all_hhs"]
        )
    assert result["minority"].tolist() == [8, 0, 0, 6, 0]
    assert result["low_income"].tolist() == [0, 0, 3, 0, 0]
    assert len(caplog.messages) == 2
    pop = next(msg for msg in caplog.messages if "total_pop" in msg)
    hh = next(msg for msg in caplog.messages if "total_hh" in msg)
    assert "11001000200" in pop and "minority=17" in pop
    assert "11001000100" in hh and "11001000300" in hh
    assert "low_income=9" in hh and "all_hhs=17" in hh
    assert "11001000400" not in caplog.text


def test_no_warning_for_zero_weights_without_lost_counts(caplog: pytest.LogCaptureFixture) -> None:
    rows = pd.DataFrame(
        {"tract_id_synth": ["A", "A", "B"], "total_pop": [0, 10, 0], "minority": [5, 5, 0]}
    )
    with caplog.at_level(logging.WARNING):
        result = mod.disaggregate_tract_counts_to_blocks(rows)
    assert result["minority"].tolist() == [0, 5, 0]
    assert not caplog.messages


def test_attach_demographics_splits_every_tract_count() -> None:
    # Component counts (race groups, income bands) are split too, by the universe of
    # their table: people by population, households by households.
    blocks = _three_blocks(housing_units=[40, 120, 0], population=[100, 300, 0])
    tract_attrs = pd.DataFrame(
        {"tract_fips": ["11001000100"], "white": [80.0], "sub_10k": [16.0], "all_hhs": [160.0]}
    )
    result = mod.attach_demographics_to_blocks(blocks, tract_attrs, None).sort_values("POP20")
    assert result["white"].tolist() == pytest.approx([0.0, 20.0, 60.0])
    assert result["sub_10k"].tolist() == pytest.approx([0.0, 4.0, 12.0])
    assert result["all_hhs"].sum() == pytest.approx(160.0)


def test_build_joined_table_splits_household_counts_by_population_without_h9(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Legacy block-level path with no H9 table: household counts cannot be split by
    # households, so they are split by population (warned) instead of being repeated.
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geo,Name,!!Total:",
            "1000000US110010001001001,Block,100",
            "1000000US110010001001002,Block,300",
        ),
    )
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    income_path = tmp_path / "B19001-Data.csv"
    _write_plain_csv(
        income_path,
        _census_csv(
            f"GEO_ID,NAME,{bands}",
            "Geo,Name," + ",".join(["l"] * 11),
            f"{_TRACT_GEO_ID},Tract," + ",".join(["4"] * 11),
        ),
    )
    with caplog.at_level(logging.WARNING):
        df = mod.build_joined_table(
            pop_files=[str(pop_path)],
            hh_files=[],
            jobs_files=[],
            income_files=[str(income_path)],
        ).sort_values("total_pop")
    assert df["low_income"].tolist() == pytest.approx([10.0, 30.0])  # 40 split 1:3
    assert df["sub_10k"].sum() == pytest.approx(4.0)
    assert "split across blocks by population" in caplog.text


def test_run_takes_households_from_block_h9(tmp_path: Path) -> None:
    csv_dir = tmp_path / "census"
    csv_dir.mkdir()
    shp_dir = tmp_path / "tiger"
    shp_dir.mkdir()
    shutil.copy(FIXTURE_DIR / "census" / FIXTURE_ZIPS[0], shp_dir / FIXTURE_ZIPS[0])
    # Two of the DC fixture blocks, with fewer households than housing units.
    _write_plain_csv(
        csv_dir / "DECENNIALDHC2020.H9-Data.csv",
        _census_csv(
            "GEO_ID,NAME,H9_001N",
            "Geography,Geographic Area Name,!!Total:",
            "1000000US110010022021001,Block A,200",
            "1000000US110010076032005,Block B,120",
        ),
    )
    out = tmp_path / "out" / "blocks.gpkg"
    assert (
        mod.run(
            input_csv_dir=str(csv_dir),
            input_shp_dir=str(shp_dir),
            final_joined_features=str(out),
            tiger_input_glob="tl_*_*_*.shp",  # the fixture archives carry a _sample suffix
            fips_to_filter=["11001"],
            intermediate_combined_csv="",
            intermediate_merged_shp="",
        )
        == 0
    )
    result = gpd.read_file(out).set_index("GEOID20")
    assert result.loc["110010022021001", "total_hh"] == 200  # H9, not HOUSING20 (233)
    assert result.loc["110010076032005", "total_hh"] == 120  # H9, not HOUSING20 (125)
    assert result.loc["110010049013000", "total_hh"] == 46  # no H9 row: HOUSING20


def test_attach_demographics_joins_block_jobs_and_fills_unmatched() -> None:
    blocks = gpd.GeoDataFrame(
        {
            "GEOID20": ["110010001001001", "110010001001002"],
            "POP20": [100, 100],
            "HOUSING20": [40, 40],
            "geometry": [Point(0, 0), Point(1, 1)],
        },
        crs="EPSG:4326",
    )
    jobs = pd.DataFrame({"block_fips": ["110010001001001"], "tot_empl": [9.0]})
    result = mod.attach_demographics_to_blocks(blocks, pd.DataFrame(), jobs).set_index("GEOID20")
    assert result.loc["110010001001001", "tot_empl"] == 9.0
    assert result.loc["110010001001002", "tot_empl"] == 0.0  # unmatched block -> 0


# =============================================================================
# load_supplemental_jobs / apply_supplemental_jobs
# =============================================================================


def _square_blocks() -> gpd.GeoDataFrame:
    """Two unit-square blocks side by side: A spans x 0-1, B spans x 1-2."""
    return gpd.GeoDataFrame(
        {
            "GEOID20": ["110010001001001", "110010001001002"],
            "tot_empl": [10.0, 20.0],
            "low_wage": [4.0, 8.0],
            "mid_wage": [3.0, 6.0],
            "high_wage": [3.0, 6.0],
            "geometry": [box(0, 0, 1, 1), box(1, 0, 2, 1)],
        },
        crs="EPSG:4326",
    )


def test_supplemental_polygon_distributes_jobs_and_wages(tmp_path: Path) -> None:
    path = tmp_path / "campus.geojson"
    gpd.GeoDataFrame(
        {"NAME": ["Campus"], "JOBS": [100], "low_wage": [20], "mid_wage": [10], "high_wage": [50]},
        geometry=[box(0.75, 0.25, 1.75, 0.75)],
        crs="EPSG:4326",
    ).to_file(path)
    blocks = _square_blocks().rename(index={0: 30, 1: 42})
    sites = mod.load_supplemental_jobs(path)
    result = mod.apply_supplemental_jobs(blocks, sites)
    assert result.index.tolist() == [30, 42]
    assert result["tot_empl"].tolist() == pytest.approx([35, 95])
    assert result["low_wage"].tolist() == pytest.approx([9, 23])
    assert result["mid_wage"].tolist() == pytest.approx([5.5, 13.5])
    assert result["high_wage"].tolist() == pytest.approx([15.5, 43.5])
    assert result["unk_wage"].tolist() == pytest.approx([5, 15])
    assert blocks["tot_empl"].tolist() == [10, 20]


@pytest.mark.parametrize("zipped", [False, True])
def test_projected_sites_override_once_per_block(tmp_path: Path, zipped: bool) -> None:
    path = tmp_path / "sites.shp"
    gpd.GeoDataFrame(
        {"jobs": [7, 11], "wage_class": ["high", "unknown"]},
        geometry=[Point(0.25, 0.3), Point(0.75, 0.2)],
        crs="EPSG:4326",
    ).to_crs(3857).to_file(path)
    if zipped:
        path = tmp_path / "archive.zip"
        with zipfile.ZipFile(path, "w") as archive:
            for part in tmp_path.glob("sites.*"):
                archive.write(part, f"nested/{part.name}")
    sites = mod.load_supplemental_jobs(path)
    result = mod.apply_supplemental_jobs(_square_blocks(), sites, mode="override")
    assert result["tot_empl"].tolist() == [18, 20]
    assert result["high_wage"].tolist() == [7, 6]
    assert result["low_wage"].tolist() == [0, 8]
    assert result["mid_wage"].tolist() == [0, 6]
    assert result["unk_wage"].tolist() == [11, 0]


def test_supplemental_polygon_touch_does_not_override_neighbor(tmp_path: Path) -> None:
    path = tmp_path / "campus.geojson"
    gpd.GeoDataFrame({"jobs": [60]}, geometry=[box(0, 0, 1, 1)], crs=4326).to_file(path)
    sites = mod.load_supplemental_jobs(path)
    result = mod.apply_supplemental_jobs(_square_blocks(), sites, mode="override")
    assert result["tot_empl"].tolist() == [60, 20]
    assert result["unk_wage"].tolist() == [60, 0]
    assert result["high_wage"].tolist() == [0, 6]


@pytest.mark.parametrize(
    ("geometry", "message"),
    [(Point(1, 0.5), "inside one block"), (box(-0.2, 0.2, 0.2, 0.8), "outside")],
)
def test_supplemental_site_requires_unambiguous_coverage(
    tmp_path: Path, geometry: Any, message: str
) -> None:
    path = tmp_path / "site.geojson"
    gpd.GeoDataFrame({"jobs": [60]}, geometry=[geometry], crs=4326).to_file(path)
    with pytest.raises(ValueError, match=message):
        mod.apply_supplemental_jobs(_square_blocks(), mod.load_supplemental_jobs(path))


def test_supplemental_overlapping_blocks_rejected(tmp_path: Path) -> None:
    blocks = _square_blocks()
    blocks.loc[1, "geometry"] = box(0.8, 0, 2, 1)
    path = tmp_path / "site.geojson"
    gpd.GeoDataFrame({"jobs": [10]}, geometry=[box(0.5, 0.2, 1.5, 0.8)], crs=4326).to_file(path)
    with pytest.raises(ValueError, match="Overlapping blocks"):
        mod.apply_supplemental_jobs(blocks, mod.load_supplemental_jobs(path))


@pytest.mark.parametrize(
    ("record", "message"),
    [
        ("0.5,0.5,inf,1,unknown", "jobs"),
        ("0.5,91,10,1,unknown", "lon/lat"),
        ("0.5,0.5,10,-1,unknown", "low_wage"),
        ("0.5,0.5,10,bad,unknown", "low_wage"),
        ("0.5,0.5,10,11,unknown", "cannot exceed"),
        ("0.5,0.5,10,1,mid", "either bands"),
    ],
)
def test_supplemental_bad_site_identifies_problem(
    tmp_path: Path, record: str, message: str
) -> None:
    path = tmp_path / "sites.csv"
    path.write_text(f"name,lon,lat,jobs,low_wage,wage_class\nCampus,{record}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message) as exc:
        mod.load_supplemental_jobs(path)
    assert "Campus" in str(exc.value)


def test_supplemental_repeated_estimate_rejected(tmp_path: Path) -> None:
    path = tmp_path / "jobs.csv"
    path.write_text("name,lon,lat,jobs\nMall,0.5,0.4,24\nMall,0.5,0.4,24\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Repeated sites.*Mall"):
        mod.load_supplemental_jobs(path)


def test_supplemental_missing_projection_rejected(tmp_path: Path) -> None:
    path = tmp_path / "sites.shp"
    gpd.GeoDataFrame({"jobs": [8]}, geometry=[Point(0.3, 0.3)], crs=4326).to_file(path)
    path.with_suffix(".prj").unlink()
    with pytest.raises(ValueError, match="site CRS"):
        mod.load_supplemental_jobs(path)


def test_supplemental_no_overwrite_or_missing_input(tmp_path: Path, caplog) -> None:
    path = tmp_path / "jobs.csv"
    args = [
        "--input-csv-dir",
        str(tmp_path),
        "--input-shp-dir",
        str(tmp_path),
        "--output",
        str(tmp_path / "final.shp"),
        "--supplemental-jobs",
        str(path),
        "--intermediate-csv",
        str(path),
    ]
    assert mod.main(args) == 2
    assert "Check the supplemental jobs path" in caplog.text
    data = "lon,lat,jobs\n0.5,0.4,24\n"
    path.write_text(data, encoding="utf-8")
    assert mod.main(args) == 2
    assert "separate from the supplemental input" in caplog.text
    assert path.read_text(encoding="utf-8") == data


def test_supplemental_csv_override_cli(tmp_path: Path, tiger_dir: Path) -> None:
    tables = tmp_path / "tables"
    tables.mkdir()
    fixtures = FIXTURE_DIR / "census"
    shutil.copy(next(fixtures.glob("*.B19001_*.zip")), tables)
    wac = fixtures / "dc_wac_S000_JT00_2023.csv.gz"
    shutil.copy(wac, tables)
    key = pd.read_csv(wac, dtype=str).iloc[0]["w_geocode"]
    blocks = gpd.read_file(f"zip://{fixtures / FIXTURE_ZIPS[0]}").to_crs(4326)
    point = blocks.set_index("GEOID20").loc[key, "geometry"].representative_point()
    path = tmp_path / "jobs.csv"
    path.write_text(f"lon,lat,jobs,low_wage\n{point.x},{point.y},12345,123\n", encoding="utf-8")
    output = tmp_path / "out.gpkg"
    args = [
        "--input-csv-dir",
        str(tables),
        "--input-shp-dir",
        str(tiger_dir),
        "--output",
        str(output),
        "--tiger-glob",
        "tl_*_*_*.shp",
        "--intermediate-csv",
        "",
        "--intermediate-shp",
        "",
        "--supplemental-jobs",
        str(path),
        "--supplemental-jobs-mode",
        "override",
    ]
    assert mod.main(args) == 0
    result = gpd.read_file(output).set_index("GEOID20")
    assert result.loc[key, "tot_empl"] == 12345
    assert result.loc[key, "low_wage"] == 123
    assert result.loc[key, "unk_wage"] == 12222
    log = (tmp_path / "out_runlog.txt").read_text(encoding="utf-8")
    assert key in log and "Mode: override" in log


def test_load_supplemental_jobs_reads_repo_fixture() -> None:
    sites = mod.load_supplemental_jobs(FIXTURE_DIR / "census" / "supplemental_jobs.csv")
    assert len(sites) == 2
    assert sites["wage_class"].tolist() == ["unknown", "unknown"]
    assert sites["jobs"].tolist() == [26000, 15000]
    # Both sites are in the repo's default study area (VA side of the DC region).
    assert sites["lat"].between(38.8, 39.0).all()
    assert sites["lon"].between(-77.2, -77.0).all()


def test_load_supplemental_jobs_missing_column_raises(tmp_path: Path) -> None:
    path = tmp_path / "supp.csv"
    path.write_text("name,lat,lon\nsite_a,38.9,-77.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing column"):
        mod.load_supplemental_jobs(path)


def test_load_supplemental_jobs_nonpositive_jobs_raises(tmp_path: Path) -> None:
    path = tmp_path / "supp.csv"
    path.write_text("name,lat,lon,jobs\nsite_a,38.9,-77.0,0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-positive"):
        mod.load_supplemental_jobs(path)


def test_load_supplemental_jobs_bad_wage_class_raises(tmp_path: Path) -> None:
    path = tmp_path / "supp.csv"
    path.write_text("name,lat,lon,jobs,wage_class\nsite_a,38.9,-77.0,5,exec\n", encoding="utf-8")
    with pytest.raises(ValueError, match="wage_class"):
        mod.load_supplemental_jobs(path)


def test_load_supplemental_jobs_defaults_wage_class_to_unknown(tmp_path: Path) -> None:
    path = tmp_path / "supp.csv"
    path.write_text("name,lat,lon,jobs\nsite_a,38.9,-77.0,5\n", encoding="utf-8")
    sites = mod.load_supplemental_jobs(path)
    assert sites["wage_class"].tolist() == ["unknown"]


def test_apply_supplemental_jobs_adds_to_containing_block() -> None:
    blocks = _square_blocks()
    sites = pd.DataFrame(
        {
            "name": ["site_a"],
            "lat": [0.5],
            "lon": [0.5],
            "jobs": [100.0],
            "wage_class": ["unknown"],
        }
    )
    result = mod.apply_supplemental_jobs(blocks, sites).set_index("GEOID20")
    # Jobs land in block A only, in tot_empl + the new unk_wage column; the
    # LODES-sourced wage bands are untouched.
    assert result.loc["110010001001001", "tot_empl"] == 110.0
    assert result.loc["110010001001001", "unk_wage"] == 100.0
    assert result.loc["110010001001001", "low_wage"] == 4.0
    assert result.loc["110010001001002", "tot_empl"] == 20.0
    assert result.loc["110010001001002", "unk_wage"] == 0.0
    # The input frame is not mutated.
    assert blocks["tot_empl"].tolist() == [10.0, 20.0]


def test_apply_supplemental_jobs_wage_class_routes_to_matching_band() -> None:
    blocks = _square_blocks()
    sites = pd.DataFrame(
        {
            "name": ["site_a"],
            "lat": [0.5],
            "lon": [1.5],
            "jobs": [50.0],
            "wage_class": ["high"],
        }
    )
    result = mod.apply_supplemental_jobs(blocks, sites).set_index("GEOID20")
    assert result.loc["110010001001002", "tot_empl"] == 70.0
    assert result.loc["110010001001002", "high_wage"] == 56.0
    assert result.loc["110010001001002", "unk_wage"] == 0.0


def test_apply_supplemental_jobs_creates_missing_job_columns() -> None:
    blocks = gpd.GeoDataFrame(
        {"GEOID20": ["110010001001001"], "geometry": [box(0, 0, 1, 1)]},
        crs="EPSG:4326",
    )
    sites = pd.DataFrame(
        {
            "name": ["site_a"],
            "lat": [0.5],
            "lon": [0.5],
            "jobs": [7.0],
            "wage_class": ["unknown"],
        }
    )
    result = mod.apply_supplemental_jobs(blocks, sites)
    assert result["tot_empl"].tolist() == [7.0]
    assert result["unk_wage"].tolist() == [7.0]


def test_apply_supplemental_jobs_outside_all_blocks_raises() -> None:
    blocks = _square_blocks()
    sites = pd.DataFrame(
        {
            "name": ["site_offgrid"],
            "lat": [5.0],
            "lon": [5.0],
            "jobs": [10.0],
            "wage_class": ["unknown"],
        }
    )
    with pytest.raises(ValueError, match="site_offgrid"):
        mod.apply_supplemental_jobs(blocks, sites)


# =============================================================================
# discover_tiger_datasets  (Stage 2)
# =============================================================================


def test_discover_tiger_datasets_finds_all_zips(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    assert len(paths) == len(FIXTURE_ZIPS)
    assert all(p.startswith("zip://") for p in paths)


def test_discover_tiger_datasets_stems_match_fixtures(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    stems = {Path(p.removeprefix("zip://")).stem for p in paths}
    assert stems == {Path(name).stem for name in FIXTURE_ZIPS}


def test_discover_tiger_datasets_raises_on_empty_dir(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        mod.discover_tiger_datasets(tmp_path, "tl_*_*_*.shp")


def test_discover_tiger_datasets_raises_on_missing_dir(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        mod.discover_tiger_datasets(tmp_path / "nonexistent", "tl_*_*_*.shp")


# =============================================================================
# merge_shapefiles  (Stage 2)
# =============================================================================


def test_merge_shapefiles_concatenates_features_and_preserves_crs(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    merged = mod.merge_shapefiles(paths)
    assert len(merged) == EXPECTED_TOTAL
    assert str(merged.crs) == "EPSG:4269"


def test_merge_shapefiles_state_codes_present(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    merged = mod.merge_shapefiles(paths)
    assert set(merged["STATEFP20"].unique()) == {"11", "24", "51"}


def test_merge_shapefiles_raises_on_crs_mismatch(tiger_dir: Path, tmp_path: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    gdf1 = gpd.read_file(paths[0])
    gdf2 = gpd.read_file(paths[1]).to_crs("EPSG:4326")

    p1 = tmp_path / "a.gpkg"
    p2 = tmp_path / "b.gpkg"
    gdf1.to_file(p1)
    gdf2.to_file(p2)

    with pytest.raises(RuntimeError, match="CRS mismatch"):
        mod.merge_shapefiles([str(p1), str(p2)])


# =============================================================================
# ensure_fips_column  (Stage 2, GeoDataFrame version)
# =============================================================================


def test_ensure_fips_column_builds_five_digit_code(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    merged = mod.merge_shapefiles(paths)
    result = mod.ensure_fips_column(merged)
    assert "FIPS" in result.columns
    assert (result["FIPS"].str.len() == 5).all()


def test_ensure_fips_column_is_idempotent(
    tiger_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gdf = mod._read_shapefile(f"zip://{tiger_dir / FIXTURE_ZIPS[0]}")
    mod.ensure_fips_column(gdf)
    original = gdf["FIPS"].copy()
    with caplog.at_level("INFO"):
        mod.ensure_fips_column(gdf)
    assert (gdf["FIPS"] == original).all()
    assert any("already present" in r.getMessage() for r in caplog.records)


def test_ensure_fips_column_raises_when_state_county_missing() -> None:
    gdf = gpd.GeoDataFrame({"val": [1], "geometry": [Point(0, 0)]})
    with pytest.raises(KeyError):
        mod.ensure_fips_column(gdf)


# =============================================================================
# filter_by_fips  (Stage 2)
# =============================================================================


def test_filter_by_fips_keeps_only_requested_counties(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    merged = mod.ensure_fips_column(mod.merge_shapefiles(paths))
    wanted = ["11001", "24031"]
    selected = mod.filter_by_fips(merged, wanted)
    assert set(selected["FIPS"].unique()) == set(wanted)
    assert len(selected) < len(merged)


def test_filter_by_fips_empty_list_returns_everything(tiger_dir: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    merged = mod.ensure_fips_column(mod.merge_shapefiles(paths))
    assert len(mod.filter_by_fips(merged, [])) == len(merged)


# =============================================================================
# normalize_attribute_keys  (Stage 3)
# =============================================================================


def test_normalize_attribute_keys_trims_24char_geo_id_to_15() -> None:
    df = pd.DataFrame({"GEO_ID": ["1000000US110010001001000", "1000000US110010001002000"]})
    result = mod.normalize_attribute_keys(df)
    assert (result["GEO_ID"].str.len() == 15).all()
    assert result["GEO_ID"].iloc[0] == "110010001001000"


def test_normalize_attribute_keys_leaves_15char_id_unchanged() -> None:
    df = pd.DataFrame({"GEO_ID": ["110010001001000"]})
    result = mod.normalize_attribute_keys(df)
    assert result["GEO_ID"].iloc[0] == "110010001001000"


def test_normalize_attribute_keys_derives_from_fallback_column() -> None:
    df = pd.DataFrame({"GEO_ID_blk": ["1000000US110010001001000"], "pop": [10]})
    result = mod.normalize_attribute_keys(df)
    assert "GEO_ID" in result.columns
    assert result["GEO_ID"].iloc[0] == "110010001001000"


def test_normalize_attribute_keys_raises_when_no_key_present() -> None:
    df = pd.DataFrame({"unrelated": [1]})
    with pytest.raises(KeyError, match="Neither"):
        mod.normalize_attribute_keys(df)


# =============================================================================
# join_blocks_to_attributes  (Stage 3)
# =============================================================================


@pytest.fixture()
def blocks_and_attrs(tiger_dir: Path) -> tuple[gpd.GeoDataFrame, pd.DataFrame]:
    """DC block geometry + a 5-row attribute DataFrame keyed on GEOID20."""
    gdf = mod._read_shapefile(f"zip://{tiger_dir / FIXTURE_ZIPS[0]}")
    geoids = gdf["GEOID20"].tolist()[:5]
    attrs = pd.DataFrame({"GEO_ID": geoids, "total_pop": list(range(5))})
    return gdf, attrs


def test_join_left_preserves_all_block_rows(
    blocks_and_attrs: tuple[gpd.GeoDataFrame, pd.DataFrame],
) -> None:
    blocks, attrs = blocks_and_attrs
    result = mod.join_blocks_to_attributes(blocks, attrs)
    assert len(result) == len(blocks)


def test_join_returns_geodataframe_with_geometry(
    blocks_and_attrs: tuple[gpd.GeoDataFrame, pd.DataFrame],
) -> None:
    blocks, attrs = blocks_and_attrs
    result = mod.join_blocks_to_attributes(blocks, attrs)
    assert isinstance(result, gpd.GeoDataFrame)
    assert result.geometry.name in result.columns


def test_join_inner_keeps_only_matched_rows(
    blocks_and_attrs: tuple[gpd.GeoDataFrame, pd.DataFrame],
) -> None:
    blocks, attrs = blocks_and_attrs
    result = mod.join_blocks_to_attributes(blocks, attrs, how="inner")
    assert len(result) == len(attrs)


def test_join_attribute_columns_present_in_result(
    blocks_and_attrs: tuple[gpd.GeoDataFrame, pd.DataFrame],
) -> None:
    blocks, attrs = blocks_and_attrs
    assert "total_pop" in mod.join_blocks_to_attributes(blocks, attrs).columns


def test_join_raises_on_duplicate_attribute_keys(tiger_dir: Path) -> None:
    gdf = mod._read_shapefile(f"zip://{tiger_dir / FIXTURE_ZIPS[0]}")
    geoid = gdf["GEOID20"].iloc[0]
    dup_attrs = pd.DataFrame({"GEO_ID": [geoid, geoid], "total_pop": [1, 2]})
    with pytest.raises(ValueError):
        mod.join_blocks_to_attributes(gdf, dup_attrs)


def test_join_casts_int64_attribute_column_to_float(tiger_dir: Path) -> None:
    block = mod._read_shapefile(f"zip://{tiger_dir / FIXTURE_ZIPS[0]}").iloc[:1].copy()
    geoid = block["GEOID20"].iloc[0]
    attrs = pd.DataFrame({"GEO_ID": [geoid], "count": pd.array([5], dtype="Int64")})
    result = mod.join_blocks_to_attributes(block, attrs, how="inner")
    assert result["count"].dtype == "float64"


# =============================================================================
# _cast_int64_to_float
# =============================================================================


def test_cast_int64_to_float_converts_integer_column() -> None:
    gdf = gpd.GeoDataFrame(
        {"val": pd.array([1, 2, 3], dtype="Int64"), "geometry": [Point(0, 0)] * 3}
    )
    mod._cast_int64_to_float(gdf)
    assert gdf["val"].dtype == "float64"


def test_cast_int64_to_float_leaves_string_column_unchanged() -> None:
    gdf = gpd.GeoDataFrame({"label": ["a", "b", "c"], "geometry": [Point(0, 0)] * 3})
    mod._cast_int64_to_float(gdf)
    assert not pd.api.types.is_float_dtype(gdf["label"])


def test_cast_int64_to_float_noop_when_no_numeric_columns() -> None:
    gdf = gpd.GeoDataFrame({"geometry": [Point(0, 0)]})
    mod._cast_int64_to_float(gdf)  # must not raise


# =============================================================================
# _truncate_field_names
# =============================================================================


def test_truncate_field_names_shortens_long_names() -> None:
    gdf = gpd.GeoDataFrame(
        {"a_very_long_column_name": [1], "another_verbose_col": [2], "geometry": [Point(0, 0)]}
    )
    result = mod._truncate_field_names(gdf, max_len=10)
    non_geom = [c for c in result.columns if c != "geometry"]
    assert all(len(c) <= 10 for c in non_geom)


def test_truncate_field_names_makes_collisions_unique() -> None:
    gdf = gpd.GeoDataFrame(
        {"total_population": [1], "total_pop_data": [2], "geometry": [Point(0, 0)]}
    )
    result = mod._truncate_field_names(gdf, max_len=10)
    non_geom = [c for c in result.columns if c != "geometry"]
    assert len(non_geom) == len(set(non_geom)), "Truncated names must be unique"


def test_truncate_field_names_preserves_short_names() -> None:
    gdf = gpd.GeoDataFrame({"fips": [1], "pop": [2], "geometry": [Point(0, 0)]})
    result = mod._truncate_field_names(gdf, max_len=10)
    assert "fips" in result.columns
    assert "pop" in result.columns


def test_truncate_field_names_never_renames_geometry_column() -> None:
    gdf = gpd.GeoDataFrame({"geometry": [Point(0, 0)]})
    result = mod._truncate_field_names(gdf, max_len=5)
    assert "geometry" in result.columns


# =============================================================================
# write_geo
# =============================================================================


def test_write_geo_geopackage_roundtrip(tiger_dir: Path, tmp_path: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    gdf = mod.merge_shapefiles(paths)
    out = tmp_path / "out" / "blocks.gpkg"
    mod.write_geo(gdf, str(out))
    assert out.exists()
    assert len(gpd.read_file(out)) == len(gdf)


def test_write_geo_shapefile_roundtrip(tiger_dir: Path, tmp_path: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    gdf = mod.merge_shapefiles(paths)
    out = tmp_path / "out" / "blocks.shp"
    mod.write_geo(gdf, str(out))
    assert out.exists()
    assert len(gpd.read_file(out)) == len(gdf)


def test_write_geo_creates_missing_parent_dirs(tiger_dir: Path, tmp_path: Path) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    gdf = mod.merge_shapefiles(paths)
    out = tmp_path / "a" / "b" / "c" / "blocks.gpkg"
    mod.write_geo(gdf, str(out))
    assert out.exists()


def test_write_geo_shapefile_truncates_long_column_names(tmp_path: Path) -> None:
    gdf = gpd.GeoDataFrame(
        {
            "a_very_long_column_name_here": [1],
            "geometry": gpd.GeoSeries([Point(0, 0)], crs="EPSG:4326"),
        }
    )
    out = tmp_path / "out.shp"
    mod.write_geo(gdf, str(out))
    roundtripped = gpd.read_file(out)
    non_geom = [c for c in roundtripped.columns if c != "geometry"]
    assert all(len(c) <= 10 for c in non_geom)


def test_shp_schema_handles_all_nan_object_column() -> None:
    # A tract attribute that matched no block in a left join is an all-NaN object
    # column; astype(str).str.len().max() is NaN (pandas 3.x keeps NaN), which used
    # to crash int(NaN). It must size to a string field instead of raising.
    gdf = gpd.GeoDataFrame(
        {
            "name_blk": ["block a", "block b"],
            "name_trt": [None, None],
            "geometry": [Point(0, 0), Point(1, 1)],
        },
        crs="EPSG:4326",
    )
    props = mod._shp_schema(gdf)["properties"]
    assert props["name_trt"].startswith("str:")
    assert props["name_blk"] == "str:7"


def test_write_geo_shapefile_with_all_nan_object_column_roundtrips(tmp_path: Path) -> None:
    gdf = gpd.GeoDataFrame(
        {
            "minority": [10.0, 30.0],
            "empty_str": pd.Series([None, None], dtype="object"),
            "geometry": gpd.GeoSeries([Point(0, 0), Point(1, 1)], crs="EPSG:4326"),
        }
    )
    out = tmp_path / "out.shp"
    mod.write_geo(gdf, str(out))  # must not raise on the all-NaN object column
    roundtripped = gpd.read_file(out)
    assert len(roundtripped) == 2
    assert roundtripped["minority"].tolist() == [10.0, 30.0]


def test_write_geo_shapefile_falls_back_when_fiona_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    # Simulate an environment without fiona (newer Pythons frequently lack a wheel):
    # setting the module to None makes ``import fiona`` raise ImportError, so write_geo
    # must fall back to GeoPandas' default engine instead of crashing.
    monkeypatch.setitem(sys.modules, "fiona", None)
    gdf = gpd.GeoDataFrame(
        {"v": [1.0, 2.0], "geometry": gpd.GeoSeries([Point(0, 0), Point(1, 1)], crs="EPSG:4326")}
    )
    out = tmp_path / "x.shp"
    mod.write_geo(gdf, str(out))
    assert out.exists()
    assert len(gpd.read_file(out)) == 2


# =============================================================================
# write_csv
# =============================================================================


def test_write_csv_creates_file_with_correct_content(tmp_path: Path) -> None:
    df = pd.DataFrame({"GEO_ID": ["A", "B"], "pop": [10, 20]})
    out = tmp_path / "out.csv"
    mod.write_csv(df, str(out))
    assert out.exists()
    roundtripped = pd.read_csv(out)
    assert len(roundtripped) == 2
    assert list(roundtripped.columns) == ["GEO_ID", "pop"]


def test_write_csv_creates_missing_parent_dirs(tmp_path: Path) -> None:
    df = pd.DataFrame({"a": [1]})
    out = tmp_path / "nested" / "dir" / "out.csv"
    mod.write_csv(df, str(out))
    assert out.exists()


# =============================================================================
# _is_blank
# =============================================================================


def test_is_blank_none() -> None:
    assert mod._is_blank(None) is True


def test_is_blank_empty_string() -> None:
    assert mod._is_blank("") is True


def test_is_blank_whitespace_only() -> None:
    assert mod._is_blank("   ") is True


def test_is_blank_real_path_is_not_blank() -> None:
    assert mod._is_blank("/some/path/file.shp") is False


def test_is_blank_single_char_is_not_blank() -> None:
    assert mod._is_blank("x") is False


# =============================================================================
# _check_placeholders
# =============================================================================


def test_check_placeholders_returns_true_when_defaults_unchanged() -> None:
    # All module-level paths are still at their placeholder defaults out of the box.
    assert mod._check_placeholders() is True


def test_check_placeholders_returns_false_when_paths_overridden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mod, "INPUT_CSV_DIR", str(tmp_path / "csv"))
    monkeypatch.setattr(mod, "INPUT_SHP_DIR", str(tmp_path / "shp"))
    monkeypatch.setattr(mod, "FINAL_JOINED_FEATURES", str(tmp_path / "out.gpkg"))
    monkeypatch.setattr(mod, "INTERMEDIATE_COMBINED_CSV", "")
    monkeypatch.setattr(mod, "INTERMEDIATE_MERGED_SHP", "")
    assert mod._check_placeholders() is False


def test_skip_placeholder_output_blanks_placeholder() -> None:
    assert (
        mod._skip_placeholder_output(
            mod._DEFAULT_INTERMEDIATE_COMBINED_CSV,
            mod._DEFAULT_INTERMEDIATE_COMBINED_CSV,
            "--intermediate-csv",
        )
        == ""
    )


def test_skip_placeholder_output_passes_through_real_path() -> None:
    assert (
        mod._skip_placeholder_output(
            "out/joined.csv", mod._DEFAULT_INTERMEDIATE_COMBINED_CSV, "--intermediate-csv"
        )
        == "out/joined.csv"
    )


def test_run_on_census_downloads_and_tiger_blocks(tmp_path: Path, tiger_dir: Path) -> None:
    fixtures = FIXTURE_DIR / "census"
    csv_dir = tmp_path / "tables"
    csv_dir.mkdir()
    for topic in ("B19001", "B08201", "B01001", "P9", "C16001", "S0801"):
        (archive,) = fixtures.glob(f"*.{topic}_*.zip")
        shutil.copy(archive, csv_dir)
    jobs = []
    for state in ("dc", "md", "va"):
        wac = fixtures / f"{state}_wac_S000_JT00_2023.csv.gz"
        shutil.copy(wac, csv_dir)
        jobs.append(pd.read_csv(wac, dtype={"w_geocode": str}).set_index("w_geocode")["C000"])

    out = tmp_path / "blocks.gpkg"
    totals = tmp_path / "tracts.csv"
    code = mod.run(
        input_csv_dir=str(csv_dir),
        input_shp_dir=str(tiger_dir),
        final_joined_features=str(out),
        tiger_input_glob="tl_*_*_*.shp",
        fips_to_filter=[],
        intermediate_combined_csv=str(totals),
        intermediate_merged_shp="",
    )
    assert code == 0
    blocks = gpd.read_file(out).set_index("GEOID20", verify_integrity=True)
    assert len(blocks) == EXPECTED_TOTAL
    assert {"low_income", "lo_veh_hh", "youth", "minority", "lep", "cmt_wrkrs"} <= set(blocks)
    expected_jobs = pd.concat(jobs, verify_integrity=True)
    assert len(expected_jobs) == 67
    assert blocks.loc[expected_jobs.index, "tot_empl"].tolist() == expected_jobs.tolist()

    # The sample contains only a few blocks per tract. Check that each count
    # sums back to its input wherever the sample has weight to distribute it.
    tracts = pd.read_csv(totals, dtype={"tract_fips": str}).set_index("tract_fips")
    assert len(tracts) == 103
    by_tract = blocks.groupby(blocks.index.str[:11]).sum(numeric_only=True)
    assert set(by_tract.index) == set(tracts.index)
    for source in tracts.columns:
        weight, output = mod.TRACT_COUNT_DISAGG.get(
            source, ("total_hh" if source in mod.HOUSEHOLD_UNIVERSE_COUNTS else "total_pop", source)
        )
        eligible = by_tract.index[by_tract[weight] > 0]
        assert len(eligible) > 0
        assert by_tract.loc[eligible, output].tolist() == pytest.approx(
            tracts.loc[eligible, source].fillna(0).tolist()
        ), source


def test_run_proceeds_when_only_intermediates_are_placeholders(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A caller that passes --input-csv-dir/--input-shp-dir/--output but not the
    # optional intermediates, so they fall back to their placeholder defaults.
    # That must no longer abort the run with "No processing performed".
    csv_dir = tmp_path / "census"
    csv_dir.mkdir()
    shp_dir = tmp_path / "tiger"
    shp_dir.mkdir()
    # The empty input dirs make the real pipeline fail downstream (run() then
    # sys.exit(1)); that's incidental. What matters is that it reached Stage 1
    # instead of short-circuiting at the placeholder guard.
    with caplog.at_level(logging.INFO), pytest.raises(SystemExit):
        mod.run(
            input_csv_dir=str(csv_dir),
            input_shp_dir=str(shp_dir),
            final_joined_features=str(tmp_path / "out.shp"),
        )
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "No processing performed" not in messages
    assert "Stage 1/3" in messages  # got past the guard and began real work


# =============================================================================
# FIPS_FILE / --fips-file
# =============================================================================


def _run_on_tiger_fixtures(tmp_path: Path, **kwargs: Any) -> tuple[int, Path]:
    """Run the pipeline on all three TIGER fixtures with a one-block H9 table."""
    csv_dir = tmp_path / "census"
    csv_dir.mkdir()
    shp_dir = tmp_path / "tiger"
    shp_dir.mkdir()
    for name in FIXTURE_ZIPS:
        shutil.copy(FIXTURE_DIR / "census" / name, shp_dir / name)
    _write_plain_csv(
        csv_dir / "DECENNIALDHC2020.H9-Data.csv",
        _census_csv(
            "GEO_ID,NAME,H9_001N",
            "Geography,Geographic Area Name,!!Total:",
            "1000000US110010022021001,Block A,200",
        ),
    )
    out = tmp_path / "out" / "blocks.gpkg"
    code = mod.run(
        input_csv_dir=str(csv_dir),
        input_shp_dir=str(shp_dir),
        final_joined_features=str(out),
        tiger_input_glob="tl_*_*_*.shp",  # the fixture archives carry a _sample suffix
        intermediate_combined_csv="",
        intermediate_merged_shp="",
        **kwargs,
    )
    return code, out


def test_run_filters_on_fips_file_instead_of_inline_list(tmp_path: Path) -> None:
    # tests/fixtures/planning_settings/county_fips.txt lists 11001, 24031 and 51059;
    # 51013 is ignored.
    code, out = _run_on_tiger_fixtures(
        tmp_path,
        fips_to_filter=["51013"],
        fips_file=str(FIXTURE_DIR / "planning_settings" / "county_fips.txt"),
    )
    assert code == 0
    result = gpd.read_file(out)
    assert set(result["GEOID20"].str[:5]) == {"11001", "24031", "51059"}
    assert len(result) == 14 + 15 + 15


def test_run_returns_2_when_fips_file_is_unusable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        code, out = _run_on_tiger_fixtures(
            tmp_path, fips_file=str(FIXTURE_DIR / "planning_settings" / "county_fips_no_codes.txt")
        )
    assert code == 2
    assert "lists no codes" in caplog.text
    assert not out.exists()


def test_parse_args_accepts_fips_file() -> None:
    args = mod.parse_args(["--fips-file", "county_fips.txt"])
    assert args.fips_file == "county_fips.txt"
    assert mod.parse_args([]).fips_file == mod.FIPS_FILE


def test_filter_each_tiger_layer_before_concat(
    tiger_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = mod.discover_tiger_datasets(tiger_dir, "tl_*_*_*.shp")
    concat = pd.concat
    calls = []

    def record(frames: Any, **kwargs: Any) -> Any:
        calls.append([set(frame["FIPS"]) for frame in frames])
        return concat(frames, **kwargs)

    monkeypatch.setattr(mod.pd, "concat", record)
    result = mod.merge_shapefiles(paths, fips_values=["11001"])
    assert calls == [[{"11001"}]]
    assert len(result) == EXPECTED_COUNTS[0]
    with pytest.raises(ValueError, match="No TIGER blocks"):
        mod.merge_shapefiles(paths, fips_values=["99999"])
