"""Tests for scripts/national_data_tools/uscensus_table_build.py."""

from __future__ import annotations

import gzip
import logging
import zipfile
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

from scripts.national_data_tools import uscensus_table_build as tb_mod
from scripts.national_data_tools.uscensus_table_build import (
    GEO_ID_COL,
    _apply_fips_filter,
    _build_tract_df,
    _clean_name_cols,
    _derive_age,
    _derive_commute,
    _derive_ethnicity,
    _derive_income,
    _derive_language,
    _derive_vehicle,
    _drop_unfriendly_cols,
    _ensure_fips_column,
    _fill_numeric_only,
    _load_and_concat,
    _merge_on_geo_id,
    _read_csv_any,
    _token_match,
    _TractInputs,
    build_joined_table,
    discover_census_files,
)

FIXTURE_DIR = Path("tests/fixtures")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_BLOCK_GEO_PREFIX = "1000000US"
_TRACT_GEO_PREFIX = "1400000US"

# A block GEOID whose numeric portion is exactly 15 digits.
# Positions [9:20] → "11001000100" (tract), [9:24] → "110010001001001" (block).
_BLOCK_GEO_ID = f"{_BLOCK_GEO_PREFIX}110010001001001"
_TRACT_GEO_ID = f"{_TRACT_GEO_PREFIX}11001000100"

# County FIPS embedded in both IDs above.
_COUNTY_FIPS = "11001"


def _census_csv(header: str, label: str, *data_rows: str) -> str:
    """Return a Census-style CSV string with a human-readable label row at index 1."""
    lines = [header, label, *data_rows]
    return "\n".join(lines) + "\n"


def _write_plain_csv(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def _write_gz_csv(path: Path, content: str) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(content)


def _write_zip_csv(zip_path: Path, csv_name: str, content: str) -> None:
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(csv_name, content)


# ---------------------------------------------------------------------------
# _token_match
# ---------------------------------------------------------------------------


def test_token_match_single_token_present() -> None:
    assert _token_match("DECENNIALPL2020.P1-Data.csv", ("P1",)) is True


def test_token_match_single_token_absent() -> None:
    assert _token_match("DECENNIALPL2020.P1-Data.csv", ("H9",)) is False


def test_token_match_case_insensitive() -> None:
    assert _token_match("dc_wac_S000_JT00_2023.csv.gz", ("_s000_jt00_",)) is True


def test_token_match_all_tokens_must_match() -> None:
    assert _token_match("ACSDT5Y2024.B19001-Data.csv", ("B19001", "ACSDT5Y2024")) is True


def test_token_match_partial_tokens_fails() -> None:
    assert _token_match("ACSDT5Y2024.B19001-Data.csv", ("B19001", "DECENNIAL")) is False


def test_token_match_string_token_treated_as_single() -> None:
    assert _token_match("my_P1_file-Data.csv", "P1") is True


# ---------------------------------------------------------------------------
# discover_census_files
# ---------------------------------------------------------------------------


def test_discover_census_files_finds_data_csv(tmp_path: Path) -> None:
    (tmp_path / "DECENNIALPL2020.P1-Data.csv").write_text("x")
    result = discover_census_files(tmp_path, {"POP": ("P1",)})
    assert len(result["POP"]) == 1
    assert result["POP"][0].endswith("P1-Data.csv")


def test_discover_census_files_finds_csv_gz(tmp_path: Path) -> None:
    (tmp_path / "dc_wac_S000_JT00_2023.csv.gz").write_bytes(b"")
    result = discover_census_files(tmp_path, {"JOBS": ("_S000_JT00_",)})
    assert len(result["JOBS"]) == 1


def test_discover_census_files_finds_zip(tmp_path: Path) -> None:
    zip_path = tmp_path / "ACSDT5Y2024.B19001-Data.zip"
    _write_zip_csv(zip_path, "ACSDT5Y2024.B19001-Data.csv", "GEO_ID\n")
    result = discover_census_files(tmp_path, {"INCOME": ("B19001",)})
    assert len(result["INCOME"]) == 1


def test_discover_census_files_ignores_unmatched_files(tmp_path: Path) -> None:
    (tmp_path / "README.txt").write_text("hello")
    (tmp_path / "some_other-Data.csv").write_text("x")
    result = discover_census_files(tmp_path, {"POP": ("P1",)})
    assert result["POP"] == []


def test_discover_census_files_results_are_sorted(tmp_path: Path) -> None:
    for name in ["z_P1-Data.csv", "a_P1-Data.csv", "m_P1-Data.csv"]:
        (tmp_path / name).write_text("x")
    result = discover_census_files(tmp_path, {"POP": ("P1",)})
    assert result["POP"] == sorted(result["POP"])


def test_discover_census_files_recurses_into_subdirs(tmp_path: Path) -> None:
    sub = tmp_path / "sub" / "deeper"
    sub.mkdir(parents=True)
    (sub / "P1-Data.csv").write_text("x")
    result = discover_census_files(tmp_path, {"POP": ("P1",)})
    assert len(result["POP"]) == 1


def test_discover_census_files_drops_in_place_zip_extraction(tmp_path: Path) -> None:
    """A ZIP plus its in-place unzip must resolve to a single source (no double read)."""
    content = "GEO_ID,val\n1400000US11001000100,5\n"
    zip_path = tmp_path / "ACSST5Y2024.S0801_20260613T122436.zip"
    _write_zip_csv(zip_path, "ACSST5Y2024.S0801-Data.csv", content)
    # Unzip into a <stem>/ sibling folder, as a person or calling script may do.
    extracted = tmp_path / zip_path.stem / "ACSST5Y2024.S0801-Data.csv"
    extracted.parent.mkdir(parents=True)
    extracted.write_text(content, encoding="utf-8")

    result = discover_census_files(tmp_path, {"COMMUTE": ("S0801",)})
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

    result = discover_census_files(tmp_path, {"COMMUTE": ("S0801",)})
    assert len(result["COMMUTE"]) == 2


def test_discover_census_files_dedupes_real_s0801_fixture(tmp_path: Path) -> None:
    """The shipped S0801 fixture plus its in-place unzip resolve to one source."""
    src = FIXTURE_DIR / "census" / "ACSST5Y2024.S0801_20260613T122436.zip"
    census = tmp_path / "census"
    census.mkdir()
    zip_copy = census / src.name
    zip_copy.write_bytes(src.read_bytes())
    with zipfile.ZipFile(zip_copy) as zf:
        zf.extractall(census / src.stem)  # in-place extraction

    result = discover_census_files(census, {"COMMUTE": ("S0801",)})
    assert len(result["COMMUTE"]) == 1
    assert result["COMMUTE"][0].endswith(".zip")


# ---------------------------------------------------------------------------
# _read_csv_any
# ---------------------------------------------------------------------------


def test_read_csv_any_plain_csv(tmp_path: Path) -> None:
    p = tmp_path / "test-Data.csv"
    _write_plain_csv(p, "a,b\n1,2\n3,4\n")
    df = _read_csv_any(p)
    assert list(df.columns) == ["a", "b"]
    assert len(df) == 2


def test_read_csv_any_csv_gz(tmp_path: Path) -> None:
    p = tmp_path / "test.csv.gz"
    _write_gz_csv(p, "a,b\n1,2\n")
    df = _read_csv_any(p)
    assert len(df) == 1
    assert df["a"].iloc[0] == 1


def test_read_csv_any_zip_with_data_csv(tmp_path: Path) -> None:
    zip_path = tmp_path / "bundle.zip"
    _write_zip_csv(zip_path, "bundle-Data.csv", "x,y\n10,20\n")
    df = _read_csv_any(zip_path)
    assert list(df.columns) == ["x", "y"]
    assert df["x"].iloc[0] == 10


def test_read_csv_any_zip_missing_data_csv_raises(tmp_path: Path) -> None:
    zip_path = tmp_path / "empty.zip"
    _write_zip_csv(zip_path, "notes.txt", "no csv here")
    with pytest.raises(FileNotFoundError):
        _read_csv_any(zip_path)


# ---------------------------------------------------------------------------
# _fill_numeric_only
# ---------------------------------------------------------------------------


def test_fill_numeric_only_fills_numeric_nans() -> None:
    df = pd.DataFrame({"a": [1.0, float("nan")], "b": [float("nan"), 3.0]})
    result = _fill_numeric_only(df)
    assert result["a"].iloc[1] == 0
    assert result["b"].iloc[0] == 0


def test_fill_numeric_only_leaves_object_columns_untouched() -> None:
    df = pd.DataFrame({"a": [1.0, float("nan")], "name": ["Alice", None]})
    result = _fill_numeric_only(df)
    assert pd.isna(result["name"].iloc[1])


# ---------------------------------------------------------------------------
# _clean_name_cols
# ---------------------------------------------------------------------------


def test_clean_name_cols_strips_control_chars() -> None:
    df = pd.DataFrame({"NAME": ["foo\r\nbar", "baz\ttab"]})
    _clean_name_cols(df)
    assert df["NAME"].iloc[0] == "foo bar"
    assert df["NAME"].iloc[1] == "baz tab"


def test_clean_name_cols_only_touches_name_columns() -> None:
    df = pd.DataFrame({"NAME": ["a\nb"], "OTHER": ["c\nd"]})
    _clean_name_cols(df)
    assert "c\nd" == df["OTHER"].iloc[0]


# ---------------------------------------------------------------------------
# _merge_on_geo_id
# ---------------------------------------------------------------------------


def test_merge_on_geo_id_outer_merges_on_geo_id() -> None:
    left = pd.DataFrame({"GEO_ID": ["A", "B"], "pop": [10, 20]})
    right = pd.DataFrame({"GEO_ID": ["B", "C"], "jobs": [5, 15]})
    result = _merge_on_geo_id(left, right)
    assert set(result["GEO_ID"]) == {"A", "B", "C"}
    assert result.loc[result["GEO_ID"] == "B", "pop"].iloc[0] == 20
    assert result.loc[result["GEO_ID"] == "B", "jobs"].iloc[0] == 5


def test_merge_on_geo_id_left_empty_returns_right() -> None:
    right = pd.DataFrame({"GEO_ID": ["A"], "pop": [5]})
    result = _merge_on_geo_id(pd.DataFrame(), right)
    assert len(result) == 1
    assert "pop" in result.columns


def test_merge_on_geo_id_right_empty_returns_left() -> None:
    left = pd.DataFrame({"GEO_ID": ["A"], "pop": [5]})
    result = _merge_on_geo_id(left, pd.DataFrame())
    assert len(result) == 1
    assert "pop" in result.columns


def test_merge_on_geo_id_drops_duplicate_columns() -> None:
    left = pd.DataFrame({"GEO_ID": ["A"], "NAME": ["Left"], "pop": [5]})
    right = pd.DataFrame({"GEO_ID": ["A"], "NAME": ["Right"], "jobs": [10]})
    result = _merge_on_geo_id(left, right)
    # NAME is a duplicate (not GEO_ID) — only one copy should remain.
    assert result.columns.tolist().count("NAME") == 1


# ---------------------------------------------------------------------------
# _drop_unfriendly_cols
# ---------------------------------------------------------------------------


def test_drop_unfriendly_cols_removes_raw_census_codes() -> None:
    # The regex ^[A-Z]{2,}\d{3,}.* requires 2+ uppercase letters then 3+ digits.
    # NP001E and GEO123 are synthetic names that match this pattern.
    df = pd.DataFrame({"GEO_ID": ["A"], "NAME": ["x"], "NP001E": [100], "total_pop": [200]})
    result = _drop_unfriendly_cols(df)
    assert "NP001E" not in result.columns
    assert "total_pop" in result.columns
    assert "GEO_ID" in result.columns


def test_drop_unfriendly_cols_keeps_friendly_columns() -> None:
    df = pd.DataFrame({"GEO_ID": ["A"], "low_income": [5], "perc_lep": [0.1]})
    result = _drop_unfriendly_cols(df)
    assert list(result.columns) == ["GEO_ID", "low_income", "perc_lep"]


# ---------------------------------------------------------------------------
# _ensure_fips_column
# ---------------------------------------------------------------------------


def test_ensure_fips_column_creates_five_digit_fips() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID]})
    _ensure_fips_column(df)
    assert "FIPS" in df.columns
    assert df["FIPS"].iloc[0] == _COUNTY_FIPS


def test_ensure_fips_column_is_idempotent() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "FIPS": ["99999"]})
    _ensure_fips_column(df)
    assert df["FIPS"].iloc[0] == "99999"


def test_ensure_fips_column_raises_when_no_geo_col() -> None:
    df = pd.DataFrame({"other": [1]})
    with pytest.raises(KeyError):
        _ensure_fips_column(df)


# ---------------------------------------------------------------------------
# _apply_fips_filter
# ---------------------------------------------------------------------------


def test_apply_fips_filter_keeps_only_matching_rows() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID, "1000000US240310001001001"], "pop": [10, 20]})
    result = _apply_fips_filter(df, fips=[_COUNTY_FIPS])
    assert len(result) == 1
    assert result["pop"].iloc[0] == 10


def test_apply_fips_filter_empty_fips_returns_unchanged() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "pop": [10]})
    result = _apply_fips_filter(df, fips=[])
    assert len(result) == 1


def test_apply_fips_filter_none_returns_unchanged() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "pop": [10]})
    result = _apply_fips_filter(df, fips=None)
    assert len(result) == 1


def test_apply_fips_filter_zero_pads_short_fips() -> None:
    df = pd.DataFrame({"GEO_ID": [_BLOCK_GEO_ID], "pop": [10]})
    # Pass county FIPS without leading zero to ensure zero-padding works.
    result = _apply_fips_filter(df, fips=["11001"])
    assert len(result) == 1


# ---------------------------------------------------------------------------
# Derivation functions
# ---------------------------------------------------------------------------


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
    data: dict[str, list[int | str]] = {b: [10] for b in bands}
    data["total_hh"] = [100]
    data[GEO_ID_COL] = [_TRACT_GEO_ID]
    df = pd.DataFrame(data)

    result = _derive_income(df)

    assert result["low_income"].iloc[0] == 100
    assert result["perc_low_income"].iloc[0] == pytest.approx(1.0)
    assert "total_hh" not in result.columns


def test_derive_ethnicity_computes_minority_sum_and_percentage() -> None:
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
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
    result = _derive_ethnicity(df)
    # minority = total_pop - white = 90 = all_hisp(30) + the non-white NH race
    # categories (60): Hispanic/Latino residents must be included, not dropped.
    assert result["minority"].iloc[0] == 90
    assert result["perc_minority"].iloc[0] == pytest.approx(0.45)
    assert "total_pop" not in result.columns


def test_derive_language_computes_lep_percentage() -> None:
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
            "total_lang_pop": [200],
            "spanish_engnwell": [20],
            "korean_engnwell": [10],
        }
    )
    result = _derive_language(df)
    assert result["all_nwell"].iloc[0] == 30
    assert result["perc_lep"].iloc[0] == pytest.approx(0.15)


def test_derive_language_zero_lang_pop_yields_zero_lep() -> None:
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
            "total_lang_pop": [0],
            "spanish_engnwell": [0],
        }
    )
    result = _derive_language(df)
    assert result["perc_lep"].iloc[0] == pytest.approx(0.0)


# Every C16001 "Speak English less than 'very well'" estimate -- the LEP rows. The
# "very well" rows (e.g. _037E, other languages) must never be counted as LEP.
_C16001_LEP_CODES = [f"C16001_{n:03d}E" for n in (5, 8, 11, 14, 17, 20, 23, 26, 29, 32, 35, 38)]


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
    inputs = _TractInputs(
        income_files=[],
        ethnicity_files=[],
        language_files=[str(path)],
        vehicle_files=[],
        age_files=[],
        commute_files=[],
    )
    result = _build_tract_df(inputs)
    assert result["all_nwell"].iloc[0] == sum(values[c] for c in _C16001_LEP_CODES)


def test_build_tract_df_lep_matches_real_fixture() -> None:
    zip_path = next((FIXTURE_DIR / "census").glob("ACSDT5Y2024.C16001_*.zip"))
    raw = _read_csv_any(zip_path, skiprows=[1])
    expected = raw[_C16001_LEP_CODES].apply(pd.to_numeric, errors="coerce").fillna(0).sum().sum()
    inputs = _TractInputs(
        income_files=[],
        ethnicity_files=[],
        language_files=[str(zip_path)],
        vehicle_files=[],
        age_files=[],
        commute_files=[],
    )
    assert _build_tract_df(inputs)["all_nwell"].sum() == pytest.approx(expected)


def test_derive_vehicle_computes_low_vehicle_metrics() -> None:
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
            "all_hhs": [100],
            "veh_0_all_hh": [20],
            "veh_1_all_hh": [40],
            "veh_1_hh_1": [15],
        }
    )
    result = _derive_vehicle(df)
    assert result["all_lo_veh_hh"].iloc[0] == 60
    # modified count excludes the 15 one-person/one-vehicle households
    assert result["all_lo_veh_hh_mod"].iloc[0] == 45
    assert result["perc_lo_veh"].iloc[0] == pytest.approx(0.6)
    assert result["perc_0_veh"].iloc[0] == pytest.approx(0.2)
    assert result["perc_1_veh"].iloc[0] == pytest.approx(0.4)
    # perc_lo_veh_mod = all_lo_veh_hh_mod / all_hhs
    assert result["perc_lo_veh_mod"].iloc[0] == pytest.approx(0.45)


def test_derive_vehicle_handles_zero_households() -> None:
    # Unpopulated geographies (e.g. parks, water) have no households; the
    # percentage shares must resolve to 0 rather than inf/NaN.
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
            "all_hhs": [0],
            "veh_0_all_hh": [0],
            "veh_1_all_hh": [0],
            "veh_1_hh_1": [0],
        }
    )
    result = _derive_vehicle(df)
    assert result["all_lo_veh_hh"].iloc[0] == 0
    assert result["all_lo_veh_hh_mod"].iloc[0] == 0
    for col in ("perc_lo_veh", "perc_0_veh", "perc_1_veh", "perc_veh_1_hh_1", "perc_lo_veh_mod"):
        assert result[col].iloc[0] == 0


def test_derive_age_computes_youth_and_elderly() -> None:
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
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
    result = _derive_age(df)
    expected_youth = 20 + 18 + 10 + 10 + 5 + 5 + 4 + 4
    expected_elderly = 30 + 32 + 15 + 17 + 10 + 10 + 8 + 9 + 5 + 6 + 4 + 5
    assert result["all_youth"].iloc[0] == expected_youth
    assert result["all_elderly"].iloc[0] == expected_elderly
    assert result["perc_youth"].iloc[0] == pytest.approx(round(expected_youth / 1000, 3))
    assert "total_pop" not in result.columns


def test_derive_age_without_total_pop_skips_percentages() -> None:
    df = pd.DataFrame({GEO_ID_COL: [_TRACT_GEO_ID], "m_15_17": [10], "f_15_17": [10]})
    result = _derive_age(df)
    assert "perc_youth" not in result.columns
    assert result["all_youth"].iloc[0] == 20


def test_derive_commute_reconstructs_counts_from_percentages() -> None:
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
            "commute_workers": [1000],
            "perc_drove_alone": [80.0],
            "perc_carpool": [10.0],
            "perc_transit": [5.0],
            "perc_wfh": [4.0],
            "mean_travel_time": [22.5],
        }
    )
    result = _derive_commute(df)
    # workers * pct / 100
    assert result["commute_drove"].iloc[0] == pytest.approx(800.0)
    assert result["commute_carpool"].iloc[0] == pytest.approx(100.0)
    assert result["commute_transit"].iloc[0] == pytest.approx(50.0)
    assert result["commute_wfh"].iloc[0] == pytest.approx(40.0)
    # person-minutes = commuters * mean, where the Census mean excludes the 40 home
    # workers; commute_timed is the matching denominator
    assert result["commute_timed"].iloc[0] == pytest.approx(960.0)
    assert result["commute_person_min"].iloc[0] == pytest.approx(21_600.0)
    # the readable percentages survive for the flat table
    assert result["perc_transit"].iloc[0] == pytest.approx(5.0)


def test_derive_commute_coerces_jam_values_to_nan() -> None:
    """Census suppression tokens (e.g. ``(X)``) coerce to NaN, not a crash."""
    df = pd.DataFrame(
        {
            GEO_ID_COL: [_TRACT_GEO_ID],
            "commute_workers": ["0"],
            "perc_drove_alone": ["(X)"],
            "perc_carpool": ["(X)"],
            "perc_transit": ["(X)"],
            "perc_wfh": ["(X)"],
            "mean_travel_time": ["(X)"],
        }
    )
    result = _derive_commute(df)
    # Suppressed percentages coerce to NaN, so the derived count is NaN (unknown,
    # not zero); build_joined_table's _fill_numeric_only zero-fills it downstream.
    assert pd.isna(result["commute_transit"].iloc[0])
    assert pd.isna(result["mean_travel_time"].iloc[0])
    # A suppressed mean contributes neither minutes nor commuters to the mean.
    assert result["commute_timed"].iloc[0] == 0
    assert result["commute_person_min"].iloc[0] == 0


# ---------------------------------------------------------------------------
# _load_and_concat
# ---------------------------------------------------------------------------


def test_load_and_concat_empty_list_returns_empty_df(tmp_path: Path) -> None:
    result = _load_and_concat([])
    assert result.empty


def test_load_and_concat_reads_and_returns_single_file(tmp_path: Path) -> None:
    p = tmp_path / "p1-Data.csv"
    _write_plain_csv(p, "GEO_ID,NAME,P1_001N\nlabel,label,label\nA,Area A,50\n")
    result = _load_and_concat([str(p)], skiprows=[1])
    assert len(result) == 1
    assert result["P1_001N"].iloc[0] == 50


def test_load_and_concat_concatenates_multiple_files(tmp_path: Path) -> None:
    for i, name in enumerate(["a-Data.csv", "b-Data.csv"]):
        (tmp_path / name).write_text(f"GEO_ID,val\nGEO_{i},{i * 10}\n", encoding="utf-8")
    result = _load_and_concat([str(tmp_path / "a-Data.csv"), str(tmp_path / "b-Data.csv")])
    assert len(result) == 2


def test_load_and_concat_applies_column_rename(tmp_path: Path) -> None:
    p = tmp_path / "pop-Data.csv"
    _write_plain_csv(p, "GEO_ID,NAME,P1_001N\nlabel,label,label\nA,Area A,42\n")
    result = _load_and_concat(
        [str(p)],
        skiprows=[1],
        rename={"P1_001N": "total_pop"},
    )
    assert "total_pop" in result.columns
    assert result["total_pop"].iloc[0] == 42


def test_load_and_concat_reads_zip_transparently(tmp_path: Path) -> None:
    zip_path = tmp_path / "P1-Data.zip"
    csv_content = "GEO_ID,P1_001N\nA,99\n"
    _write_zip_csv(zip_path, "P1-Data.csv", csv_content)
    result = _load_and_concat([str(zip_path)])
    assert result["P1_001N"].iloc[0] == 99


def test_load_and_concat_rejects_conflicting_duplicate_geo_ids(tmp_path: Path) -> None:
    a = tmp_path / "ACSDT5Y2023.B19001-Data.csv"
    b = tmp_path / "ACSDT5Y2024.B19001-Data.csv"
    _write_plain_csv(a, f"GEO_ID,val\n{_TRACT_GEO_ID},10\n")
    _write_plain_csv(b, f"GEO_ID,val\n{_TRACT_GEO_ID},99\n")
    with pytest.raises(ValueError, match="conflicting") as excinfo:
        _load_and_concat([str(a), str(b)])
    assert a.name in str(excinfo.value)
    assert b.name in str(excinfo.value)


def test_token_match_requires_whole_table_code() -> None:
    assert _token_match("ACSDT5Y2024.B19001A-Data.csv", ("B19001",)) is False
    assert _token_match("DECENNIALDHC2020.P12-Data.csv", ("P1",)) is False
    assert _token_match("ACSDT5Y2023.B19001-Data.csv", ("ACSDT5Y2024", "B19001")) is False


# ---------------------------------------------------------------------------
# build_joined_table  (integration — generates minimal in-memory fixtures)
# ---------------------------------------------------------------------------


def _make_block_pop_csv(geo_id: str = _BLOCK_GEO_ID, pop: int = 100) -> str:
    return _census_csv(
        "GEO_ID,NAME,P1_001N",
        "Geography,Geographic Area Name,!!Total:",
        f"{geo_id},Test Block,{pop}",
    )


def _make_block_hh_csv(geo_id: str = _BLOCK_GEO_ID, hh: int = 40) -> str:
    return _census_csv(
        "GEO_ID,H9_001N",
        "Geography,!!Total:",
        f"{geo_id},{hh}",
    )


def _make_wac_csv(geocode: str = "110010001001001", jobs: int = 50) -> str:
    return f"w_geocode,C000,CE01,CE02,CE03\n{geocode},{jobs},10,15,25\n"


@pytest.fixture()
def minimal_block_files(tmp_path: Path) -> dict[str, list[str]]:
    """Write minimal block-level CSV fixtures and return paths by role."""
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    wac_path = tmp_path / "wac_S000_JT00.csv.gz"

    _write_plain_csv(pop_path, _make_block_pop_csv())
    _write_plain_csv(hh_path, _make_block_hh_csv())
    _write_gz_csv(wac_path, _make_wac_csv())

    return {
        "pop_files": [str(pop_path)],
        "hh_files": [str(hh_path)],
        "jobs_files": [str(wac_path)],
    }


def test_build_joined_table_block_only_produces_rows(
    minimal_block_files: dict[str, list[str]],
) -> None:
    df = build_joined_table(**minimal_block_files)
    assert len(df) >= 1
    assert "total_pop" in df.columns
    assert df["total_pop"].iloc[0] == 100


def test_build_joined_table_no_unfriendly_cols(
    minimal_block_files: dict[str, list[str]],
) -> None:
    df = build_joined_table(**minimal_block_files)
    unfriendly = [c for c in df.columns if len(c) >= 5 and c[:2].isupper() and c[2:5].isdigit()]
    assert unfriendly == [], f"Raw Census codes leaked into output: {unfriendly}"


def test_build_joined_table_fips_filter_removes_other_counties(
    tmp_path: Path,
    minimal_block_files: dict[str, list[str]],
) -> None:
    # Add a second block in a different county (24031).
    pop2 = _make_block_pop_csv(geo_id="1000000US240310001001001", pop=999)
    pop_path2 = tmp_path / "P1b-Data.csv"
    _write_plain_csv(pop_path2, pop2)
    files = dict(minimal_block_files)
    files["pop_files"] = files["pop_files"] + [str(pop_path2)]

    df = build_joined_table(**files, county_fips_filter=[_COUNTY_FIPS])
    assert all(df["FIPS"] == _COUNTY_FIPS)


def test_build_joined_table_keeps_leading_zero_in_lodes_geocode(tmp_path: Path) -> None:
    # Alabama (state FIPS 01): pandas reads w_geocode as an integer and drops the 0.
    pop_path = tmp_path / "P1-Data.csv"
    wac_path = tmp_path / "al_wac_S000_JT00_2023.csv.gz"
    _write_plain_csv(pop_path, _make_block_pop_csv(geo_id="1000000US010010201001000", pop=100))
    _write_gz_csv(wac_path, _make_wac_csv(geocode="010010201001000", jobs=50))

    df = build_joined_table(pop_files=[str(pop_path)], hh_files=[], jobs_files=[str(wac_path)])

    assert df[GEO_ID_COL].tolist() == ["1000000US010010201001000"]
    assert df["total_pop"].iloc[0] == 100
    assert df["tot_empl"].iloc[0] == 50


def test_build_joined_table_with_tract_income(tmp_path: Path) -> None:
    """Adding income files produces low_income and perc_low_income columns."""
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    income_path = tmp_path / "B19001-Data.csv"

    _write_plain_csv(pop_path, _make_block_pop_csv())
    _write_plain_csv(hh_path, _make_block_hh_csv())

    # Tract-level income CSV — GEO_ID[9:] must match block's GEO_ID[9:20].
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
        ]
    )
    _write_plain_csv(
        income_path,
        _census_csv(
            f"GEO_ID,NAME,{bands}",
            "Geography,Geographic Area Name," + ",".join(["label"] * 11),
            f"{_TRACT_GEO_ID},Test Tract,100,10,10,10,10,10,10,10,10,10,10",
        ),
    )

    df = build_joined_table(
        pop_files=[str(pop_path)],
        hh_files=[str(hh_path)],
        jobs_files=[],
        income_files=[str(income_path)],
    )
    assert "low_income" in df.columns
    assert "perc_low_income" in df.columns


def test_build_joined_table_splits_tract_counts_across_blocks(tmp_path: Path) -> None:
    # Count allocation: household counts split by block households (H9), person counts
    # by block population (P1); both sum back to the tract total, rates stay per tract.
    blocks = [("1000000US110010001001001", 100, 10), ("1000000US110010001001002", 300, 30)]
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N", "Geo,Name,Total", *[f"{g},Block,{p}" for g, p, _ in blocks]
        ),
    )
    _write_plain_csv(
        hh_path, _census_csv("GEO_ID,H9_001N", "Geo,Total", *[f"{g},{h}" for g, _, h in blocks])
    )
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    income_path = tmp_path / "B19001-Data.csv"
    _write_plain_csv(
        income_path,
        _census_csv(
            f"GEO_ID,NAME,{bands}",
            "Geo,Name," + ",".join(["l"] * 11),
            f"{_TRACT_GEO_ID},Tract,100," + ",".join(["8"] * 10),
        ),
    )
    eth_cols = "P9_001N,P9_002N,P9_005N,P9_006N,P9_007N,P9_008N,P9_009N,P9_010N,P9_011N"
    eth_path = tmp_path / "P9-Data.csv"
    _write_plain_csv(
        eth_path,
        _census_csv(
            f"GEO_ID,NAME,{eth_cols}",
            "Geo,Name," + ",".join(["l"] * 9),
            f"{_TRACT_GEO_ID},Tract,200,0,160,40,0,0,0,0,0",
        ),
    )
    df = build_joined_table(
        pop_files=[str(pop_path)],
        hh_files=[str(hh_path)],
        jobs_files=[],
        income_files=[str(income_path)],
        ethnicity_files=[str(eth_path)],
    ).sort_values("total_pop")
    assert df["low_income"].tolist() == pytest.approx([20.0, 60.0])  # 80 split 10:30
    assert df["minority"].tolist() == pytest.approx([10.0, 30.0])  # 40 split 100:300
    assert df["white"].sum() == pytest.approx(160.0)
    assert df["perc_low_income"].tolist() == pytest.approx([0.8, 0.8])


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


def test_build_joined_table_rolls_block_groups_up_to_tract(tmp_path: Path) -> None:
    # Issue #181: block-group rows (12-digit key) used to match no block, leaving the
    # block at low_income 0 plus an unmatched block-group row. Summed to the tract
    # first, they now split across the tract's blocks like a tract download.
    blocks = [("1000000US110010001001001", 100, 10), ("1000000US110010001001002", 300, 30)]
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N", "Geo,Name,Total", *[f"{g},Block,{p}" for g, p, _ in blocks]
        ),
    )
    _write_plain_csv(
        hh_path, _census_csv("GEO_ID,H9_001N", "Geo,Total", *[f"{g},{h}" for g, _, h in blocks])
    )
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    df = build_joined_table(
        pop_files=[str(pop_path)], hh_files=[str(hh_path)], jobs_files=[], income_files=[bg]
    ).sort_values("total_pop")
    assert len(df) == 2  # no unmatched block-group rows
    assert df["low_income"].tolist() == pytest.approx([20.0, 60.0])  # 80 split 10:30
    assert df["perc_low_income"].tolist() == pytest.approx([0.8, 0.8])


def test_build_joined_table_warns_when_block_groups_miss_part_of_a_tract(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The tract's residents live in block groups 1 and 2; the download has only group 1,
    # so the summed tract total is too low.
    blocks = [("1000000US110010001001001", 100), ("1000000US110010001002001", 300)]
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N", "Geo,Name,Total", *[f"{g},Block,{p}" for g, p in blocks]
        ),
    )
    bg = _write_b19001(tmp_path / "bg.B19001-Data.csv", ("1500000US110010001001", 60, 50))
    with caplog.at_level(logging.WARNING):
        build_joined_table(pop_files=[str(pop_path)], hh_files=[], jobs_files=[], income_files=[bg])
    assert "INCOME_FILES: 1 tract(s) (e.g. 11001000100)" in caplog.text
    assert "110010001002" in caplog.text and "300 residents" in caplog.text


def test_build_joined_table_rejects_tract_and_block_group_of_same_table(tmp_path: Path) -> None:
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(pop_path, _make_block_pop_csv())
    tract = _write_b19001(tmp_path / "tract.B19001-Data.csv", (_TRACT_GEO_ID, 100, 80))
    bg = _write_b19001(
        tmp_path / "bg.B19001-Data.csv",
        ("1500000US110010001001", 60, 50),
        ("1500000US110010001002", 40, 30),
    )
    with pytest.raises(ValueError, match="more than one geography level") as err:
        build_joined_table(
            pop_files=[str(pop_path)], hh_files=[], jobs_files=[], income_files=[tract, bg]
        )
    assert tract in str(err.value) and bg in str(err.value)


def test_build_joined_table_duplicated_inputs_do_not_multiply_rows(tmp_path: Path) -> None:
    # The same block row and the same tract row each supplied twice used to fan out
    # to 2 x 2 = 4 rows for the one block; identical repeats now collapse first.
    pop_paths = [tmp_path / "a" / "P1-Data.csv", tmp_path / "b" / "P1-Data.csv"]
    inc_paths = [tmp_path / "a" / "B19001-Data.csv", tmp_path / "b" / "B19001-Data.csv"]
    bands = ",".join(f"B19001_{n:03d}E" for n in range(1, 12))
    for pop_path, inc_path in zip(pop_paths, inc_paths):
        pop_path.parent.mkdir(exist_ok=True)
        _write_plain_csv(pop_path, _make_block_pop_csv())
        _write_plain_csv(
            inc_path,
            _census_csv(
                f"GEO_ID,NAME,{bands}",
                "Geography,Geographic Area Name," + ",".join(["label"] * 11),
                f"{_TRACT_GEO_ID},Test Tract," + ",".join(["10"] * 11),
            ),
        )
    df = build_joined_table(
        pop_files=[str(p) for p in pop_paths],
        hh_files=[],
        jobs_files=[],
        income_files=[str(p) for p in inc_paths],
    )
    assert len(df) == 1


def test_build_joined_table_with_tract_commute(tmp_path: Path) -> None:
    """Adding S0801 files yields readable percentages and additive worker counts."""
    pop_path = tmp_path / "P1-Data.csv"
    hh_path = tmp_path / "H9-Data.csv"
    commute_path = tmp_path / "ACSST5Y2024.S0801-Data.csv"

    _write_plain_csv(pop_path, _make_block_pop_csv())
    _write_plain_csv(hh_path, _make_block_hh_csv())

    cols = (
        "S0801_C01_001E,S0801_C01_003E,S0801_C01_004E,S0801_C01_009E,S0801_C01_013E,S0801_C01_046E"
    )
    _write_plain_csv(
        commute_path,
        _census_csv(
            f"GEO_ID,NAME,{cols}",
            "Geography,Geographic Area Name," + ",".join(["label"] * 6),
            # workers=1000, drove=80%, carpool=10%, transit=5%, wfh=4%, mean=22.5 min
            f"{_TRACT_GEO_ID},Test Tract,1000,80.0,10.0,5.0,4.0,22.5",
        ),
    )

    df = build_joined_table(
        pop_files=[str(pop_path)],
        hh_files=[str(hh_path)],
        jobs_files=[],
        commute_files=[str(commute_path)],
    )
    assert "perc_transit" in df.columns
    assert "commute_transit" in df.columns
    assert "commute_person_min" in df.columns
    assert df["commute_transit"].iloc[0] == pytest.approx(50.0)
    assert df["commute_person_min"].iloc[0] == pytest.approx(21_600.0)
    assert df["commute_timed"].iloc[0] == pytest.approx(960.0)


def _write_s0801(path: Path, *rows: tuple[str, str]) -> str:
    """Write an S0801 file of (GEO_ID, mean travel time) rows; 1000 workers, 0% WFH."""
    cols = (
        "S0801_C01_001E,S0801_C01_003E,S0801_C01_004E,S0801_C01_009E,S0801_C01_013E,S0801_C01_046E"
    )
    _write_plain_csv(
        path,
        _census_csv(
            f"GEO_ID,NAME,{cols}",
            "Geo,Name," + ",".join(["l"] * 6),
            *[f"{geo},Tract,1000,80.0,10.0,5.0,0.0,{mean}" for geo, mean in rows],
        ),
    )
    return str(path)


def test_build_joined_table_keeps_mean_travel_time_per_block(tmp_path: Path) -> None:
    # A tract mean is not a count: blocks holding 25% and 75% of residents both
    # report the tract's 40 minutes, matching their person-minutes / commuters.
    blocks = [("1000000US110010001001001", 25), ("1000000US110010001001002", 75)]
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N", "Geo,Name,Total", *[f"{g},Block,{p}" for g, p in blocks]
        ),
    )
    s0801 = _write_s0801(tmp_path / "ACSST5Y2024.S0801-Data.csv", (_TRACT_GEO_ID, "40.0"))
    df = build_joined_table(
        pop_files=[str(pop_path)], hh_files=[], jobs_files=[], commute_files=[s0801]
    ).sort_values("total_pop")
    assert df["mean_travel_time"].tolist() == pytest.approx([40.0, 40.0])
    assert df["commute_person_min"].tolist() == pytest.approx([10_000.0, 30_000.0])
    assert df["commute_timed"].tolist() == pytest.approx([250.0, 750.0])


def test_build_joined_table_mean_travel_time_nan_without_timed_commuters(
    tmp_path: Path,
) -> None:
    # An empty block and a block in a tract with a suppressed mean have no timed
    # commuters, so their mean is unknown (NaN), not a 0-minute commute.
    blocks = [
        ("1000000US110010001001001", 100),
        ("1000000US110010001001002", 0),
        ("1000000US110010002001001", 50),
    ]
    pop_path = tmp_path / "P1-Data.csv"
    _write_plain_csv(
        pop_path,
        _census_csv(
            "GEO_ID,NAME,P1_001N", "Geo,Name,Total", *[f"{g},Block,{p}" for g, p in blocks]
        ),
    )
    s0801 = _write_s0801(
        tmp_path / "ACSST5Y2024.S0801-Data.csv",
        (_TRACT_GEO_ID, "30.0"),
        ("1400000US11001000200", "(X)"),
    )
    df = build_joined_table(
        pop_files=[str(pop_path)], hh_files=[], jobs_files=[], commute_files=[s0801]
    ).set_index("block_id_synth")
    assert df.loc["110010001001001", "mean_travel_time"] == pytest.approx(30.0)
    assert pd.isna(df.loc["110010001001002", "mean_travel_time"])
    assert pd.isna(df.loc["110010002001001", "mean_travel_time"])


# ---------------------------------------------------------------------------
# discover_census_files  (integration using existing test fixtures)
# ---------------------------------------------------------------------------


def test_discover_census_files_with_real_fixtures() -> None:
    """The real fixture directory contains files for all expected topics."""
    result = discover_census_files(FIXTURE_DIR / "census")
    # At minimum the P1 (population), B19001 (income), and S0801 (commute) fixtures
    # must be found.
    assert len(result["POP_FILES"]) >= 1
    assert len(result["INCOME_FILES"]) >= 1
    assert len(result["COMMUTE_FILES"]) >= 1


# ---------------------------------------------------------------------------
# COUNTY_FIPS_FILE
# ---------------------------------------------------------------------------


def _configure_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fips_file: Path
) -> tuple[ModuleType, Path]:
    """Point main() at two blocks in counties 11001 and 24031 and *fips_file*."""
    data_dir = tmp_path / "census"
    data_dir.mkdir()
    _write_plain_csv(
        data_dir / "DECENNIALPL2020.P1-Data.csv",
        _census_csv(
            "GEO_ID,NAME,P1_001N",
            "Geography,Geographic Area Name,!!Total:",
            f"{_BLOCK_GEO_ID},DC Block,100",
            "1000000US240310001001001,MD Block,200",
        ),
    )
    out_csv = tmp_path / "out" / "joined_blocks.csv"
    monkeypatch.setattr(tb_mod, "ROOT_DATA_DIR", str(data_dir))
    monkeypatch.setattr(tb_mod, "OUTPUT_DIR", None)
    monkeypatch.setattr(tb_mod, "CSV_OUTPUT_PATH", str(out_csv))
    monkeypatch.setattr(tb_mod, "COUNTY_FIPS_FILTER", [_COUNTY_FIPS])
    monkeypatch.setattr(tb_mod, "COUNTY_FIPS_FILE", str(fips_file))
    return tb_mod, out_csv


def test_main_filters_on_county_fips_file_instead_of_inline_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # tests/fixtures/planning_settings/county_fips.txt lists 11001, 24031 and 51059; the inline list
    # has only 11001, so the 24031 block shows the file was used.
    mod, out_csv = _configure_main(
        monkeypatch, tmp_path, Path("tests/fixtures/planning_settings/county_fips.txt")
    )
    with caplog.at_level(logging.WARNING):
        assert mod.main() == 0
    out = pd.read_csv(out_csv, dtype={"FIPS": str})
    assert out["FIPS"].tolist() == ["11001", "24031"]
    assert "ignoring the inline list" in caplog.text


def test_main_returns_2_when_county_fips_file_lists_no_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    mod, out_csv = _configure_main(
        monkeypatch, tmp_path, Path("tests/fixtures/planning_settings/county_fips_no_codes.txt")
    )
    with caplog.at_level(logging.ERROR):
        assert mod.main() == 2
    assert "lists no codes" in caplog.text
    assert not out_csv.exists()
