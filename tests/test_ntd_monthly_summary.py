"""Tests for scripts/ridership_tools/ntd_monthly_summary.py."""

from __future__ import annotations

import ast
import logging
import re
import shutil
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

import scripts.ridership_tools.ntd_monthly_summary as mod

FIXTURE_CSV = Path("tests/fixtures/avl_apc_exports/ridership_by_route_and_stop.csv")
EXAMPLE_CONFIG = Path("tests/fixtures/ntd/ntd_monthly_config_example.txt")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fixture_df() -> pd.DataFrame:
    return pd.read_csv(FIXTURE_CSV)


@pytest.fixture
def config() -> mod.AppConfig:
    """The example configuration fixture."""
    return mod.load_config(EXAMPLE_CONFIG)


def _with_periods(config: mod.AppConfig, periods: list[str], **overrides: object) -> mod.AppConfig:
    """Return *config* covering *periods* (in chronological order) plus *overrides*."""
    specs = {period: mod.PeriodSpec(f"{period}.xlsx", "Sheet1") for period in periods}
    return replace(config, periods=specs, **overrides)


@pytest.fixture
def minimal_ntd_df() -> pd.DataFrame:
    """One month of NTD rows for two routes across three service periods."""
    return pd.DataFrame(
        {
            "ROUTE_NAME": ["101", "101", "101", "202", "202", "202"],
            "SERVICE_PERIOD": [
                "Weekday",
                "Saturday",
                "Sunday",
                "Weekday",
                "Saturday",
                "Sunday",
            ],
            "MTH_BOARD": [6278.0, 575.0, 556.0, 3801.0, 348.0, 337.0],
            "MTH_REV_HOURS": [803.0, 109.5, 127.7, 682.0, 93.0, 108.5],
            "MTH_PASS_MILES": [24484.0, 2242.0, 2168.0, 15964.0, 1462.0, 1415.0],
            "ASCH_TRIPS": [72.0, 50.0, 43.0, 58.0, 41.0, 35.0],
            "DAYS": [22.0, 4.0, 5.0, 22.0, 4.0, 5.0],
            "REV_MILES": [520.0, 374.4, 338.0, 410.0, 295.2, 266.5],
            "service_type": ["local"] * 6,
            "period": ["Jul-2024"] * 6,
        }
    )


# ---------------------------------------------------------------------------
# safe_float
# ---------------------------------------------------------------------------


def test_safe_float_plain_number() -> None:
    assert mod.safe_float("1234") == pytest.approx(1234.0)


def test_safe_float_comma_formatted() -> None:
    assert mod.safe_float("1,234.56") == pytest.approx(1234.56)


def test_safe_float_blank_string() -> None:
    assert mod.safe_float("") is None


def test_safe_float_nan() -> None:
    assert mod.safe_float(float("nan")) is None


def test_safe_float_non_numeric_string() -> None:
    assert mod.safe_float("N/A") is None


def test_safe_float_actual_float() -> None:
    assert mod.safe_float(42.5) == pytest.approx(42.5)


# ---------------------------------------------------------------------------
# safe_div
# ---------------------------------------------------------------------------


def test_safe_div_normal_division() -> None:
    assert mod.safe_div(10, 4) == pytest.approx(2.5)


def test_safe_div_zero_denominator_returns_none() -> None:
    assert mod.safe_div(10, 0) is None


def test_safe_div_precision_param() -> None:
    assert mod.safe_div(1, 3, precision=2) == pytest.approx(0.33)


def test_safe_div_none_inputs_returns_none() -> None:
    assert mod.safe_div(None, 5) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# normalise_columns
# ---------------------------------------------------------------------------


def test_normalise_columns_uppercases_and_underscores() -> None:
    df = pd.DataFrame({"Route Name": [1], "service period": [2]})
    result = mod.normalise_columns(df)
    assert list(result.columns) == ["ROUTE_NAME", "SERVICE_PERIOD"]


def test_normalise_columns_strips_leading_trailing_whitespace() -> None:
    df = pd.DataFrame({"  mth board  ": [5]})
    result = mod.normalise_columns(df)
    assert "MTH_BOARD" in result.columns


def test_normalise_columns_does_not_mutate_original() -> None:
    df = pd.DataFrame({"route name": [1]})
    mod.normalise_columns(df)
    assert "route name" in df.columns


def test_normalise_columns_on_fixture(fixture_df: pd.DataFrame) -> None:
    """Fixture column names already uppercase; renaming one exercises the logic."""
    renamed = fixture_df.rename(columns={"TIME_PERIOD": "time period", "ROUTE_NAME": "route name"})
    result = mod.normalise_columns(renamed)
    assert "TIME_PERIOD" in result.columns
    assert "ROUTE_NAME" in result.columns


# ---------------------------------------------------------------------------
# classify_route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "route,expected",
    [
        ("101", "local"),
        ("202", "local"),
        ("303", "express"),
        ("404", "express"),
        ("505", "circulator"),
        ("606", "circulator"),
        ("707", "feeder"),
        ("808", "feeder"),
        ("999", "unknown"),
    ],
)
def test_classify_route(route: str, expected: str, config: mod.AppConfig) -> None:
    assert mod.classify_route(route, config) == expected


def test_classify_route_fixture_routes_all_unknown(
    fixture_df: pd.DataFrame, config: mod.AppConfig
) -> None:
    """No route in the stop-level fixture is in [service_types]."""
    for route in fixture_df["ROUTE_NAME"].unique():
        assert mod.classify_route(str(route), config) == "unknown"


# ---------------------------------------------------------------------------
# classify_corridor
# ---------------------------------------------------------------------------


def test_classify_corridor_known_route(config: mod.AppConfig) -> None:
    result = mod.classify_corridor("101", config)
    assert "route_one_corridor" in result


def test_classify_corridor_multi_match(config: mod.AppConfig) -> None:
    corridors = {"i_2_corridor": ["303", "404"], "downtown": ["101", "303"]}
    result = mod.classify_corridor("303", replace(config, corridors=corridors))
    assert result == ["i_2_corridor", "downtown"]


def test_classify_corridor_unknown_route_returns_other(config: mod.AppConfig) -> None:
    assert mod.classify_corridor("999", config) == ["other"]


def test_classify_corridor_fixture_routes_all_other(
    fixture_df: pd.DataFrame, config: mod.AppConfig
) -> None:
    for route in fixture_df["ROUTE_NAME"].unique():
        assert mod.classify_corridor(str(route), config) == ["other"]


# ---------------------------------------------------------------------------
# _is_excluded
# ---------------------------------------------------------------------------


def test_is_excluded_no_exclusions(config: mod.AppConfig) -> None:
    assert mod._is_excluded("Jul-2024", "101", replace(config, exclude_data={})) is False


def test_is_excluded_wildcard_excludes_any_route(config: mod.AppConfig) -> None:
    cfg = replace(config, exclude_data={"Jul-2024": "*"})
    assert mod._is_excluded("Jul-2024", "101", cfg) is True


def test_is_excluded_specific_route_in_list(config: mod.AppConfig) -> None:
    cfg = replace(config, exclude_data={"Jul-2024": ["101", "202"]})
    assert mod._is_excluded("Jul-2024", "101", cfg) is True
    assert mod._is_excluded("Jul-2024", "303", cfg) is False


def test_is_excluded_different_period_not_excluded(config: mod.AppConfig) -> None:
    cfg = replace(config, exclude_data={"Jul-2024": "*"})
    assert mod._is_excluded("Aug-2024", "101", cfg) is False


# ---------------------------------------------------------------------------
# slice_for_window
# ---------------------------------------------------------------------------


def test_slice_for_window_returns_rows_inside_window() -> None:
    df = pd.DataFrame({"period": ["Jun-2024", "Jul-2024", "Aug-2024", "Jul-2025"]})
    window = mod.TimeWindow("FY25", datetime(2024, 7, 1), datetime(2025, 6, 30))
    result = mod.slice_for_window(df, window)
    assert set(result["period"]) == {"Jul-2024", "Aug-2024"}


def test_slice_for_window_inclusive_boundaries() -> None:
    df = pd.DataFrame({"period": ["Jul-2024", "Jun-2025"]})
    window = mod.TimeWindow("FY25", datetime(2024, 7, 1), datetime(2025, 6, 30))
    result = mod.slice_for_window(df, window)
    assert set(result["period"]) == {"Jul-2024", "Jun-2025"}


def test_slice_for_window_empty_df_returns_empty() -> None:
    df = pd.DataFrame({"period": pd.Series([], dtype=str)})
    window = mod.TimeWindow("FY25", datetime(2024, 7, 1), datetime(2025, 6, 30))
    result = mod.slice_for_window(df, window)
    assert result.empty


def test_slice_for_window_no_match_returns_empty() -> None:
    df = pd.DataFrame({"period": ["Jan-2020", "Feb-2020"]})
    window = mod.TimeWindow("FY25", datetime(2024, 7, 1), datetime(2025, 6, 30))
    result = mod.slice_for_window(df, window)
    assert result.empty


# ---------------------------------------------------------------------------
# Data-quality flags (rules copied from ntd_monthly_trends_export.py)
# ---------------------------------------------------------------------------

TRENDS_EXPORT_SOURCE = Path(mod.__file__).with_name("ntd_monthly_trends_export.py")


def _function_without_docstring(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    if ast.get_docstring(func) is not None:
        func.body = func.body[1:]
    return ast.dump(func, include_attributes=False)


@pytest.mark.parametrize("name", ["aggregate_entries", "entry_flags", "find_reporting_gaps"])
def test_flag_rules_match_trends_exporter(name: str) -> None:
    """The copied rules must stay identical so both scripts flag the same entries."""
    assert _function_without_docstring(Path(mod.__file__), name) == _function_without_docstring(
        TRENDS_EXPORT_SOURCE, name
    )


def _entry_rows(*rows: tuple[str, str, str, float | None, float | None]) -> pd.DataFrame:
    return pd.DataFrame(
        list(rows), columns=["ROUTE_NAME", "period", "SERVICE_PERIOD", "MTH_BOARD", "DAYS"]
    ).astype({"MTH_BOARD": float, "DAYS": float})


def _flag_set(flags: pd.DataFrame) -> set[tuple[str, str, str, str]]:
    return set(zip(flags["route"], flags["period"], flags["service_period"], flags["flag"]))


def test_flag_entries_flags_blank_zero_and_negative_entries() -> None:
    data = _entry_rows(
        ("101", "Jul-2024", "Weekday", 2200.0, 22.0),
        ("101", "Jul-2024", "Sunday", 0.0, 0.0),
        ("202", "Jul-2024", "Weekday", 0.0, 22.0),
        ("202", "Aug-2024", "Weekday", None, 22.0),
        ("303", "Aug-2024", "Saturday", -10.0, 4.0),
    )
    flags = mod.flag_entries(data)
    assert list(flags.columns) == mod.FLAG_COLUMNS
    assert _flag_set(flags) == {
        ("101", "Jul-2024", "Sunday", "zero_days"),
        ("202", "Jul-2024", "Weekday", "zero_ridership_nonzero_days"),
        ("202", "Aug-2024", "Weekday", "incomplete_entry"),
        ("303", "Aug-2024", "Saturday", "negative_boardings"),
    }


def test_flag_entries_sums_an_entrys_rows_before_checking() -> None:
    """A zero row beside a nonzero row passes; a blank row flags its whole entry."""
    data = _entry_rows(
        ("101", "Jul-2024", "Weekday", 1000.0, 10.0),
        ("101", "Jul-2024", "Weekday", 0.0, 12.0),
        ("202", "Jul-2024", "Weekday", 1000.0, 10.0),
        ("202", "Jul-2024", "Weekday", None, 12.0),
    )
    flags = mod.flag_entries(data)
    assert flags[["route", "flag", "mth_board", "days"]].to_dict("records") == [
        {"route": "202", "flag": "incomplete_entry", "mth_board": 1000.0, "days": 22.0}
    ]


def test_flag_entries_empty_input() -> None:
    flags = mod.flag_entries(_entry_rows())
    assert flags.empty
    assert list(flags.columns) == mod.FLAG_COLUMNS


def test_mark_flagged_rows_marks_every_row_of_a_flagged_entry() -> None:
    data = _entry_rows(
        ("101", "Jul-2024", "Weekday", 1000.0, 10.0),
        ("101", "Jul-2024", "Weekday", None, 12.0),
        ("202", "Jul-2024", "Weekday", None, 0.0),
        ("303", "Jul-2024", "Weekday", 500.0, 22.0),
    )
    marked = mod.mark_flagged_rows(data, mod.flag_entries(data))
    assert marked[mod.DATA_FLAGS_COLUMN].tolist() == [
        "incomplete_entry",
        "incomplete_entry",
        "incomplete_entry, zero_days",
        "",
    ]
    pd.testing.assert_frame_equal(marked.drop(columns=mod.DATA_FLAGS_COLUMN), data)


def test_mark_flagged_rows_without_flags_adds_blank_column() -> None:
    data = _entry_rows(("101", "Jul-2024", "Weekday", 1000.0, 10.0))
    marked = mod.mark_flagged_rows(data, mod.flag_entries(data))
    assert marked[mod.DATA_FLAGS_COLUMN].tolist() == [""]


def test_flag_entries_flags_months_missing_between_reported_months() -> None:
    data = _entry_rows(
        # 101 skips Aug for Weekday and Sunday, and reports Saturday only in Jul.
        ("101", "Jul-2024", "Weekday", 2200.0, 22.0),
        ("101", "Jul-2024", "Saturday", 400.0, 4.0),
        ("101", "Jul-2024", "Sunday", 500.0, 5.0),
        ("101", "Sep-2024", "Weekday", 2100.0, 21.0),
        ("101", "Sep-2024", "Sunday", 400.0, 4.0),
        # 202 starts in Aug and 303 ends in Aug: neither is missing.
        ("202", "Aug-2024", "Weekday", 2200.0, 22.0),
        ("202", "Sep-2024", "Weekday", 2100.0, 21.0),
        ("303", "Jul-2024", "Weekday", 2200.0, 22.0),
        ("303", "Aug-2024", "Weekday", 2200.0, 22.0),
        # A flagged entry still counts as reported.
        ("404", "Jul-2024", "Weekday", 2200.0, 22.0),
        ("404", "Aug-2024", "Weekday", 0.0, 22.0),
        ("404", "Sep-2024", "Weekday", 2100.0, 21.0),
    )
    flags = mod.flag_entries(data)
    assert flags[["route", "period", "service_period", "flag"]].to_records(
        index=False
    ).tolist() == [
        ("101", "Aug-2024", "Sunday", mod.MISSING_FLAG),
        ("101", "Aug-2024", "Weekday", mod.MISSING_FLAG),
        ("404", "Aug-2024", "Weekday", "zero_ridership_nonzero_days"),
    ]
    assert flags.loc[flags["flag"] == mod.MISSING_FLAG, ["mth_board", "days"]].isna().all().all()
    # Nothing in the data matches a missing entry, so no row gains a flag from it.
    marked = mod.mark_flagged_rows(data, flags)
    assert (marked[mod.DATA_FLAGS_COLUMN] != "").sum() == 1


def test_count_flagged_entries_skips_no_service_and_other_periods() -> None:
    flags = mod.flag_entries(
        _entry_rows(
            ("101", "Jul-2024", "Sunday", 0.0, 0.0),
            ("202", "Jul-2024", "Weekday", 0.0, 22.0),
            ("202", "Aug-2024", "Weekday", None, None),
            ("303", "Jul-2024", "Weekday", 2200.0, 22.0),
            ("303", "Sep-2024", "Weekday", 2100.0, 21.0),
        )
    )
    assert mod.count_flagged_entries(flags, ["Jul-2024"]) == (1, 0)
    assert mod.count_flagged_entries(flags, ["Jul-2024", "Aug-2024"]) == (2, 1)
    assert mod.count_flagged_entries(flags.iloc[0:0], ["Jul-2024"]) == (0, 0)


def test_log_flags_warns_per_flag_and_counts_no_service(
    caplog: pytest.LogCaptureFixture,
) -> None:
    data = _entry_rows(
        ("101", "Jul-2024", "Sunday", 0.0, 0.0),
        *[(str(route), "Jul-2024", "Weekday", 0.0, 22.0) for route in range(200, 212)],
    )
    with caplog.at_level(logging.INFO):
        mod.log_flags(mod.flag_entries(data))
    assert "No-service entries (zero DAYS, no boardings) left out of the summaries: 1." in (
        caplog.text
    )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings[0].startswith(
        "zero_ridership_nonzero_days entries left out of the summaries: 12 (200 Jul-2024 Weekday;"
    )
    assert warnings[0].endswith("; and 2 more).")
    assert "101" not in warnings[0]
    assert mod.FLAGS_FILENAME in warnings[-1]


def test_log_flags_describes_missing_entries(caplog: pytest.LogCaptureFixture) -> None:
    data = _entry_rows(
        ("101", "Jul-2024", "Weekday", 2200.0, 22.0),
        ("101", "Sep-2024", "Weekday", 2100.0, 21.0),
        ("202", "Aug-2024", "Weekday", 2200.0, 22.0),
    )
    with caplog.at_level(logging.WARNING):
        mod.log_flags(mod.flag_entries(data))
    assert (
        "missing_service_period entries absent between months the route reported: 1 "
        "(101 Aug-2024 Weekday)."
    ) in caplog.text


def test_duplicate_rows_report_original_excel_positions(
    tmp_path: Path, config: mod.AppConfig, minimal_ntd_df: pd.DataFrame
) -> None:
    rows = minimal_ntd_df.iloc[[0, 1, 2, 0]].copy()
    rows["DAYS"] = 3  # The duplicate alone should stop the run, below the day limit.
    rows.iloc[1] = None
    rows.to_excel(tmp_path / "Jul-2024.xlsx", index=False)
    with pytest.raises(ValueError, match=r"'Jul-2024.xlsx', sheet 'Sheet1'.*Excel rows 2, 5"):
        mod.read_excel_data(_with_periods(config, ["Jul-2024"], data_root=tmp_path))


def test_service_days_use_configured_month_and_normalized_route(
    tmp_path: Path, config: mod.AppConfig, minimal_ntd_df: pd.DataFrame
) -> None:
    rows = minimal_ntd_df.iloc[:3].copy()
    rows["ROUTE_NAME"] = ["R 7", "r7", "R7"]
    rows["DAYS"] = [21, 4, 4]
    for period in ("Feb-2024", "Feb-2025"):
        rows.to_excel(tmp_path / f"{period}.xlsx", index=False)
    leap = mod.read_excel_data(_with_periods(config, ["Feb-2024"], data_root=tmp_path))
    assert leap["Feb-2024"]["DAYS"].sum() == 29
    with pytest.raises(ValueError, match=r"28 calendar days in Feb-2025.*R7 \(29 days\)"):
        mod.read_excel_data(_with_periods(config, ["Feb-2025"], data_root=tmp_path))


@pytest.mark.parametrize("hidden", [False, True])
def test_rejects_extra_sheet_even_when_configured_sheet_exists(
    tmp_path: Path, config: mod.AppConfig, minimal_ntd_df: pd.DataFrame, hidden: bool
) -> None:
    with pd.ExcelWriter(tmp_path / "Jul-2024.xlsx", engine="openpyxl") as writer:
        minimal_ntd_df.to_excel(writer, sheet_name="Sheet1", index=False)
        minimal_ntd_df.to_excel(writer, sheet_name="Other", index=False)
        if hidden:
            writer.sheets["Other"].sheet_state = "hidden"
    with pytest.raises(ValueError, match=r"Jul-2024.xlsx.*2 worksheets.*single-sheet"):
        mod.read_excel_data(_with_periods(config, ["Jul-2024"], data_root=tmp_path))
    with patch.object(mod, "DATA_ROOT", tmp_path), pytest.raises(ValueError, match="2 worksheets"):
        mod.read_excel_data(mod.load_config())


def test_only_sheet_must_match_config(
    tmp_path: Path, config: mod.AppConfig, minimal_ntd_df: pd.DataFrame
) -> None:
    minimal_ntd_df.to_excel(tmp_path / "Jul-2024.xlsx", sheet_name="Detail", index=False)
    with pytest.raises(ValueError, match=r"Sheet1.*only worksheet is 'Detail'.*\[periods\]"):
        mod.read_excel_data(_with_periods(config, ["Jul-2024"], data_root=tmp_path))


def test_warns_for_unrecognized_service_periods_and_rejects_empty_month(
    tmp_path: Path,
    config: mod.AppConfig,
    minimal_ntd_df: pd.DataFrame,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _with_periods(config, ["Jul-2024"], data_root=tmp_path)
    path = tmp_path / "Jul-2024.xlsx"
    rows = minimal_ntd_df.iloc[:3].copy()
    rows["SERVICE_PERIOD"] = ["Weekday", "Special", None]
    rows.to_excel(path, index=False)
    with caplog.at_level(logging.WARNING):
        data = mod.read_excel_data(config)
    assert data["Jul-2024"]["SERVICE_PERIOD"].tolist() == ["Weekday"]
    assert "Jul-2024.xlsx" in caplog.text
    assert "skipped 2 rows" in caplog.text
    assert "3 ('Special'), 4 (" in caplog.text
    assert "Weekday, Saturday or Sunday" in caplog.text

    rows.iloc[1:].to_excel(path, index=False)
    with pytest.raises(ValueError, match="no detail rows"):
        mod.read_excel_data(config)


def test_single_sheet_keeps_distinct_schedules_and_weights_by_days(
    tmp_path: Path, config: mod.AppConfig, minimal_ntd_df: pd.DataFrame
) -> None:
    rows = minimal_ntd_df.iloc[[0, 0, 0]].copy()
    rows["SCHEDULE_NAME"] = ["First", "Second", "Third"]
    rows["DAYS"] = [5, 5, 10]
    rows["MTH_BOARD"] = [50, 50, 300]
    rows.to_excel(tmp_path / "Jul-2024.xlsx", sheet_name="Sheet1", index=False)
    data = mod.read_excel_data(_with_periods(config, ["Jul-2024"], data_root=tmp_path))
    assert len(data["Jul-2024"]) == 3
    detail = mod.calculate_derived_columns(data["Jul-2024"].assign(service_type="local"))
    summary = mod.route_level_summary(detail)
    assert summary["DAILY_AVG"].iloc[0] == pytest.approx(400 / 20)


def test_read_excel_data_keeps_blank_and_zero_boardings(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    pd.DataFrame(
        {
            "ROUTE_NAME": [101, 202, 303, None],
            "SERVICE_PERIOD": ["Weekday", "Weekday", "Weekday", "Weekday"],
            "MTH_BOARD": [2200, 0, None, 50],
            "MTH_REV_HOURS": [100.0] * 4,
            "MTH_PASS_MILES": [1000.0] * 4,
            "ASCH_TRIPS": [50] * 4,
            "DAYS": [22] * 4,
            "REV_MILES": [400.0] * 4,
        }
    ).to_excel(tmp_path / "Jul-2024.xlsx", sheet_name="Sheet1", index=False)
    data = mod.read_excel_data(_with_periods(config, ["Jul-2024"], data_root=tmp_path))
    jul = data["Jul-2024"]
    # Blank and zero boardings stay for flag_entries; a row with no route is dropped.
    assert jul["ROUTE_NAME"].tolist() == ["101", "202", "303"]
    assert jul["MTH_BOARD"].tolist()[:2] == [2200.0, 0.0]
    assert pd.isna(jul["MTH_BOARD"].iloc[2])


# ---------------------------------------------------------------------------
# calculate_derived_columns
# ---------------------------------------------------------------------------


@pytest.fixture
def single_row_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ASCH_TRIPS": [72.0],
            "DAYS": [22.0],
            "MTH_BOARD": [6278.0],
            "MTH_REV_HOURS": [803.0],
            "REV_MILES": [520.0],
        }
    )


def test_calculate_derived_columns_total_trips(single_row_df: pd.DataFrame) -> None:
    result = mod.calculate_derived_columns(single_row_df)
    assert result["TOTAL_TRIPS"].iloc[0] == pytest.approx(72 * 22, rel=1e-3)


def test_calculate_derived_columns_boards_per_hour(single_row_df: pd.DataFrame) -> None:
    result = mod.calculate_derived_columns(single_row_df)
    assert result["BOARDS_PER_HOUR"].iloc[0] == pytest.approx(round(6278 / 803, 1))


def test_calculate_derived_columns_rev_miles(single_row_df: pd.DataFrame) -> None:
    result = mod.calculate_derived_columns(single_row_df)
    assert result["MTH_REV_MILES"].iloc[0] == pytest.approx(520 * 22, rel=1e-3)


def test_calculate_derived_columns_passengers_per_trip(single_row_df: pd.DataFrame) -> None:
    result = mod.calculate_derived_columns(single_row_df)
    expected_trips = 72 * 22
    assert result["PASSENGERS_PER_TRIP"].iloc[0] == pytest.approx(round(6278 / expected_trips, 1))


def test_calculate_derived_columns_does_not_mutate_original(
    single_row_df: pd.DataFrame,
) -> None:
    original_cols = set(single_row_df.columns)
    mod.calculate_derived_columns(single_row_df)
    assert set(single_row_df.columns) == original_cols


def test_calculate_derived_columns_zero_hours_gives_nan() -> None:
    df = pd.DataFrame(
        {
            "ASCH_TRIPS": [72.0],
            "DAYS": [22.0],
            "MTH_BOARD": [6278.0],
            "MTH_REV_HOURS": [0.0],
            "REV_MILES": [520.0],
        }
    )
    result = mod.calculate_derived_columns(df)
    assert pd.isna(result["BOARDS_PER_HOUR"].iloc[0])


# ---------------------------------------------------------------------------
# aggregate_by_service_type
# ---------------------------------------------------------------------------


def _service_type_df(**kwargs: list[float]) -> pd.DataFrame:
    base = {
        "service_type": ["local", "express"],
        "MTH_BOARD": [1000.0, 500.0],
        "MTH_REV_HOURS": [100.0, 50.0],
        "MTH_PASS_MILES": [5000.0, 2500.0],
        "MTH_REV_MILES": [400.0, 200.0],
        "TOTAL_TRIPS": [200.0, 100.0],
    }
    base.update(kwargs)  # type: ignore[arg-type]
    return pd.DataFrame(base)


def test_aggregate_by_service_type_appends_total_row() -> None:
    result = mod.aggregate_by_service_type(_service_type_df())
    assert "TOTAL" in result["service_type"].to_numpy()


def test_aggregate_by_service_type_sums_board_correctly() -> None:
    result = mod.aggregate_by_service_type(_service_type_df())
    total_row = result[result["service_type"] == "TOTAL"]
    assert total_row["MTH_BOARD"].iloc[0] == pytest.approx(1500.0)


def test_aggregate_by_service_type_boards_per_hour_total() -> None:
    df = pd.DataFrame(
        {
            "service_type": ["local"],
            "MTH_BOARD": [1000.0],
            "MTH_REV_HOURS": [100.0],
            "MTH_PASS_MILES": [5000.0],
            "MTH_REV_MILES": [400.0],
            "TOTAL_TRIPS": [200.0],
        }
    )
    result = mod.aggregate_by_service_type(df)
    total_row = result[result["service_type"] == "TOTAL"]
    assert total_row["BOARDS_PER_HOUR"].iloc[0] == pytest.approx(10.0)


def test_aggregate_by_service_type_row_count() -> None:
    result = mod.aggregate_by_service_type(_service_type_df())
    # 2 service types + TOTAL row
    assert len(result) == 3


# ---------------------------------------------------------------------------
# route_level_summary
# ---------------------------------------------------------------------------


def test_route_level_summary_aggregates_by_route(minimal_ntd_df: pd.DataFrame) -> None:
    minimal_ntd_df = minimal_ntd_df.copy()
    minimal_ntd_df["TOTAL_TRIPS"] = minimal_ntd_df["ASCH_TRIPS"] * minimal_ntd_df["DAYS"]
    minimal_ntd_df["MTH_REV_MILES"] = minimal_ntd_df["REV_MILES"] * minimal_ntd_df["DAYS"]
    result = mod.route_level_summary(minimal_ntd_df)
    assert set(result["ROUTE_NAME"]) == {"101", "202"}


def test_route_level_summary_sums_boards(minimal_ntd_df: pd.DataFrame) -> None:
    minimal_ntd_df = minimal_ntd_df.copy()
    minimal_ntd_df["TOTAL_TRIPS"] = minimal_ntd_df["ASCH_TRIPS"] * minimal_ntd_df["DAYS"]
    minimal_ntd_df["MTH_REV_MILES"] = minimal_ntd_df["REV_MILES"] * minimal_ntd_df["DAYS"]
    result = mod.route_level_summary(minimal_ntd_df)
    row_101 = result[result["ROUTE_NAME"] == "101"]
    assert row_101["MTH_BOARD"].iloc[0] == pytest.approx(6278 + 575 + 556)


def test_route_level_summary_daily_avg() -> None:
    df = pd.DataFrame(
        {
            "service_type": ["local"],
            "ROUTE_NAME": ["101"],
            "MTH_BOARD": [6600.0],
            "DAYS": [22.0],
            "MTH_REV_HOURS": [800.0],
            "MTH_PASS_MILES": [24000.0],
            "MTH_REV_MILES": [11000.0],
            "TOTAL_TRIPS": [1584.0],
        }
    )
    result = mod.route_level_summary(df)
    assert result["DAILY_AVG"].iloc[0] == pytest.approx(round(6600 / 22, 1))


def test_route_level_summary_sorted_by_route_name() -> None:
    df = pd.DataFrame(
        {
            "service_type": ["local", "local"],
            "ROUTE_NAME": ["202", "101"],
            "MTH_BOARD": [3801.0, 6278.0],
            "DAYS": [22.0, 22.0],
            "MTH_REV_HOURS": [682.0, 803.0],
            "MTH_PASS_MILES": [15964.0, 24484.0],
            "MTH_REV_MILES": [9020.0, 11440.0],
            "TOTAL_TRIPS": [1276.0, 1584.0],
        }
    )
    result = mod.route_level_summary(df)
    assert list(result["ROUTE_NAME"]) == ["101", "202"]


def test_route_level_summary_with_fixture_routes(fixture_df: pd.DataFrame) -> None:
    """Fixture routes are all unknown service type; summary should produce one row per route."""
    ntd = fixture_df.rename(columns={"BOARD_ALL": "MTH_BOARD", "TIME_PERIOD": "SERVICE_PERIOD"})
    ntd = ntd.assign(
        MTH_REV_HOURS=100.0,
        MTH_PASS_MILES=5000.0,
        DAYS=22.0,
        REV_MILES=500.0,
        service_type="unknown",
    )
    ntd["TOTAL_TRIPS"] = 50.0 * ntd["DAYS"]
    ntd["MTH_REV_MILES"] = ntd["REV_MILES"] * ntd["DAYS"]

    result = mod.route_level_summary(ntd)
    fixture_routes = set(fixture_df["ROUTE_NAME"].astype(str).unique())
    assert set(result["ROUTE_NAME"]) == fixture_routes


def test_route_level_summary_keeps_garage_column_when_present(
    minimal_ntd_df: pd.DataFrame,
) -> None:
    df = minimal_ntd_df.assign(
        TOTAL_TRIPS=minimal_ntd_df["ASCH_TRIPS"] * minimal_ntd_df["DAYS"],
        MTH_REV_MILES=minimal_ntd_df["REV_MILES"] * minimal_ntd_df["DAYS"],
        garage=["north"] * 3 + ["unknown"] * 3,
    )
    result = mod.route_level_summary(df)
    assert result.set_index("ROUTE_NAME")["garage"].to_dict() == {
        "101": "north",
        "202": "unknown",
    }


# ---------------------------------------------------------------------------
# build_monthly_timeseries
# ---------------------------------------------------------------------------


def _timeseries_input(**overrides: object) -> pd.DataFrame:
    base: dict[str, list[object]] = {
        "period": ["Jul-2024", "Jul-2024"],
        "ROUTE_NAME": ["101", "202"],
        "SERVICE_PERIOD": ["Weekday", "Weekday"],
        "MTH_BOARD": [1000.0, 2000.0],
        "DAYS": [22.0, 22.0],
        "MTH_REV_HOURS": [100.0, 200.0],
        "TOTAL_TRIPS": [200.0, 400.0],
        "MTH_REV_MILES": [400.0, 800.0],
    }
    base.update(overrides)  # type: ignore[arg-type]  # ty: ignore[no-matching-overload]
    return pd.DataFrame(base)


@pytest.fixture
def july_config(config: mod.AppConfig) -> mod.AppConfig:
    return _with_periods(config, ["Jul-2024"])


def test_build_monthly_timeseries_has_systemwide_row(july_config: mod.AppConfig) -> None:
    result = mod.build_monthly_timeseries(_timeseries_input(), july_config)
    assert "SYSTEMWIDE" in result["route"].to_numpy()


def test_build_monthly_timeseries_per_route_rows_exist(july_config: mod.AppConfig) -> None:
    result = mod.build_monthly_timeseries(_timeseries_input(), july_config)
    route_rows = result[result["route"] != "SYSTEMWIDE"]
    assert set(route_rows["route"]) == {"101", "202"}


def test_build_monthly_timeseries_weekday_avg(july_config: mod.AppConfig) -> None:
    df = pd.DataFrame(
        {
            "period": ["Jul-2024"],
            "ROUTE_NAME": ["101"],
            "SERVICE_PERIOD": ["Weekday"],
            "MTH_BOARD": [6600.0],
            "DAYS": [22.0],
            "MTH_REV_HOURS": [800.0],
            "TOTAL_TRIPS": [1584.0],
            "MTH_REV_MILES": [11440.0],
        }
    )
    result = mod.build_monthly_timeseries(df, july_config)
    row = result[result["route"] == "101"]
    assert row["weekday_avg"].iloc[0] == pytest.approx(round(6600 / 22, 1))


def test_build_monthly_timeseries_pph(july_config: mod.AppConfig) -> None:
    df = pd.DataFrame(
        {
            "period": ["Jul-2024"],
            "ROUTE_NAME": ["101"],
            "SERVICE_PERIOD": ["Weekday"],
            "MTH_BOARD": [1000.0],
            "DAYS": [22.0],
            "MTH_REV_HOURS": [100.0],
            "TOTAL_TRIPS": [200.0],
            "MTH_REV_MILES": [400.0],
        }
    )
    result = mod.build_monthly_timeseries(df, july_config)
    row = result[result["route"] == "101"]
    assert row["pph"].iloc[0] == pytest.approx(round(1000 / 100, 1))


def _systemwide_row(df: pd.DataFrame, config: mod.AppConfig) -> pd.Series:
    result = mod.build_monthly_timeseries(df, config)
    return result[result["route"] == "SYSTEMWIDE"].iloc[0]


def test_build_monthly_timeseries_systemwide_avgs_divide_by_month_service_days(
    july_config: mod.AppConfig,
) -> None:
    # Both routes run the same 20 weekdays, 4 Saturdays and 4 Sundays, so the
    # systemwide averages divide by those counts, not by the summed route-days.
    df = pd.DataFrame(
        {
            "period": ["Jul-2024"] * 6,
            "ROUTE_NAME": ["101", "202"] * 3,
            "SERVICE_PERIOD": ["Weekday"] * 2 + ["Saturday"] * 2 + ["Sunday"] * 2,
            "MTH_BOARD": [2000.0, 4000.0, 400.0, 800.0, 300.0, 500.0],
            "DAYS": [20.0, 20.0, 4.0, 4.0, 4.0, 4.0],
            "MTH_REV_HOURS": [100.0] * 6,
            "TOTAL_TRIPS": [200.0] * 6,
            "MTH_REV_MILES": [400.0] * 6,
        }
    )
    row = _systemwide_row(df, july_config)
    assert row["weekday_avg"] == pytest.approx(6000 / 20)
    assert row["saturday_avg"] == pytest.approx(1200 / 4)
    assert row["sunday_avg"] == pytest.approx(800 / 4)


def test_build_monthly_timeseries_systemwide_avg_with_partial_month_route(
    july_config: mod.AppConfig,
) -> None:
    # Route 303 ran 10 of the month's 20 weekdays: its boardings count toward the
    # 20-day month instead of adding 10 route-days to the denominator.
    df = pd.DataFrame(
        {
            "period": ["Jul-2024"] * 3,
            "ROUTE_NAME": ["101", "202", "303"],
            "SERVICE_PERIOD": ["Weekday"] * 3,
            "MTH_BOARD": [4000.0, 2000.0, 1000.0],
            "DAYS": [20.0, 20.0, 10.0],
            "MTH_REV_HOURS": [100.0] * 3,
            "TOTAL_TRIPS": [200.0] * 3,
            "MTH_REV_MILES": [400.0] * 3,
        }
    )
    assert _systemwide_row(df, july_config)["weekday_avg"] == pytest.approx(7000 / 20)


# ---------------------------------------------------------------------------
# weekday_holiday_counts
# ---------------------------------------------------------------------------


def test_weekday_holiday_counts_groups_by_month() -> None:
    # Jul 4 2024 (Thu) and Sep 2 2024 (Mon) are both weekdays.
    holidays = [datetime(2024, 7, 4), datetime(2024, 9, 2)]
    assert mod.weekday_holiday_counts(holidays) == {"Jul-2024": 1, "Sep-2024": 1}


def test_weekday_holiday_counts_ignores_weekend_holidays() -> None:
    # Jul 6 2024 is a Saturday, Jul 7 2024 is a Sunday — both ignored.
    holidays = [datetime(2024, 7, 6), datetime(2024, 7, 7)]
    assert mod.weekday_holiday_counts(holidays) == {}


def test_weekday_holiday_counts_accumulates_same_month() -> None:
    holidays = [datetime(2024, 11, 28), datetime(2024, 11, 29)]  # Thu + Fri
    assert mod.weekday_holiday_counts(holidays) == {"Nov-2024": 2}


def test_weekday_holiday_counts_empty() -> None:
    assert mod.weekday_holiday_counts([]) == {}


# ---------------------------------------------------------------------------
# summarize_service_days
# ---------------------------------------------------------------------------


def test_summarize_service_days_representative_days(
    minimal_ntd_df: pd.DataFrame, july_config: mod.AppConfig
) -> None:
    result = mod.summarize_service_days(minimal_ntd_df, july_config, {"Jul-2024": 1})
    row = result[result["period"] == "Jul-2024"].iloc[0]
    assert row["Weekday"] == 22
    assert row["Saturday"] == 4
    assert row["Sunday"] == 5
    assert row["Holidays"] == 1


def test_summarize_service_days_no_holidays_defaults_zero(
    minimal_ntd_df: pd.DataFrame, july_config: mod.AppConfig
) -> None:
    result = mod.summarize_service_days(minimal_ntd_df, july_config)
    assert result["Holidays"].iloc[0] == 0


@pytest.mark.parametrize("days", [[10.0, 20.0], [20.0, 10.0]])
def test_summarize_service_days_tie_goes_to_larger_count(
    days: list[float], july_config: mod.AppConfig
) -> None:
    df = pd.DataFrame({"period": ["Jul-2024"] * 2, "SERVICE_PERIOD": ["Weekday"] * 2, "DAYS": days})
    result = mod.summarize_service_days(df, july_config)
    assert result["Weekday"].iloc[0] == 20


def test_summarize_service_days_columns(july_config: mod.AppConfig) -> None:
    result = mod.summarize_service_days(
        pd.DataFrame(columns=["period", "SERVICE_PERIOD", "DAYS"]), july_config
    )
    assert list(result.columns) == ["period", "Weekday", "Saturday", "Sunday", "Holidays"]


# ---------------------------------------------------------------------------
# with_weekday_ex_holiday_columns
# ---------------------------------------------------------------------------


def _weekday_routes_df() -> pd.DataFrame:
    """Two weekday months for one route: 22 + 20 = 42 weekday DAYS, 8800 boards."""
    return pd.DataFrame(
        {
            "service_type": ["local", "local"],
            "ROUTE_NAME": ["101", "101"],
            "period": ["Jul-2024", "Aug-2024"],
            "SERVICE_PERIOD": ["Weekday", "Weekday"],
            "MTH_BOARD": [4400.0, 4400.0],
            "DAYS": [22.0, 20.0],
            "MTH_REV_HOURS": [400.0, 360.0],
            "MTH_PASS_MILES": [10000.0, 9000.0],
            "REV_MILES": [500.0, 500.0],
            "MTH_REV_MILES": [11000.0, 10000.0],
            "TOTAL_TRIPS": [1000.0, 900.0],
        }
    )


def test_with_weekday_ex_holiday_columns_adds_adjusted_columns() -> None:
    weekday_df = _weekday_routes_df()
    summary = mod.route_level_summary(weekday_df)
    # 3 weekday holidays across the two months → denominator 42 - 3 = 39.
    result = mod.with_weekday_ex_holiday_columns(
        summary, weekday_df, {"Jul-2024": 2, "Aug-2024": 1}
    )
    row = result[result["ROUTE_NAME"] == "101"].iloc[0]
    assert row["DAYS_EX_HOLIDAYS"] == pytest.approx(39.0)
    assert row["DAILY_AVG_EX_HOLIDAYS"] == pytest.approx(round(8800 / 39, 1))
    # The raw DAILY_AVG column is left untouched.
    assert row["DAILY_AVG"] == pytest.approx(round(8800 / 42, 1))


def test_with_weekday_ex_holiday_columns_unchanged_when_no_holiday_in_range() -> None:
    weekday_df = _weekday_routes_df()
    summary = mod.route_level_summary(weekday_df)
    result = mod.with_weekday_ex_holiday_columns(summary, weekday_df, {"Dec-2024": 2})
    assert "DAYS_EX_HOLIDAYS" not in result.columns
    assert "DAILY_AVG_EX_HOLIDAYS" not in result.columns


def test_with_weekday_ex_holiday_columns_unchanged_when_no_holidays() -> None:
    weekday_df = _weekday_routes_df()
    summary = mod.route_level_summary(weekday_df)
    result = mod.with_weekday_ex_holiday_columns(summary, weekday_df, {})
    assert "DAYS_EX_HOLIDAYS" not in result.columns


def test_with_weekday_ex_holiday_columns_empty_input() -> None:
    empty = _weekday_routes_df().iloc[0:0]
    summary = mod.route_level_summary(empty)
    result = mod.with_weekday_ex_holiday_columns(summary, empty, {"Jul-2024": 2})
    assert "DAYS_EX_HOLIDAYS" not in result.columns


# ---------------------------------------------------------------------------
# Year-over-year trends and NegativeTrendFlags.txt
# ---------------------------------------------------------------------------

# 14 consecutive months: Jan-2024 .. Feb-2025.
_TREND_PERIODS = [f"{mod.MONTH_NAMES[i % 12]}-{2024 + i // 12}" for i in range(14)]


def _trend_config(config: mod.AppConfig, *, confirm_prev: bool = True) -> mod.AppConfig:
    return _with_periods(
        config,
        _TREND_PERIODS,
        decline_thresh_pct=10.0,
        require_two_months=confirm_prev,
        exclude_data={},
    )


def _trend_df(vals: list[float], route: str = "101") -> pd.DataFrame:
    """Build a minimal time-series DataFrame aligned to _TREND_PERIODS."""
    assert len(vals) == len(_TREND_PERIODS)
    return pd.DataFrame(
        {
            "period": _TREND_PERIODS,
            "route": [route] * len(_TREND_PERIODS),
            "weekday_avg": vals,
            "pph": [10.0] * len(_TREND_PERIODS),
            "ppt": [5.0] * len(_TREND_PERIODS),
            "ppm": [2.0] * len(_TREND_PERIODS),
        }
    )


def test_seasonal_dip_repeats_without_year_over_year_decline(
    config: mod.AppConfig, tmp_path: Path
) -> None:
    # January and February are well below the annual average in both years.
    df = _trend_df([60.0, 70.0] + [100.0] * 10 + [60.0, 70.0])
    cfg = replace(_trend_config(config), output_dir=tmp_path)
    results = mod.evaluate_year_over_year_trends(df, cfg)
    assert results["status"].tolist() == ["clear"] * 4
    report = mod.write_trend_log(results, cfg).read_text(encoding="utf-8")
    assert "No negative trends" in report
    assert "Insufficient history" not in report


@pytest.mark.parametrize(
    ("january", "february", "expected"),
    [
        (90.0, 180.0, "flagged"),  # exactly 10% in both months
        (95.0, 140.0, "clear"),  # January misses the threshold
        (70.0, 190.0, "clear"),  # February misses the threshold
    ],
)
def test_both_months_must_meet_threshold_against_their_own_prior_year(
    config: mod.AppConfig, january: float, february: float, expected: str
) -> None:
    df = _trend_df([100.0, 200.0] + [100.0] * 10 + [january, february])
    results = mod.evaluate_year_over_year_trends(df, _trend_config(config))
    assert results.set_index("metric").loc["weekday_avg", "status"] == expected


def test_decimal_metric_at_threshold_counts_as_a_decline(config: mod.AppConfig) -> None:
    df = _trend_df([100.0] * 14)
    df["ppm"] = [3.0] * 12 + [2.7, 2.7]
    results = mod.evaluate_year_over_year_trends(df, _trend_config(config))
    assert results.set_index("metric").loc["ppm", "status"] == "flagged"


def test_one_month_needs_only_latest_pair(config: mod.AppConfig, tmp_path: Path) -> None:
    cfg = replace(_trend_config(config, confirm_prev=False), output_dir=tmp_path)
    cfg = _with_periods(cfg, ["Feb-2024", "Feb-2025"])
    df = _trend_df([100.0] * 13 + [75.0]).iloc[[1, -1]]
    results = mod.evaluate_year_over_year_trends(df, cfg)
    report = mod.write_trend_log(results, cfg).read_text(encoding="utf-8")
    assert "Route 101:" in report
    assert "weekday_avg ↓ 25.0%" in report
    assert "last year = 100" in report
    assert "previous month" not in report


@pytest.mark.parametrize("missing", ["Feb-2024", "Jun-2024", "Jan-2025"])
def test_only_gaps_in_required_months_prevent_a_flag(config: mod.AppConfig, missing: str) -> None:
    cfg = _with_periods(_trend_config(config), [p for p in _TREND_PERIODS if p != missing])
    df = _trend_df([100.0] * 12 + [80.0, 70.0])
    results = mod.evaluate_year_over_year_trends(df[df["period"] != missing], cfg)
    expected = "flagged" if missing == "Jun-2024" else "insufficient"
    assert results.set_index("metric").loc["weekday_avg", "status"] == expected


@pytest.mark.parametrize("period", ["Jan-2024", "Feb-2024", "Jan-2025", "Feb-2025"])
@pytest.mark.parametrize("excluded", ["*", ["101"]])
def test_exclusions_apply_to_either_side_of_both_pairs(
    config: mod.AppConfig, period: str, excluded: str | list[str]
) -> None:
    cfg = replace(_trend_config(config), exclude_data={period: excluded})
    values = [100.0] * 12 + [80.0, 70.0]
    df = pd.concat([_trend_df(values), _trend_df(values, "202")])
    results = mod.evaluate_year_over_year_trends(df, cfg)
    statuses = results[results["metric"] == "weekday_avg"].set_index("route")["status"]
    assert statuses["101"] == "insufficient"
    assert statuses["202"] == ("insufficient" if excluded == "*" else "flagged")


@pytest.mark.parametrize("invalid", [0.0, -1.0, float("nan"), float("inf")])
def test_unusable_prior_value_skips_only_affected_metric(
    config: mod.AppConfig, tmp_path: Path, invalid: float
) -> None:
    cfg = replace(_trend_config(config), output_dir=tmp_path)
    df = _trend_df([100.0] * 12 + [80.0, 70.0])
    df.loc[1, "pph"] = invalid
    results = mod.evaluate_year_over_year_trends(df, cfg)
    report = mod.write_trend_log(results, cfg).read_text(encoding="utf-8")
    assert "weekday_avg ↓ 30.0%" in report
    assert "previous month ↓ 20.0%" in report
    assert "Insufficient history" in report
    assert "101 — pph" in report
    assert "pph ↓" not in report


def test_short_history_does_not_claim_no_declines(config: mod.AppConfig, tmp_path: Path) -> None:
    cfg = _with_periods(_trend_config(config), _TREND_PERIODS[1:], output_dir=tmp_path)
    df = _trend_df([100.0] * 12 + [80.0, 70.0]).iloc[1:]
    results = mod.evaluate_year_over_year_trends(df, cfg)
    out = mod.write_trend_log(results, cfg)
    assert out == tmp_path / "NegativeTrendFlags.txt"
    report = out.read_text(encoding="utf-8")
    assert "Insufficient history" in report
    assert "No negative trends" not in report
    assert "101 — weekday_avg, pph, ppt, ppm" in report


# ---------------------------------------------------------------------------
# load_config / parse_config
# ---------------------------------------------------------------------------


def _write_variant(tmp_path: Path, old: str, new: str) -> Path:
    """Write the example config with *old* (which must occur once) replaced by *new*."""
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    assert text.count(old) == 1
    path = tmp_path / "ntd_monthly_config.txt"
    path.write_text(text.replace(old, new), encoding="utf-8")
    return path


def test_load_config_reads_example(config: mod.AppConfig) -> None:
    assert config.ordered_periods[0] == "Jul-2024"
    assert config.ordered_periods[-1] == "May-2025"
    assert config.periods["Aug-2024"] == mod.PeriodSpec(
        "AUGUST 2024  NTD RIDERSHIP REPORT BY ROUTE.xlsx", "Temporary_Query_N"
    )
    assert [w.label for w in config.time_windows] == [
        "FY21",
        "FY22",
        "FY23",
        "FY24",
        "FY25",
        "FY26",
    ]
    assert len(config.holidays) == 14
    assert config.service_types["express"] == ["303", "404"]
    assert config.garage_assignments == {}
    assert config.log_level == logging.INFO
    assert config.from_run_log is False
    assert config.ignored_sections == ()


def test_load_config_accepts_and_ignores_legacy_plot_sections(tmp_path: Path) -> None:
    # Configs and run logs written before plotting was removed still load.
    legacy = "[plots]\nplot_weekday_avg = true\n\n[plot_style]\ngrid = true\n\n[logging]"
    path = _write_variant(tmp_path, "[logging]", legacy)
    assert mod.load_config(path).ignored_sections == ("plot_style", "plots")


def test_load_config_sorts_periods_chronologically(tmp_path: Path) -> None:
    path = _write_variant(tmp_path, "[periods]\n", "[periods]\nJun-2025 = june.xlsx | Jun. 2025\n")
    assert mod.load_config(path).ordered_periods[-1] == "Jun-2025"


def test_load_config_resolves_relative_paths_beside_config(tmp_path: Path) -> None:
    path = _write_variant(tmp_path, r"data_root = Path\To\Your\NTD_Folder", "data_root = workbooks")
    assert mod.load_config(path).data_root == (tmp_path / "workbooks").resolve()


@pytest.mark.parametrize("value", [r"\\server\share\ntd", r"C:\reports\ntd"])
def test_load_config_keeps_windows_absolute_paths(tmp_path: Path, value: str) -> None:
    path = _write_variant(tmp_path, r"data_root = Path\To\Your\NTD_Folder", f"data_root = {value}")
    assert str(mod.load_config(path).data_root) == value


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("[corridors]", "[corridor]", "Sections: missing"),
        ("level = INFO", "level = INFO\ncolour = red", "unknown settings"),
        ("[logging]", "[charts]\n\n[logging]", "unknown=['charts']"),
        ("express = 303, 404", "express = 101, 404", "appears in both"),
        ("FY26 = 2025-07-01 | 2026-06-30", "FY26 = 2025-07-01 | 2026-06-29", "complete months"),
        ("FY21 = 2020-07-01", "CON = 2020-07-01", "reserved"),
        ("# Sep-2024 = *", "Jun-2025 = *", "absent from [periods]"),
        ("2027-01-01", "2026-12-31", "duplicate dates"),
        ("Jul-2024 = JULY", "July-2024 = JULY", "Invalid period"),
        ("level = INFO", "level = LOUD", "choose one of"),
        (r"data_root = Path\To\Your\NTD_Folder", r"data_root = C:reports", "drive-relative"),
    ],
)
def test_load_config_rejects_invalid_settings(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    with pytest.raises(mod.ConfigError, match=re.escape(message)):
        mod.load_config(_write_variant(tmp_path, old, new))


def test_load_config_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(mod.ConfigError):
        mod.load_config(tmp_path / "missing.txt")


def test_timeline_keeps_missing_catalogue_months(config: mod.AppConfig) -> None:
    cfg = _with_periods(config, ["Nov-2024", "Feb-2025"])
    assert cfg.timeline == ["Nov-2024", "Dec-2024", "Jan-2025", "Feb-2025"]


# ---------------------------------------------------------------------------
# write_run_log
# ---------------------------------------------------------------------------


def _run_log_text(output_dir: Path) -> str:
    return (output_dir / "ntd_monthly_summary_runlog.txt").read_text(encoding="utf-8")


def test_write_run_log_returns_true_on_success(tmp_path: Path, config: mod.AppConfig) -> None:
    assert mod.write_run_log(replace(config, output_dir=tmp_path)) is True


def test_write_run_log_returns_false_when_folder_missing(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    assert mod.write_run_log(replace(config, output_dir=tmp_path / "missing")) is False


def test_write_run_log_content_includes_header_and_status(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path), status="started")
    content = _run_log_text(tmp_path)
    assert content.splitlines()[1] == "NTD MONTHLY SUMMARY RUN LOG"
    assert "Run status:       started" in content
    assert "Configuration source: config file" in content


def test_write_run_log_content_includes_config_between_markers(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path))
    content = _run_log_text(tmp_path)
    expected = f"{mod.REPLAY_CONFIG_BEGIN}\n{config.source_text}\n{mod.REPLAY_CONFIG_END}"
    assert expected in content


def test_write_run_log_omits_service_day_section_when_none(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path))
    assert "SERVICE-DAY COUNTS PER MONTH" not in _run_log_text(tmp_path)


def _service_days() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "period": ["Jul-2024"],
            "Weekday": [22],
            "Saturday": [4],
            "Sunday": [5],
            "Holidays": [1],
        }
    )


def test_write_run_log_includes_service_day_table(tmp_path: Path, config: mod.AppConfig) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path), _service_days())
    content = _run_log_text(tmp_path)
    assert "SERVICE-DAY COUNTS PER MONTH" in content
    assert "Holidays" in content
    assert "Jul-2024" in content


# ---------------------------------------------------------------------------
# Run-log replay
# ---------------------------------------------------------------------------


def test_load_config_replays_run_log(tmp_path: Path, config: mod.AppConfig) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path), _service_days())
    replayed = mod.load_config(tmp_path / "ntd_monthly_summary_runlog.txt")
    assert replayed.from_run_log is True
    assert replayed.source_text == config.source_text
    assert replayed.periods == config.periods
    assert replayed.data_root == config.data_root
    assert replayed.config_base_dir == EXAMPLE_CONFIG.resolve().parent


def test_load_config_replays_moved_run_log_against_original_directory(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path))
    moved = tmp_path / "archive" / "old_runlog.txt"
    moved.parent.mkdir()
    shutil.move(tmp_path / "ntd_monthly_summary_runlog.txt", moved)
    # The example's data_root is relative, so it must still resolve beside the
    # original config file rather than beside the moved log.
    assert mod.load_config(moved).data_root == config.data_root


def test_load_config_replays_unmarked_legacy_run_log(tmp_path: Path, config: mod.AppConfig) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path), _service_days())
    log_path = tmp_path / "ntd_monthly_summary_runlog.txt"
    new_only = (
        mod.REPLAY_CONFIG_BEGIN,
        mod.REPLAY_CONFIG_END,
        "Config base",
        "Configuration source",
    )
    legacy = [
        line for line in _run_log_text(tmp_path).splitlines() if not line.startswith(new_only)
    ]
    log_path.write_text("\n".join(legacy) + "\n", encoding="utf-8")

    replayed = mod.load_config(log_path)
    assert replayed.source_text == config.source_text
    assert replayed.data_root == config.data_root


def test_extract_replay_config_rejects_duplicate_markers(
    tmp_path: Path, config: mod.AppConfig
) -> None:
    mod.write_run_log(replace(config, output_dir=tmp_path))
    text = _run_log_text(tmp_path) + mod.REPLAY_CONFIG_BEGIN + "\n"
    with pytest.raises(mod.ConfigError, match="missing or duplicate"):
        mod.extract_replay_config(text)


def test_extract_replay_config_rejects_truncated_legacy_log() -> None:
    text = "\n".join(
        [
            "=" * 72,
            mod.RUN_LOG_TITLE,
            "=" * 72,
            "Config file:      /reports/ntd_monthly_config.txt",
            "-" * 72,
            "CONFIGURATION (text loaded for this run)",
            "-" * 72,
            "[paths]",
        ]
    )
    with pytest.raises(mod.ConfigError, match="truncated"):
        mod.extract_replay_config(text)


# ---------------------------------------------------------------------------
# main / cli (end to end)
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_root_log_level() -> Iterator[None]:
    """main() sets the root logger level from the config; undo it after the test."""
    root = logging.getLogger()
    level = root.level
    yield
    root.setLevel(level)


def _write_workbook(path: Path, boards_per_day: float, *, weekdays: int = 22) -> None:
    rows = [
        {
            "Route Name": route,
            "Service Period": service_period,
            "MTH_BOARD": boards_per_day * days,
            "MTH_REV_HOURS": 10.0 * days,
            "MTH_PASS_MILES": 4 * boards_per_day * days,
            "ASCH_TRIPS": 50,
            "DAYS": days,
            "REV_MILES": 400.0,
        }
        for route in (101, 202)
        for service_period, days in (("Weekday", weekdays), ("Saturday", 4), ("Sunday", 5))
    ]
    pd.DataFrame(rows).to_excel(path, sheet_name="Sheet1", index=False)


def _write_project(tmp_path: Path) -> Path:
    """Create two monthly workbooks and a config that refers to them relatively."""
    workbooks = tmp_path / "workbooks"
    workbooks.mkdir()
    _write_workbook(workbooks / "jul.xlsx", 100.0)
    _write_workbook(workbooks / "aug.xlsx", 90.0)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    path = config_dir / "ntd_monthly_config.txt"
    path.write_text(
        """\
[paths]
data_root = ../workbooks
output_dir = ../out

[periods]
Jul-2024 = jul.xlsx | Sheet1
Aug-2024 = aug.xlsx | Sheet1

[time_windows]
FY25 = 2024-07-01 | 2025-06-30

[holidays]
dates = 2024-07-04

[service_types]
local = 101, 202

[corridors]
main_street = 101

[garage_assignments]
north = 101

[trend]
rolling_window = 12
min_coverage = 0.75
decline_thresh_pct = 10
require_two_months = true

[exclude_data]

[logging]
level = INFO
require_run_log = true
""",
        encoding="utf-8",
    )
    return path


def test_main_writes_all_outputs(tmp_path: Path, restore_root_log_level: None) -> None:
    assert mod.main(_write_project(tmp_path)) == 0

    out = tmp_path / "out"
    for name in (
        "DetailedAllPeriods_for_plotting.csv",
        "MonthlySheets.xlsx",
        "RouteLevelSummary_Combined.xlsx",
        "NegativeTrendFlags.txt",
        "FY25/detailed_FY25_for_plotting.csv",
        "FY25/AggByServiceType_FY25.xlsx",
    ):
        assert (out / name).exists(), name
    assert not list(out.rglob("*.png"))
    weekday = pd.read_excel(out / "RouteLevelSummary_Weekday.xlsx", dtype={"ROUTE_NAME": str})
    assert weekday.set_index("ROUTE_NAME")["garage"].to_dict() == {
        "101": "north",
        "202": "unknown",
    }
    # Jul 4 2024 is a Thursday, so the weekday summary gains holiday-free columns.
    assert "DAYS_EX_HOLIDAYS" in weekday.columns
    log = _run_log_text(out)
    assert "Run status:       complete" in log
    assert "SERVICE-DAY COUNTS PER MONTH" in log


def test_main_flags_a_route_missing_between_reported_months(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    workbooks = tmp_path / "workbooks"
    _write_workbook(workbooks / "sep.xlsx", 95.0, weekdays=21)
    text = config_path.read_text(encoding="utf-8")
    config_path.write_text(
        text.replace(
            "Aug-2024 = aug.xlsx | Sheet1",
            "Aug-2024 = aug.xlsx | Sheet1\nSep-2024 = sep.xlsx | Sheet1",
        ),
        encoding="utf-8",
    )
    rows = pd.read_excel(workbooks / "aug.xlsx")
    sunday_202 = (rows["Route Name"] == 202) & (rows["Service Period"] == "Sunday")
    rows[~sunday_202].to_excel(workbooks / "aug.xlsx", sheet_name="Sheet1", index=False)

    with caplog.at_level(logging.WARNING):
        assert mod.main(config_path) == 0

    out = tmp_path / "out"
    flags = pd.read_csv(out / mod.FLAGS_FILENAME, dtype={"route": str})
    assert _flag_set(flags) == {("202", "Aug-2024", "Sunday", mod.MISSING_FLAG)}
    detail = pd.read_csv(out / "DetailedAllPeriods_for_plotting.csv")
    assert len(detail) == 17
    assert detail[mod.DATA_FLAGS_COLUMN].isna().all()
    sunday = pd.read_excel(out / "RouteLevelSummary_Sunday.xlsx", dtype={"ROUTE_NAME": str})
    assert dict(zip(sunday["ROUTE_NAME"], sunday["DAYS"])) == {"101": 15, "202": 10}
    assert (
        "missing_service_period entries absent between months the route reported: 1 "
        "(202 Aug-2024 Sunday)."
    ) in caplog.text
    assert "FY25: entries absent between months the route reported: 1" in caplog.text
    assert "FY25: flagged entries left out" not in caplog.text


def test_main_flags_blank_and_zero_entries_and_leaves_them_out_of_summaries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    aug = tmp_path / "workbooks" / "aug.xlsx"
    rows = pd.read_excel(aug)
    rows["MTH_BOARD"] = rows["MTH_BOARD"].astype(float)
    sunday_202 = (rows["Route Name"] == 202) & (rows["Service Period"] == "Sunday")
    saturday_101 = (rows["Route Name"] == 101) & (rows["Service Period"] == "Saturday")
    rows.loc[sunday_202, "MTH_BOARD"] = 0.0
    rows.loc[saturday_101, "MTH_BOARD"] = float("nan")
    rows.to_excel(aug, sheet_name="Sheet1", index=False)

    with caplog.at_level(logging.WARNING):
        assert mod.main(config_path) == 0

    out = tmp_path / "out"
    flags = pd.read_csv(out / mod.FLAGS_FILENAME, dtype={"route": str})
    assert _flag_set(flags) == {
        ("202", "Aug-2024", "Sunday", "zero_ridership_nonzero_days"),
        ("101", "Aug-2024", "Saturday", "incomplete_entry"),
    }
    # The detailed outputs keep every row and name the flags.
    for detail_path in (
        out / "DetailedAllPeriods_for_plotting.csv",
        out / "FY25" / "detailed_FY25_for_plotting.csv",
    ):
        detail = pd.read_csv(detail_path, dtype={"ROUTE_NAME": str})
        assert len(detail) == 12
        marked = detail[detail[mod.DATA_FLAGS_COLUMN].notna()]
        assert set(zip(marked["ROUTE_NAME"], marked["SERVICE_PERIOD"])) == {
            ("202", "Sunday"),
            ("101", "Saturday"),
        }
    august = pd.read_excel(out / "MonthlySheets.xlsx", sheet_name="Aug-2024")
    assert august[mod.DATA_FLAGS_COLUMN].notna().sum() == 2
    # The summaries leave the flagged entries out: only July's days remain for them.
    for summary_dir in (out, out / "FY25"):
        sunday = pd.read_excel(
            summary_dir / "RouteLevelSummary_Sunday.xlsx", dtype={"ROUTE_NAME": str}
        )
        assert dict(zip(sunday["ROUTE_NAME"], sunday["DAYS"])) == {"101": 10, "202": 5}
        saturday = pd.read_excel(
            summary_dir / "RouteLevelSummary_Saturday.xlsx", dtype={"ROUTE_NAME": str}
        )
        assert dict(zip(saturday["ROUTE_NAME"], saturday["DAYS"])) == {"101": 4, "202": 8}
    assert "zero_ridership_nonzero_days entries left out of the summaries: 1" in caplog.text
    assert "FY25: flagged entries left out of the summaries: 2" in caplog.text


def test_main_warns_about_legacy_plot_sections_and_makes_no_charts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    text = config_path.read_text(encoding="utf-8")
    legacy = "[plots]\nplot_weekday_avg = true\n\n[plot_style]\ngrid = true\n\n[logging]"
    config_path.write_text(text.replace("[logging]", legacy), encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert mod.main(config_path) == 0

    assert "Ignoring [plot_style], [plots]" in caplog.text
    assert not list((tmp_path / "out").rglob("*.png"))


def test_main_replays_run_log_into_new_folder(
    tmp_path: Path, restore_root_log_level: None, caplog: pytest.LogCaptureFixture
) -> None:
    config_path = _write_project(tmp_path)
    assert mod.main(config_path) == 0
    out = tmp_path / "out"
    original_log = _run_log_text(out)
    assert "Trend method: year-over-year" in original_log
    assert "Ignoring [trend] min_coverage, rolling_window" in caplog.text
    caplog.clear()

    # Replay from a moved copy of the log with the original config file gone.
    moved = tmp_path / "archive" / "runlog.txt"
    moved.parent.mkdir()
    shutil.copy(out / "ntd_monthly_summary_runlog.txt", moved)
    config_path.unlink()
    assert mod.main(moved) == 0
    assert "Ignoring [trend] min_coverage, rolling_window" in caplog.text

    reruns = list(tmp_path.glob("out_rerun_*"))
    assert len(reruns) == 1
    rerun_log = _run_log_text(reruns[0])
    assert "Configuration source: previous run log" in rerun_log
    assert f"Config base directory: {config_path.resolve().parent}" in rerun_log
    pd.testing.assert_frame_equal(
        pd.read_csv(reruns[0] / "DetailedAllPeriods_for_plotting.csv"),
        pd.read_csv(out / "DetailedAllPeriods_for_plotting.csv"),
    )
    assert _run_log_text(out) == original_log


@pytest.mark.parametrize("sheet", ["Sheet1", "Other"])
def test_rejects_workbook_assigned_to_two_months(tmp_path: Path, sheet: str) -> None:
    path = _write_project(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("aug.xlsx | Sheet1", f"./jul.xlsx | {sheet}"), encoding="utf-8")
    with pytest.raises(mod.ConfigError, match=r"jul.xlsx.*Jul-2024 and Aug-2024.*separate"):
        mod.load_config(path)
    assert mod.main(path, validate_only=True) == 2
    assert not (tmp_path / "out").exists()


def test_bad_schedule_measures_flag_whole_entry_once(minimal_ntd_df: pd.DataFrame) -> None:
    rows = minimal_ntd_df.iloc[[0, 0, 0, 1]].copy()
    rows["DAYS"] = [5, 5, 10, 4]
    rows["MTH_REV_HOURS"] = [0, -1, 40, 10]
    rows["ASCH_TRIPS"] = [3, 0, 3, 3]
    rows["REV_MILES"] = [float("inf"), 2, 2, 2]
    rows["MTH_PASS_MILES"] = [None, 10, 10, 0]
    flags = mod.flag_entries(rows)
    assert len(flags) == 4
    assert set(flags["flag"]) == {
        "invalid_mth_rev_hours",
        "invalid_asch_trips",
        "invalid_rev_miles",
        "invalid_mth_pass_miles",
    }
    assert set(flags["days"]) == {20}
    marked = mod.mark_flagged_rows(rows, flags)
    assert marked[mod.DATA_FLAGS_COLUMN].ne("").tolist() == [True, True, True, False]


def test_main_reports_invalid_measures_and_excludes_them_from_summaries(
    tmp_path: Path, restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    path = tmp_path / "workbooks" / "aug.xlsx"
    rows = pd.read_excel(path, dtype=object)
    rows.loc[0, "MTH_REV_HOURS"] = "unknown"
    rows.loc[1, "MTH_PASS_MILES"] = -1
    rows.loc[2, "REV_MILES"] = 0
    rows.loc[3, "ASCH_TRIPS"] = None
    rows.to_excel(path, index=False)
    assert mod.main(config_path) == 0
    out = tmp_path / "out"
    flags = pd.read_csv(out / mod.FLAGS_FILENAME, dtype={"route": str})
    assert _flag_set(flags) == {
        ("101", "Aug-2024", "Weekday", "invalid_mth_rev_hours"),
        ("101", "Aug-2024", "Saturday", "invalid_mth_pass_miles"),
        ("101", "Aug-2024", "Sunday", "invalid_rev_miles"),
        ("202", "Aug-2024", "Weekday", "invalid_asch_trips"),
    }
    detail = pd.read_csv(out / "DetailedAllPeriods_for_plotting.csv")
    assert detail[mod.DATA_FLAGS_COLUMN].notna().sum() == 4
    weekday = pd.read_excel(out / "RouteLevelSummary_Weekday.xlsx")
    assert weekday["DAYS"].tolist() == [22, 22]


def test_main_stops_before_reports_on_repeated_paste(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    path = tmp_path / "workbooks" / "aug.xlsx"
    rows = pd.read_excel(path)
    weekdays = rows[rows["Service Period"] == "Weekday"]
    pd.concat([rows, weekdays]).to_excel(path, index=False)

    assert mod.main(config_path) == 1
    assert "No new reports written" in caplog.text
    assert "Excel rows 2, 5, 8, 9" in caplog.text
    out = tmp_path / "out"
    assert "failed: Aug-2024" in _run_log_text(out)
    assert not list(out.glob("*.xlsx"))
    assert not list(out.glob("*.csv"))


def test_main_missing_workbook_fails_before_creating_output(
    tmp_path: Path, restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    (tmp_path / "workbooks" / "aug.xlsx").unlink()
    assert mod.main(config_path) == 1
    assert not (tmp_path / "out").exists()


def test_main_returns_2_on_config_error(tmp_path: Path) -> None:
    assert mod.main(tmp_path / "missing.txt") == 2


def test_cli_validate_config_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], restore_root_log_level: None
) -> None:
    config_path = _write_project(tmp_path)
    with patch.object(
        mod.sys,
        "argv",
        ["ntd_monthly_summary.py", "--config", str(config_path), "--validate-config"],
    ):
        assert mod.cli() == 0
    assert "Configuration valid: 2 months, 1 time windows" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("argv0", "expected"),
    [
        ("/env/lib/ipykernel_launcher.py", True),
        (r"C:\env\Lib\site-packages\ipykernel_launcher.py", True),
        ("ntd_monthly_summary.py", False),
    ],
)
def test_launched_by_notebook(argv0: str, expected: bool) -> None:
    with patch.object(mod.sys, "argv", [argv0, "-f", "kernel.json"]):
        assert mod.launched_by_notebook() is expected


def test_manual_default_discovers_workbooks_and_replays_fixed_months(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restore_root_log_level: None,
    minimal_ntd_df: pd.DataFrame,
) -> None:
    monkeypatch.chdir(tmp_path)
    root = Path("monthly")
    root.mkdir()
    minimal_ntd_df.drop(columns=["period"]).to_excel(
        root / "NTD_JULY_2030.xlsx", sheet_name="Boarding detail", index=False
    )
    _write_workbook(root / "2030-Aug.xlsx", 90)
    monkeypatch.setattr(mod, "DATA_ROOT", root)
    monkeypatch.setattr(mod, "OUTPUT_DIR", Path("out"))
    monkeypatch.setattr(mod.sys, "argv", ["ntd_monthly_summary.py"])
    assert mod.cli() == 0
    out = tmp_path / "out"
    assert "Configuration source: manual settings" in _run_log_text(out)
    assert (out / "RouteLevelSummary_Combined.xlsx").is_file()
    moved = tmp_path / "archived.txt"
    shutil.copy(out / "ntd_monthly_summary_runlog.txt", moved)
    _write_workbook(root / "Sep 2030.xlsx", 80, weekdays=21)
    monkeypatch.chdir(out)
    monkeypatch.setattr(mod, "CONFIG_MODE", "RUN_LOG")
    monkeypatch.setattr(mod, "CONFIG_PATH", moved)
    assert mod.load_config().ordered_periods == ["Jul-2030", "Aug-2030"]
    assert mod.main() == 0
    (rerun,) = tmp_path.glob("out_rerun_*")
    name = "DetailedAllPeriods_for_plotting.csv"
    pd.testing.assert_frame_equal(pd.read_csv(out / name), pd.read_csv(rerun / name))


def test_manual_settings_match_file_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_root_log_level: None
) -> None:
    path = _write_project(tmp_path)
    root = tmp_path / "workbooks"
    for month in ("jul", "aug"):
        (root / f"{month}.xlsx").rename(root / f"{month} 2024.xlsx")
    path.write_text(path.read_text().replace(".xlsx |", " 2024.xlsx |"), encoding="utf-8")
    monkeypatch.setattr(mod, "CONFIG_PATH", path)
    monkeypatch.setattr(mod, "CONFIG_MODE", "FILE")
    assert mod.main() == 0
    monkeypatch.setattr(mod, "CONFIG_MODE", "MANUAL")
    monkeypatch.setattr(mod, "DATA_ROOT", root)
    monkeypatch.setattr(mod, "OUTPUT_DIR", tmp_path / "manual")
    monkeypatch.setattr(mod, "TIME_WINDOWS", {"FY25": "2024-07-01 | 2025-06-30"})
    monkeypatch.setattr(mod, "HOLIDAYS", ["2024-07-04"])
    monkeypatch.setattr(mod, "SERVICE_TYPES", {"local": "101, 202"})
    monkeypatch.setattr(mod, "CORRIDORS", {"main_street": "101"})
    monkeypatch.setattr(mod, "GARAGE_ASSIGNMENTS", {"north": "101"})
    assert mod.main() == 0
    for name in ["RouteLevelSummary_Weekday.xlsx", "FY25/AggByServiceType_FY25.xlsx"]:
        pd.testing.assert_frame_equal(
            pd.read_excel(tmp_path / "manual" / name), pd.read_excel(tmp_path / "out" / name)
        )
    monkeypatch.setattr(mod, "DECLINE_THRESH_PCT", 101)
    with pytest.raises(mod.ConfigError, match="decline_thresh_pct"):
        mod.load_config()


def test_discovery_checks_months_and_skips_unrelated_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for filename in [
        "2030_MARCH.XLSX",
        "Jan-2030.xlsx",
        "~$Jan-2030.xlsx",
        "Jan 2031.xls",
        "Jan Feb 2030.xlsx",
        "Jan 2030 2031.xlsx",
        "notes.xlsx",
        "Jan-2029.xlsx",
    ]:
        (tmp_path / filename).touch()
    assert mod.discover_periods(tmp_path, "Jan-2030", "Mar-2030") == {
        "Jan-2030": "Jan-2030.xlsx | *",
        "Mar-2030": "2030_MARCH.XLSX | *",
    }
    assert "Jan Feb 2030.xlsx" in caplog.text
    assert "No workbook found for Feb-2030" in caplog.text
    assert "Jan 2030 2031.xlsx" in caplog.text
    assert "notes.xlsx" in caplog.text
    assert "~$" not in caplog.text
    with pytest.raises(mod.ConfigError, match="START_MONTH"):
        mod.discover_periods(tmp_path, "Jul-2030", "Jun-2030")
    with pytest.raises(mod.ConfigError, match="No monthly"):
        mod.discover_periods(tmp_path, "Jul-2030", "")


def test_manual_validate_only_detects_duplicates_without_opening_excel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    restore_root_log_level: None,
) -> None:
    monkeypatch.setattr(mod, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(mod, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(mod.sys, "argv", ["ntd_monthly_summary.py", "--validate-config"])
    (tmp_path / "Jan 2030.xlsx").touch()
    assert mod.cli() == 0
    (tmp_path / "Revised January 2030.xlsx").touch()
    assert mod.cli() == 2
    assert "Multiple workbooks for Jan-2030" in caplog.text
    assert "Revised January 2030.xlsx" in caplog.text
    assert not (tmp_path / "out").exists()


def test_explicit_config_overrides_mode_and_wrong_sources_fail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config: mod.AppConfig,
) -> None:
    monkeypatch.setattr(mod, "CONFIG_MODE", "RUN_LOG")
    monkeypatch.setattr(mod, "CONFIG_PATH", EXAMPLE_CONFIG)
    with pytest.raises(mod.ConfigError, match="RUN_LOG"):
        mod.load_config()
    assert mod.load_config(EXAMPLE_CONFIG) == config
    assert mod.write_run_log(replace(config, output_dir=tmp_path))
    monkeypatch.setattr(mod, "CONFIG_MODE", "FILE")
    monkeypatch.setattr(mod, "CONFIG_PATH", tmp_path / "ntd_monthly_summary_runlog.txt")
    with pytest.raises(mod.ConfigError, match="FILE"):
        mod.load_config()
    monkeypatch.setattr(mod, "CONFIG_MODE", "TYPO")
    with pytest.raises(mod.ConfigError, match="CONFIG_MODE"):
        mod.load_config()
