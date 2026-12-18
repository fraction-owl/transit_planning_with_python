import logging
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

script_dir = Path("scripts/facilities_tools").resolve()
sys.path.append(str(script_dir))

import stop_upgrades_flagger as target  # noqa: E402

FIXTURE_PATH = Path("tests/fixtures/stop_usage_by_stop_id_sample.csv")


# =============================================================================
# Helpers
# =============================================================================


def _make_ridership_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "STOP_ID": ["1257", "2169", "9839"],
            "XBOARDINGS": ["4", "5", "30"],
        }
    )


def _make_flaggable_df() -> pd.DataFrame:
    """Covers all threshold boundary cases for compute_flags."""
    return pd.DataFrame(
        {
            "STOP_ID": ["A", "B", "C", "D", "E"],
            "XBOARDINGS": [0, 1, 10, 25, 100],
            "SHELTER": ["N", "N", "N", "N", "Y"],
            "BENCH": ["N", "N", "N", "N", "Y"],
            "TRASHCAN": ["N", "N", "N", "N", "Y"],
            "PAD": ["N", "N", "N", "N", "Y"],
        }
    )


def _make_duplicate_stop_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "STOP_ID": ["1257", "1257", "2169"],
            "XBOARDINGS": [5, 8, 12],
            "SHELTER": ["N", "Y", "N"],
            "BENCH": ["N", "N", "Y"],
            "TRASHCAN": ["N", "N", "N"],
            "PAD": ["Y", "N", "Y"],
        }
    )


def _make_ridership_merge_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "STOP_ID": ["1257", "2169", "9999"],
            "XBOARDINGS": ["4", "12", "5"],
        }
    )


def _make_amenity_merge_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "stop_code": ["1257", "2169"],
            "SHELTER": ["Y", "N"],
            "BENCH": ["N", "Y"],
            "TRASHCAN": ["N", "N"],
            "PAD": ["Y", "N"],
        }
    )


# =============================================================================
# _standardise_yn
# =============================================================================


def test_standardise_yn_uppercases_lowercase_values() -> None:
    """Lowercase 'y' and 'n' are converted to uppercase."""
    s = pd.Series(["y", "Y", "n", "N"])
    result = target._standardise_yn(s)
    assert list(result) == ["Y", "Y", "N", "N"]


def test_standardise_yn_strips_whitespace() -> None:
    """Leading/trailing whitespace is stripped before uppercasing."""
    s = pd.Series([" y ", " N ", "  Y  "])
    result = target._standardise_yn(s)
    assert list(result) == ["Y", "N", "Y"]


def test_standardise_yn_keeps_blanks_missing() -> None:
    """NaN, None and blank values stay missing (unknown), not 'N'."""
    s = pd.Series([None, float("nan"), "", "Y"])
    result = target._standardise_yn(s)
    assert result.iloc[:3].isna().all()
    assert result.iloc[3] == "Y"


def test_standardise_yn_accepts_yes_true_and_one() -> None:
    """Common spellings of present/absent are recognised."""
    s = pd.Series(["Yes", "TRUE", "1", "no", "False", "0"])
    result = target._standardise_yn(s)
    assert list(result) == ["Y", "Y", "Y", "N", "N", "N"]


def test_standardise_yn_unrecognised_value_is_missing() -> None:
    """Values that are neither present nor absent are treated as unknown."""
    s = pd.Series(["maybe", "Y"])
    result = target._standardise_yn(s)
    assert pd.isna(result.iloc[0])
    assert result.iloc[1] == "Y"


def test_standardise_yn_accepts_counts() -> None:
    """Counts above zero are present, zero is absent, and negatives are unknown."""
    s = pd.Series(["2", "0", "1.5", " 3 ", "-1"])
    result = target._standardise_yn(s)
    assert list(result.iloc[:4]) == ["Y", "N", "Y", "Y"]
    assert pd.isna(result.iloc[4])


def test_standardise_yn_empty_series() -> None:
    """An empty series passes through without error."""
    s = pd.Series([], dtype=str)
    result = target._standardise_yn(s)
    assert len(result) == 0


# =============================================================================
# _prepare_amenity_columns
# =============================================================================


def test_prepare_amenity_columns_adds_missing_columns() -> None:
    """Missing amenity columns are created and marked UNKNOWN."""
    df = _make_ridership_df()
    result = target._prepare_amenity_columns(df)
    for col in ["SHELTER", "BENCH", "TRASHCAN", "PAD"]:
        assert col in result.columns
        assert (result[col] == target.UNKNOWN_VALUE).all()


def test_prepare_amenity_columns_standardises_existing() -> None:
    """An existing amenity column with mixed case/whitespace is normalised."""
    df = _make_ridership_df()
    df["SHELTER"] = [" y ", "n", "Y"]
    result = target._prepare_amenity_columns(df)
    assert list(result["SHELTER"]) == ["Y", "N", "Y"]


def test_prepare_amenity_columns_preserves_other_columns() -> None:
    """Non-amenity columns are not dropped."""
    df = _make_ridership_df()
    result = target._prepare_amenity_columns(df)
    assert "STOP_ID" in result.columns
    assert "XBOARDINGS" in result.columns


# =============================================================================
# _convert_ridership
# =============================================================================


def test_convert_ridership_float_strings_keep_decimals() -> None:
    """Float strings keep their decimals (no truncation before aggregation)."""
    df = pd.DataFrame({"XBOARDINGS": ["4.034", "12.354", "3.712"]})
    result = target._convert_ridership(df)
    assert result["XBOARDINGS"].tolist() == [4.034, 12.354, 3.712]


def test_convert_ridership_non_numeric_becomes_zero() -> None:
    """Non-numeric and null values are coerced to 0."""
    df = pd.DataFrame({"XBOARDINGS": ["abc", None, "10"]})
    result = target._convert_ridership(df)
    assert result["XBOARDINGS"].tolist() == [0, 0, 10]


def test_convert_ridership_removes_thousands_separators() -> None:
    """Comma-formatted values are read as numbers, not zeroed."""
    df = pd.DataFrame({"XBOARDINGS": ["1,250", " 2,000.5 ", "7"]})
    result = target._convert_ridership(df)
    assert result["XBOARDINGS"].tolist() == [1250, 2000.5, 7]


def test_convert_ridership_logs_non_numeric_values(caplog: pytest.LogCaptureFixture) -> None:
    """Non-numeric values are reported before being zeroed; blanks are not."""
    df = pd.DataFrame({"XBOARDINGS": ["n/a", "", "10"]})
    with caplog.at_level(logging.WARNING):
        target._convert_ridership(df)
    assert "1 non-numeric value(s) ['n/a']" in caplog.text


def test_convert_ridership_fixture_values_are_non_negative_numbers() -> None:
    """All fixture ridership values convert to non-negative numbers."""
    df = pd.read_csv(FIXTURE_PATH, dtype=str)
    result = target._convert_ridership(df)
    assert (result["XBOARDINGS"] >= 0).all()
    assert pd.api.types.is_numeric_dtype(result["XBOARDINGS"])


# =============================================================================
# _needs_aggregation
# =============================================================================


def test_needs_aggregation_forced_true_regardless_of_data() -> None:
    """Returns True when AGGREGATE_BY_STOP is True, even without duplicates."""
    df = pd.DataFrame({"STOP_ID": ["1", "2", "3"]})
    with patch.object(target, "AGGREGATE_BY_STOP", True):
        assert target._needs_aggregation(df) is True


def test_needs_aggregation_forced_false_ignores_duplicates() -> None:
    """Returns False when AGGREGATE_BY_STOP is False, even with duplicates."""
    df = pd.DataFrame({"STOP_ID": ["1", "1"]})
    with patch.object(target, "AGGREGATE_BY_STOP", False):
        assert target._needs_aggregation(df) is False


def test_needs_aggregation_auto_no_duplicates_returns_false() -> None:
    """'auto' returns False when all STOP_IDs are unique."""
    df = pd.DataFrame({"STOP_ID": ["1257", "2169", "9839"]})
    with patch.object(target, "AGGREGATE_BY_STOP", "auto"):
        assert not target._needs_aggregation(df)


def test_needs_aggregation_auto_with_duplicates_returns_true() -> None:
    """'auto' returns True when duplicate STOP_IDs are present."""
    df = pd.DataFrame({"STOP_ID": ["1257", "1257", "9839"]})
    with patch.object(target, "AGGREGATE_BY_STOP", "auto"):
        assert target._needs_aggregation(df)


def test_needs_aggregation_fixture_has_no_duplicates() -> None:
    """The sample fixture has unique STOP_IDs, so 'auto' returns False."""
    df = pd.read_csv(FIXTURE_PATH, dtype=str)
    with patch.object(target, "AGGREGATE_BY_STOP", "auto"):
        assert not target._needs_aggregation(df)


# =============================================================================
# _aggregate_by_stop
# =============================================================================


def test_aggregate_by_stop_sums_ridership_for_duplicate_stops() -> None:
    """Ridership is summed across rows sharing the same STOP_ID."""
    df = _make_duplicate_stop_df()
    result = target._aggregate_by_stop(df)
    stop_1257 = result[result["STOP_ID"] == "1257"].iloc[0]
    assert stop_1257["XBOARDINGS"] == 13


def test_aggregate_by_stop_ors_amenities() -> None:
    """Amenity value is 'Y' if any row for that stop has 'Y'."""
    df = _make_duplicate_stop_df()
    result = target._aggregate_by_stop(df)
    stop_1257 = result[result["STOP_ID"] == "1257"].iloc[0]
    assert stop_1257["SHELTER"] == "Y"  # N + Y → Y
    assert stop_1257["BENCH"] == "N"  # N + N → N
    assert stop_1257["PAD"] == "Y"  # Y + N → Y


def test_aggregate_by_stop_unique_stop_passes_through() -> None:
    """Stops without duplicates are unchanged after aggregation."""
    df = _make_duplicate_stop_df()
    result = target._aggregate_by_stop(df)
    stop_2169 = result[result["STOP_ID"] == "2169"].iloc[0]
    assert stop_2169["XBOARDINGS"] == 12
    assert stop_2169["BENCH"] == "Y"


def test_aggregate_by_stop_one_row_per_stop_id() -> None:
    """Output contains exactly one row per unique STOP_ID."""
    df = _make_duplicate_stop_df()
    result = target._aggregate_by_stop(df)
    assert len(result) == 2


def test_aggregate_by_stop_unknown_when_no_record_is_known() -> None:
    """A stop whose rows are all UNKNOWN stays UNKNOWN; one N makes it N."""
    df = _make_duplicate_stop_df()
    df["TRASHCAN"] = ["UNKNOWN", "UNKNOWN", "UNKNOWN"]
    df["SHELTER"] = ["UNKNOWN", "N", "UNKNOWN"]
    result = target._aggregate_by_stop(df).set_index("STOP_ID")
    assert result.loc["1257", "TRASHCAN"] == target.UNKNOWN_VALUE
    assert result.loc["1257", "SHELTER"] == "N"


def test_aggregate_by_stop_sums_decimals_before_flagging() -> None:
    """12.8 + 12.8 boardings reach the 25-boarding shelter threshold."""
    df = pd.DataFrame(
        {"STOP_ID": ["1", "1"], "XBOARDINGS": ["12.8", "12.8"], "SHELTER": ["N", "N"]}
    )
    df = target._prepare_amenity_columns(df)
    df = target._convert_ridership(df)
    result, _ = target._compute_flags(target._aggregate_by_stop(df))
    assert result["XBOARDINGS"].iloc[0] == 25.6
    assert result["FLAG_SHELTER"].iloc[0]


# =============================================================================
# _compute_flags
# =============================================================================


def test_compute_flags_adds_all_flag_and_summary_columns() -> None:
    """FLAG_* columns and NEEDS_IMPROVEMENT are present after compute_flags."""
    df = _make_flaggable_df()
    result, flag_cols = target._compute_flags(df)
    assert set(flag_cols) == {"FLAG_SHELTER", "FLAG_BENCH", "FLAG_TRASHCAN", "FLAG_PAD"}
    for col in flag_cols:
        assert col in result.columns
    assert "NEEDS_IMPROVEMENT" in result.columns


def test_compute_flags_pad_threshold_is_one() -> None:
    """FLAG_PAD is False at 0 boardings and True at 1+ boardings (when no pad)."""
    df = _make_flaggable_df()
    result, _ = target._compute_flags(df)
    assert not result.loc[result["STOP_ID"] == "A", "FLAG_PAD"].iloc[0]  # 0 boardings
    assert result.loc[result["STOP_ID"] == "B", "FLAG_PAD"].iloc[0]  # 1 boarding


def test_compute_flags_bench_threshold_is_ten() -> None:
    """FLAG_BENCH is True at exactly 10 boardings and False below."""
    df = _make_flaggable_df()
    result, _ = target._compute_flags(df)
    assert not result.loc[result["STOP_ID"] == "B", "FLAG_BENCH"].iloc[0]  # 1 boarding
    assert result.loc[result["STOP_ID"] == "C", "FLAG_BENCH"].iloc[0]  # 10 boardings


def test_compute_flags_shelter_threshold_is_25() -> None:
    """FLAG_SHELTER is True at exactly 25 boardings and False below."""
    df = _make_flaggable_df()
    result, _ = target._compute_flags(df)
    assert not result.loc[result["STOP_ID"] == "C", "FLAG_SHELTER"].iloc[0]  # 10 boardings
    assert result.loc[result["STOP_ID"] == "D", "FLAG_SHELTER"].iloc[0]  # 25 boardings


def test_compute_flags_amenity_present_suppresses_flag() -> None:
    """A stop with all amenities marked 'Y' is never flagged, even at high ridership."""
    df = pd.DataFrame(
        {
            "STOP_ID": ["X"],
            "XBOARDINGS": [100],
            "SHELTER": ["Y"],
            "BENCH": ["Y"],
            "TRASHCAN": ["Y"],
            "PAD": ["Y"],
        }
    )
    result, _ = target._compute_flags(df)
    assert not result["NEEDS_IMPROVEMENT"].iloc[0]


def test_compute_flags_unknown_amenity_is_review_not_flag() -> None:
    """An UNKNOWN amenity at or above threshold is marked for review, not flagged."""
    df = _make_flaggable_df()
    df["SHELTER"] = ["N", "N", "N", target.UNKNOWN_VALUE, target.UNKNOWN_VALUE]
    result, _ = target._compute_flags(df)
    stop_d = result.set_index("STOP_ID").loc["D"]
    assert not stop_d["FLAG_SHELTER"]
    assert stop_d["REVIEW_SHELTER"]
    assert stop_d["NEEDS_REVIEW"]
    assert not result.set_index("STOP_ID").loc["C", "REVIEW_SHELTER"]  # below threshold


def test_compute_flags_needs_improvement_is_any_flag() -> None:
    """NEEDS_IMPROVEMENT is True iff at least one FLAG_* is True."""
    df = _make_flaggable_df()
    result, _ = target._compute_flags(df)
    assert not result.loc[result["STOP_ID"] == "A", "NEEDS_IMPROVEMENT"].iloc[0]
    assert result.loc[result["STOP_ID"] == "B", "NEEDS_IMPROVEMENT"].iloc[0]


# =============================================================================
# _is_placeholder_path
# =============================================================================


def test_is_placeholder_path_default_ridership_path() -> None:
    """The default RIDERSHIP_PATH placeholder is detected."""
    p = Path(r"Your\File\Path\To\STOP_USAGE_(BY_STOP_ID).xlsx")
    assert target._is_placeholder_path(p) is True


def test_is_placeholder_path_default_output_folder() -> None:
    """The default OUTPUT_FOLDER placeholder is detected."""
    p = Path(r"Your\Folder\Path\To\Output")
    assert target._is_placeholder_path(p) is True


def test_is_placeholder_path_real_path_returns_false() -> None:
    """A real, non-placeholder path is not flagged."""
    p = Path("/home/user/data/stops.xlsx")
    assert target._is_placeholder_path(p) is False


def test_is_placeholder_path_detection_is_case_insensitive() -> None:
    """Placeholder detection ignores case."""
    p = Path("YOUR/FILE/PATH/stops.xlsx")
    assert target._is_placeholder_path(p) is True


# =============================================================================
# _merge_ridership_and_amenities
# =============================================================================


def test_merge_joins_amenity_columns_onto_matching_stop_ids() -> None:
    """Amenity values from the amenity df are present on matched STOP_IDs."""
    rider = _make_ridership_merge_df()
    amen = _make_amenity_merge_df()
    result = target._merge_ridership_and_amenities(rider, amen)
    row = result[result["STOP_ID"] == "1257"].iloc[0]
    assert row["SHELTER"] == "Y"
    assert row["BENCH"] == "N"
    assert row["PAD"] == "Y"


def test_merge_unmatched_stop_gets_nan_amenities() -> None:
    """A STOP_ID absent from the amenity file receives NaN for amenity columns."""
    rider = _make_ridership_merge_df()
    amen = _make_amenity_merge_df()
    result = target._merge_ridership_and_amenities(rider, amen)
    row = result[result["STOP_ID"] == "9999"].iloc[0]
    assert pd.isna(row["SHELTER"])


def test_merge_drops_join_key_column() -> None:
    """The amenity join key (stop_code) is not retained in the output."""
    rider = _make_ridership_merge_df()
    amen = _make_amenity_merge_df()
    result = target._merge_ridership_and_amenities(rider, amen)
    assert "stop_code" not in result.columns


def test_merge_all_ridership_rows_retained() -> None:
    """All ridership rows are kept even without an amenity match (left join)."""
    rider = _make_ridership_merge_df()
    amen = _make_amenity_merge_df()
    result = target._merge_ridership_and_amenities(rider, amen)
    assert len(result) == 3


def test_merge_duplicate_amenity_keys_do_not_duplicate_ridership() -> None:
    """Two inventory records for one stop yield one ridership row, amenities OR-ed."""
    rider = pd.DataFrame({"STOP_ID": ["1257"], "XBOARDINGS": ["15"]})
    amen = pd.concat([_make_amenity_merge_df()] * 2, ignore_index=True)
    amen.loc[2, "BENCH"] = "Y"
    result = target._merge_ridership_and_amenities(rider, amen)
    assert len(result) == 1
    assert result["BENCH"].iloc[0] == "Y"


def test_merge_amenity_workbook_takes_precedence() -> None:
    """Where both sources have a value, the amenity workbook wins."""
    rider = _make_ridership_merge_df()
    rider["SHELTER"] = ["N", "Y", "Y"]
    amen = _make_amenity_merge_df()
    result = target._merge_ridership_and_amenities(rider, amen).set_index("STOP_ID")
    assert result.loc["1257", "SHELTER"] == "Y"
    assert result.loc["2169", "SHELTER"] == "N"
    assert result.loc["9999", "SHELTER"] == "Y"  # unmatched: ridership fallback


def test_merge_amenity_blank_falls_back_to_ridership() -> None:
    """A blank inventory cell does not overwrite the ridership value."""
    rider = _make_ridership_merge_df()
    rider["SHELTER"] = ["Y", "N", "N"]
    amen = _make_amenity_merge_df()
    amen["SHELTER"] = target._standardise_yn(pd.Series([None, "N"]))
    result = target._merge_ridership_and_amenities(rider, amen).set_index("STOP_ID")
    assert result.loc["1257", "SHELTER"] == "Y"


def test_merge_blank_ids_are_dropped_not_matched() -> None:
    """Blank IDs on either side are dropped instead of matching each other."""
    rider = pd.DataFrame({"STOP_ID": [None, " ", "1257"], "XBOARDINGS": ["10", "20", "4"]})
    amen = _make_amenity_merge_df()
    amen.loc[1, "stop_code"] = None
    result = target._merge_ridership_and_amenities(rider, amen)
    assert result["STOP_ID"].tolist() == ["1257"]


def test_merge_ids_with_trailing_decimal_match() -> None:
    """A stop ID exported as '1257.0' matches '1257'; leading zeros are kept."""
    rider = pd.DataFrame({"STOP_ID": ["1257", "0042"], "XBOARDINGS": ["4", "5"]})
    amen = _make_amenity_merge_df()
    amen["stop_code"] = ["1257.0", "0042"]
    result = target._merge_ridership_and_amenities(rider, amen).set_index("STOP_ID")
    assert result.loc["1257", "SHELTER"] == "Y"
    assert result.loc["0042", "BENCH"] == "Y"


def test_merge_logs_match_rates(caplog: pytest.LogCaptureFixture) -> None:
    """Unmatched stop counts are logged for both files."""
    rider = _make_ridership_merge_df()
    amen = _make_amenity_merge_df()
    with caplog.at_level(logging.INFO):
        target._merge_ridership_and_amenities(rider, amen)
    assert "Ridership stops without a match in the other file: 1 of 3 (33.3%)" in caplog.text
    assert "Amenity stops without a match in the other file: 0 of 2 (0.0%)" in caplog.text


def test_merge_amenity_workbook_missing_column() -> None:
    """An inventory without an amenity column keeps the ridership value."""
    rider = _make_ridership_merge_df()
    rider["PAD"] = ["Y", "Y", "Y"]
    amen = _make_amenity_merge_df().drop(columns=["PAD"])
    result = target._merge_ridership_and_amenities(rider, amen)
    assert (result["PAD"] == "Y").all()


def test_merge_join_field_same_as_stop_id_field() -> None:
    """Using STOP_ID as the amenity join field keeps the STOP_ID column."""
    rider = _make_ridership_merge_df()
    amen = _make_amenity_merge_df().rename(columns={"stop_code": "STOP_ID"})
    with patch.object(target, "AMENITY_JOIN_FIELD", "STOP_ID"):
        result = target._merge_ridership_and_amenities(rider, amen)
    assert result["STOP_ID"].tolist() == ["1257", "2169", "9999"]
    assert result.set_index("STOP_ID").loc["1257", "SHELTER"] == "Y"


# =============================================================================
# main
# =============================================================================


def test_main_single_workbook_uses_ridership_aliases(tmp_path: Path) -> None:
    """With AMENITIES_PATH=None, ridership amenity aliases are used; Raw Data is untouched."""
    rider = pd.DataFrame(
        {"STOP_ID": ["1", "1"], "XBOARDINGS": ["12.8", "12.8"], "bus_shelte": ["Y", "N"]}
    )
    rider_path = tmp_path / "rider.xlsx"
    rider.to_excel(rider_path, index=False)
    with patch.multiple(
        target,
        RIDERSHIP_PATH=rider_path,
        AMENITIES_PATH=None,
        OUTPUT_FOLDER=tmp_path,
        TXT_LOG_PATH=tmp_path / "log.txt",
    ):
        assert target.main() == 0
    sheets = pd.read_excel(tmp_path / "stops_needing_improvement.xlsx", sheet_name=None, dtype=str)
    pd.testing.assert_frame_equal(sheets["Raw Data"], rider)
    flags = sheets["All Flags"]
    assert flags["XBOARDINGS"].tolist() == ["25.6"]
    assert flags["SHELTER"].tolist() == ["Y"]
    assert flags["FLAG_SHELTER"].tolist() == ["False"]
    assert flags["REVIEW_BENCH"].tolist() == ["True"]  # no bench column → UNKNOWN
    assert sheets["Needs Review"]["STOP_ID"].tolist() == ["1"]


def test_read_table_csv_keeps_ids_as_strings(tmp_path: Path) -> None:
    """A CSV is read with every column as text, so leading zeros survive."""
    path = tmp_path / "rider.csv"
    path.write_text("STOP_ID,XBOARDINGS\n0042,5\n", encoding="utf-8")
    df = target._read_table(path, sheet="ignored for CSV")
    assert df["STOP_ID"].tolist() == ["0042"]
    assert df["XBOARDINGS"].tolist() == ["5"]


def test_main_accepts_csv_inputs(tmp_path: Path) -> None:
    """CSV ridership and amenity files run end to end like workbooks."""
    rider_path = tmp_path / "rider.csv"
    rider_path.write_text("STOP_ID,XBOARDINGS\n1257,30\n2169,4\n", encoding="utf-8")
    amen_path = tmp_path / "amenities.csv"
    amen_path.write_text(
        "stop_code,bus_shelte,bench,trash_can,pad\n1257,N,Y,Y,Y\n2169,Y,Y,Y,Y\n",
        encoding="utf-8",
    )
    with patch.multiple(
        target,
        RIDERSHIP_PATH=rider_path,
        AMENITIES_PATH=amen_path,
        OUTPUT_FOLDER=tmp_path,
        TXT_LOG_PATH=tmp_path / "log.txt",
    ):
        assert target.main() == 0
    sheets = pd.read_excel(tmp_path / "stops_needing_improvement.xlsx", sheet_name=None, dtype=str)
    assert sheets["Shelter"]["STOP_ID"].tolist() == ["1257"]
    assert sheets["Needs Review"].empty


# =============================================================================
# _write_txt_log
# =============================================================================


def test_write_txt_log_creates_file(tmp_path: Path) -> None:
    """The text log file is created at the specified path."""
    df = _make_flaggable_df()
    df, flag_cols = target._compute_flags(df)
    out = tmp_path / "log.txt"
    target._write_txt_log(df, flag_cols, out)
    assert out.exists()


def test_write_txt_log_contains_amenity_category_names(tmp_path: Path) -> None:
    """The log lists each amenity category."""
    df = _make_flaggable_df()
    df, flag_cols = target._compute_flags(df)
    out = tmp_path / "log.txt"
    target._write_txt_log(df, flag_cols, out)
    content = out.read_text(encoding="utf-8")
    for name in ["Shelter", "Bench", "TrashCan", "Pad"]:
        assert name in content


def test_write_txt_log_total_count_is_accurate(tmp_path: Path) -> None:
    """The reported total flagged stop count matches the DataFrame."""
    df = _make_flaggable_df()
    df, flag_cols = target._compute_flags(df)
    expected = int(df["NEEDS_IMPROVEMENT"].sum())
    out = tmp_path / "log.txt"
    target._write_txt_log(df, flag_cols, out)
    content = out.read_text(encoding="utf-8")
    assert f"Total flagged stops: {expected}" in content


def test_write_txt_log_review_count_is_accurate(tmp_path: Path) -> None:
    """Stops with an UNKNOWN amenity at or above threshold are counted for review."""
    df = _make_flaggable_df()
    df["BENCH"] = target.UNKNOWN_VALUE
    df, flag_cols = target._compute_flags(df)
    out = tmp_path / "log.txt"
    target._write_txt_log(df, flag_cols, out)
    content = out.read_text(encoding="utf-8")
    assert "Total stops needing review: 3" in content  # C, D, E reach the bench threshold


def test_write_txt_log_zero_flagged_when_all_amenities_present(tmp_path: Path) -> None:
    """When all stops have all amenities, the log reports zero flagged stops."""
    df = pd.DataFrame(
        {
            "STOP_ID": ["1", "2"],
            "XBOARDINGS": [100, 50],
            "SHELTER": ["Y", "Y"],
            "BENCH": ["Y", "Y"],
            "TRASHCAN": ["Y", "Y"],
            "PAD": ["Y", "Y"],
        }
    )
    df, flag_cols = target._compute_flags(df)
    out = tmp_path / "log.txt"
    target._write_txt_log(df, flag_cols, out)
    content = out.read_text(encoding="utf-8")
    assert "Total flagged stops: 0" in content


# =============================================================================
# Proposed GTFS stop_amenities.txt and stop improvement standards
# =============================================================================

AMENITY_FIXTURE = Path("tests/fixtures/stop_amenities")
BASIC_FEED = Path("tests/fixtures/gtfs_basic")
EXPECTED = pd.read_csv(AMENITY_FIXTURE / "expected_shelter.csv", dtype=str)


def _run_flagger(tmp_path: Path, **settings: object) -> tuple[int, dict[str, pd.DataFrame], str]:
    out = tmp_path / "out"
    options = {
        "RIDERSHIP_PATH": AMENITY_FIXTURE / "stop_usage.csv",
        "RIDERSHIP_METRIC": "average_weekday_boardings",
        "AMENITIES_PATH": AMENITY_FIXTURE / "stop_amenities.txt",
        "AMENITY_JOIN_FIELD": "stop_code",
        "GTFS_PATH": BASIC_FEED,
        "STANDARDS_PATH": AMENITY_FIXTURE / "stop_improvement_standards.txt",
        "OUTPUT_FOLDER": out,
        "TXT_LOG_PATH": out / "log.txt",
        **settings,
    }
    with patch.multiple(target, **options):
        code = target.main()
    if code != 0:
        return code, {}, ""
    sheets = pd.read_excel(out / "stops_needing_improvement.xlsx", sheet_name=None, dtype=str)
    return code, sheets, (out / "log.txt").read_text(encoding="utf-8")


def _standards(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "stop_improvement_standards.txt"
    path.write_text(body, encoding="utf-8")
    return path


def test_main_fixture_shelter_decisions_at_25(tmp_path: Path) -> None:
    code, sheets, log = _run_flagger(tmp_path)
    assert code == 0
    flags = sheets["All Flags"].set_index("STOP_ID")
    expected = EXPECTED.set_index("stop_code")
    assert flags["SHELTER_DECISION"].to_dict() == expected["decision_at_25"].to_dict()
    assert flags["SHELTER_STATUS"].to_dict() == expected["shelter_status"].to_dict()
    assert sheets["Shelter"]["STOP_ID"].tolist() == ["1002"]
    review = set(sheets["Needs Review"]["STOP_ID"])
    assert {"1004", "1005", "1006", "1010"} <= review
    usage = pd.read_csv(AMENITY_FIXTURE / "stop_usage.csv", dtype=str)
    boardings = flags["XBOARDINGS"].astype(float).to_dict()
    assert boardings == {k: float(v) for k, v in zip(usage["STOP_ID"], usage["XBOARDINGS"])}
    assert set(flags["PAD_DECISION"]) == {"not_evaluated"}
    assert not flags.filter(like="FLAG_PAD").astype(str).eq("True").any().any()
    assert "_missing_ridership" not in flags.columns
    assert "shelter_min_boardings = 25 (stop_improvement_standards.txt:3)" in log
    assert "SHELTER: 3 present, 3 absent, 1 nearby, 3 unknown, 0 conflicting of 10" in log
    assert "BENCH comes from GTFS seating" in log
    assert sheets["Inventory Issues"].empty
    assert sheets["Missing Ridership"].empty


def test_main_threshold_change_moves_decisions_not_counts(tmp_path: Path) -> None:
    at_25 = _run_flagger(tmp_path / "a")[1]["All Flags"].set_index("STOP_ID")
    standards = _standards(tmp_path, "shelter_min_boardings = 26\n")
    code, sheets, _ = _run_flagger(tmp_path / "b", STANDARDS_PATH=standards)
    assert code == 0
    at_26 = sheets["All Flags"].set_index("STOP_ID")
    changed = at_26.index[at_26["SHELTER_DECISION"].ne(at_25["SHELTER_DECISION"])].tolist()
    assert changed == ["1002", "1006"]
    assert at_26.loc["1002", "SHELTER_DECISION"] == "no_action"
    assert at_26.loc["1006", "SHELTER_DECISION"] == "no_action"
    assert sheets["Shelter"].empty
    status_cols = [c for c in at_26.columns if c.endswith(("_STATUS", "_RAW"))]
    pd.testing.assert_frame_equal(at_25[status_cols], at_26[status_cols])
    assert at_26["XBOARDINGS"].tolist() == at_25["XBOARDINGS"].tolist()


def test_main_stop_id_key_gives_same_decisions(tmp_path: Path) -> None:
    usage = pd.read_csv(AMENITY_FIXTURE / "stop_usage.csv", dtype=str)
    usage["STOP_ID"] = "S" + usage["STOP_ID"].str[-2:].astype(int).astype(str)
    rider = tmp_path / "usage_by_stop_id.csv"
    usage.to_csv(rider, index=False)
    code, sheets, _ = _run_flagger(tmp_path, RIDERSHIP_PATH=rider, AMENITY_JOIN_FIELD="stop_id")
    assert code == 0
    flags = sheets["All Flags"].set_index("STOP_ID")
    assert (
        flags["SHELTER_DECISION"].to_dict()
        == EXPECTED.set_index("stop_id")["decision_at_25"].to_dict()
    )


def test_main_reads_stop_amenities_from_the_feed(tmp_path: Path) -> None:
    feed = tmp_path / "feed"
    shutil.copytree(BASIC_FEED, feed)
    shutil.copy(AMENITY_FIXTURE / "stop_amenities.txt", feed)
    explicit = _run_flagger(tmp_path / "a")[1]["All Flags"]
    code, sheets, log = _run_flagger(tmp_path / "b", AMENITIES_PATH=None, GTFS_PATH=feed)
    assert code == 0
    pd.testing.assert_frame_equal(sheets["All Flags"], explicit)
    assert "stop_amenities.txt in GTFS feed" in log


@pytest.mark.parametrize("body", [None, "", "# only comments\n"])
def test_main_missing_or_empty_standards_keep_defaults(tmp_path: Path, body: str | None) -> None:
    path = tmp_path / "stop_improvement_standards.txt"
    if body is not None:
        path.write_text(body, encoding="utf-8")
    code, sheets, log = _run_flagger(tmp_path, STANDARDS_PATH=path)
    assert code == 0
    standards = sheets["Standards"].set_index("setting")
    assert standards.loc["shelter_min_boardings", "source"] == "script AMENITIES"
    assert standards.loc["shelter_min_boardings", "value"] == "25"
    assert sheets["Shelter"]["STOP_ID"].tolist() == ["1002"]
    assert ("(not found)" in log) == (body is None)


def test_main_partial_standards_override_only_their_keys(tmp_path: Path) -> None:
    path = _standards(tmp_path, "seating_min_boardings = 9\n")
    code, sheets, _ = _run_flagger(tmp_path, STANDARDS_PATH=path)
    assert code == 0
    standards = sheets["Standards"].set_index("setting")
    assert standards.loc["seating_min_boardings", "source"] == "stop_improvement_standards.txt:1"
    assert standards.loc["shelter_min_boardings", "source"] == "script AMENITIES"
    assert "1007" not in set(sheets["Bench"]["STOP_ID"])  # 8 boardings, seating absent


@pytest.mark.parametrize(
    "body",
    [
        "shelter_min_boardings = -5\n",
        "shelter_min_boardings = many\n",
        "shelter_min_boardings = inf\n",
        "shelter_min_boardings = 25\nshelter_min_boardings = 30\n",
        "pad_min_boardings = 1\n",
        "ridership_metric = monthly_boardings\n",
    ],
)
def test_main_invalid_standards_block_the_report(
    tmp_path: Path, body: str, caplog: pytest.LogCaptureFixture
) -> None:
    code, _, _ = _run_flagger(tmp_path, STANDARDS_PATH=_standards(tmp_path, body))
    assert code == 2
    assert "stop_improvement_standards.txt line" in caplog.text
    assert not (tmp_path / "out" / "stops_needing_improvement.xlsx").exists()


def test_main_ridership_metric_must_match_thresholds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, _, _ = _run_flagger(tmp_path, RIDERSHIP_METRIC="monthly_boardings")
    assert code == 2
    assert "monthly_boardings" in caplog.text
    code, _, _ = _run_flagger(tmp_path, RIDERSHIP_METRIC=None)
    assert code == 2


def test_main_long_inventory_needs_gtfs_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    code, _, _ = _run_flagger(tmp_path, GTFS_PATH=None)
    assert code == 2
    assert "Set GTFS_PATH" in caplog.text


def test_main_blank_ridership_is_never_eligible(tmp_path: Path) -> None:
    rider = tmp_path / "usage.csv"
    rider.write_text("STOP_ID,XBOARDINGS\n1002,\n1003,abc\n1009,0\n", encoding="utf-8")
    standards = _standards(tmp_path, "shelter_min_boardings = 0\n")
    code, sheets, log = _run_flagger(tmp_path, RIDERSHIP_PATH=rider, STANDARDS_PATH=standards)
    assert code == 0
    flags = sheets["All Flags"].set_index("STOP_ID")
    assert flags.loc["1002", "SHELTER_DECISION"] == "no_ridership"
    assert flags.loc["1003", "SHELTER_DECISION"] == "no_ridership"
    assert flags.loc["1009", "SHELTER_DECISION"] == "flag"
    missing = sheets["Missing Ridership"]["STOP_ID"].tolist()
    assert missing == ["1001", "1004", "1005", "1006", "1007", "1008"]  # 1010 has no record
    assert "without ridership" in log


def test_main_duplicate_ridership_rows_do_not_multiply(tmp_path: Path) -> None:
    rider = tmp_path / "usage.csv"
    rider.write_text("STOP_ID,XBOARDINGS\n1002,10\n1002,15\n1003,24\n", encoding="utf-8")
    code, sheets, _ = _run_flagger(tmp_path, RIDERSHIP_PATH=rider)
    assert code == 0
    flags = sheets["All Flags"].set_index("STOP_ID")
    assert len(flags) == 2
    assert float(flags.loc["1002", "XBOARDINGS"]) == 25.0
    assert flags.loc["1002", "SHELTER_DECISION"] == "flag"


def test_main_local_pad_data_is_evaluated(tmp_path: Path) -> None:
    usage = pd.read_csv(AMENITY_FIXTURE / "stop_usage.csv", dtype=str)
    usage["PAD"] = "N"
    rider = tmp_path / "usage.csv"
    usage.to_csv(rider, index=False)
    code, sheets, log = _run_flagger(tmp_path, RIDERSHIP_PATH=rider)
    assert code == 0
    flags = sheets["All Flags"].set_index("STOP_ID")
    assert flags.loc["1001", "PAD_DECISION"] == "flag"
    assert flags.loc["1009", "PAD_DECISION"] == "no_action"
    assert "Pad not evaluated" not in log


def test_main_lists_inventory_issues(tmp_path: Path) -> None:
    amenities = tmp_path / "stop_amenities.txt"
    amenities.write_text(
        "stop_id,amenity_type,amenity_status\nS2,shelter,5\nNOPE,shelter,1\n", encoding="utf-8"
    )
    code, sheets, _ = _run_flagger(tmp_path, AMENITIES_PATH=amenities)
    assert code == 0
    issues = sheets["Inventory Issues"]
    assert issues[["line", "issue"]].to_numpy().tolist() == [
        ["2", "invalid_status"],
        ["3", "orphan_stop_id"],
    ]
    assert sheets["All Flags"].set_index("STOP_ID").loc["1002", "SHELTER_DECISION"] == "review"


def test_main_legacy_inputs_get_only_the_standards_sheet(tmp_path: Path) -> None:
    rider = tmp_path / "rider.csv"
    rider.write_text("STOP_ID,XBOARDINGS\n1257,30\n2169,4\n", encoding="utf-8")
    amen = tmp_path / "amenities.csv"
    amen.write_text("stop_code,bus_shelte,bench,trash_can,pad\n1257,N,Y,Y,Y\n", encoding="utf-8")
    with patch.multiple(
        target,
        RIDERSHIP_PATH=rider,
        AMENITIES_PATH=amen,
        OUTPUT_FOLDER=tmp_path,
        TXT_LOG_PATH=tmp_path / "log.txt",
    ):
        assert target.main() == 0
    sheets = pd.read_excel(tmp_path / "stops_needing_improvement.xlsx", sheet_name=None, dtype=str)
    assert list(sheets) == [
        "Raw Data",
        "All Flags",
        "Shelter",
        "Bench",
        "TrashCan",
        "Pad",
        "Needs Review",
        "Standards",
    ]
    flags = sheets["All Flags"]
    assert not [c for c in flags.columns if c.endswith(("_DECISION", "_STATUS"))]
    assert "_missing_ridership" not in flags.columns
    assert flags.columns.tolist()[:2] == ["STOP_ID", "XBOARDINGS"]


def test_main_station_child_conflict_goes_to_review_not_flag(tmp_path: Path) -> None:
    feed = tmp_path / "feed"
    shutil.copytree(BASIC_FEED, feed)
    stops = pd.read_csv(feed / "stops.txt", dtype=str)
    stops["location_type"] = "0"
    stops["parent_station"] = ""
    stops.loc[stops["stop_id"].isin(["S1", "S2"]), "parent_station"] = "ST"
    station = {"stop_id": "ST", "stop_name": "Main St Station", "location_type": "1"}
    pd.concat([stops, pd.DataFrame([station])], ignore_index=True).to_csv(
        feed / "stops.txt", index=False
    )
    amenities = tmp_path / "stop_amenities.txt"
    amenities.write_text(
        "stop_id,amenity_type,amenity_status\nST,shelter,1\nS1,shelter,0\nS2,shelter,2\n",
        encoding="utf-8",
    )
    code, sheets, log = _run_flagger(tmp_path, AMENITIES_PATH=amenities, GTFS_PATH=feed)
    assert code == 0
    flags = sheets["All Flags"].set_index("STOP_ID")
    # 1002 (S2) has 25 boardings and its own record says absent, but its station says
    # present: it is reviewed, never flagged.
    assert flags.loc["1002", "SHELTER_STATUS"] == "conflicting"
    assert flags.loc["1002", "SHELTER"] == "UNKNOWN"
    assert flags.loc["1002", "SHELTER_DECISION"] == "review"
    assert flags.loc["1002", "FLAG_SHELTER"] == "False"
    assert "1002" in set(sheets["Needs Review"]["STOP_ID"])
    assert "1002" not in set(sheets["Shelter"]["STOP_ID"])
    # 1001 (S1) supplied unknown, so the station's present is used.
    assert flags.loc["1001", "SHELTER_STATUS"] == "present"
    assert flags.loc["1001", "SHELTER_DECISION"] == "no_action"
    issues = sheets["Inventory Issues"]
    assert set(zip(issues["stop_id"], issues["issue"])) == {
        ("S2", "station_child_conflict"),
        ("S1", "child_unknown_station_used"),
    }
    assert "1 conflicting of 10" in log


def test_main_unknown_amenity_type_is_listed_and_kept(tmp_path: Path) -> None:
    amenities = tmp_path / "stop_amenities.txt"
    amenities.write_text(
        "stop_id,amenity_type,amenity_status\nS2,sheltrs,2\nS2,shelter,1\n", encoding="utf-8"
    )
    code, sheets, _ = _run_flagger(tmp_path, AMENITIES_PATH=amenities)
    assert code == 0
    issues = sheets["Inventory Issues"]
    assert issues[["line", "issue"]].to_numpy().tolist() == [["2", "unknown_amenity_type"]]
    assert "closest listed type is 'shelter'" in issues["detail"].iloc[0]
    flags = sheets["All Flags"].set_index("STOP_ID")
    assert flags.loc["1002", "SHELTRS_STATUS"] == "absent"
    assert flags.loc["1002", "SHELTER_DECISION"] == "no_action"
