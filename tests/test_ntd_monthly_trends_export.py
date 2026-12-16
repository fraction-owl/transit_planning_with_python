import logging
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import matplotlib.pyplot as plt
import pandas as pd
import pytest

from scripts.field_tools import gtfs_service_change_dates as change_dates_mod
from scripts.ridership_tools import ntd_monthly_trends_export as mod

FIXTURE_CSV = Path("tests/fixtures/ntd_monthly_multi_month.csv")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fixture_df() -> pd.DataFrame:
    return pd.read_csv(FIXTURE_CSV)


# ---------------------------------------------------------------------------
# parse_month / format_month
# ---------------------------------------------------------------------------


def test_parse_month_returns_month_start() -> None:
    assert mod.parse_month("Jan-2024") == datetime(2024, 1, 1)


def test_parse_month_december() -> None:
    assert mod.parse_month("Dec-2025") == datetime(2025, 12, 1)


def test_format_month_roundtrip() -> None:
    assert mod.format_month(mod.parse_month("Mar-2026")) == "Mar-2026"


# ---------------------------------------------------------------------------
# month_range
# ---------------------------------------------------------------------------


def test_month_range_inclusive() -> None:
    result = mod.month_range(datetime(2025, 12, 1), datetime(2026, 2, 1))
    assert result == [datetime(2025, 12, 1), datetime(2026, 1, 1), datetime(2026, 2, 1)]


def test_month_range_single_month() -> None:
    dt = datetime(2024, 6, 1)
    assert mod.month_range(dt, dt) == [dt]


def test_month_range_empty_when_start_after_end() -> None:
    assert mod.month_range(datetime(2026, 3, 1), datetime(2026, 1, 1)) == []


# ---------------------------------------------------------------------------
# safe_float
# ---------------------------------------------------------------------------


def test_safe_float_numeric_string() -> None:
    assert mod.safe_float("1234") == 1234.0


def test_safe_float_comma_formatted() -> None:
    assert mod.safe_float("1,234.56") == pytest.approx(1234.56)


def test_safe_float_blank() -> None:
    assert mod.safe_float("") is None


def test_safe_float_na() -> None:
    assert mod.safe_float(float("nan")) is None


def test_safe_float_non_numeric() -> None:
    assert mod.safe_float("N/A") is None


# ---------------------------------------------------------------------------
# normalise_route
# ---------------------------------------------------------------------------


def test_normalise_route_strips_trailing_dot_zero() -> None:
    assert mod.normalise_route("610.0") == "610"


def test_normalise_route_trims_spaces() -> None:
    assert mod.normalise_route("  101  ") == "101"


def test_normalise_route_uppercases() -> None:
    assert mod.normalise_route("abc") == "ABC"


# ---------------------------------------------------------------------------
# normalise_service_period
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("weekday", "Weekday"),
        ("wkday", "Weekday"),
        ("wkdy", "Weekday"),
        ("Weekday", "Weekday"),
        ("sat", "Saturday"),
        ("Saturday", "Saturday"),
        ("sun", "Sunday"),
        ("Sunday", "Sunday"),
        ("unknown", "unknown"),  # passthrough for unrecognised values
    ],
)
def test_normalise_service_period(raw: str, expected: str) -> None:
    assert mod.normalise_service_period(raw) == expected


# ---------------------------------------------------------------------------
# normalise_columns
# ---------------------------------------------------------------------------


def test_normalise_columns_uppercases_and_underscores() -> None:
    df = pd.DataFrame({"Route Name": [1], "service period": [2]})
    result = mod.normalise_columns(df)
    assert list(result.columns) == ["ROUTE_NAME", "SERVICE_PERIOD"]


def test_normalise_columns_strips_leading_trailing_whitespace() -> None:
    df = pd.DataFrame({"  MTH BOARD  ": [5]})
    result = mod.normalise_columns(df)
    assert "MTH_BOARD" in result.columns


# ---------------------------------------------------------------------------
# read_month_workbook
# ---------------------------------------------------------------------------


def test_read_month_workbook_converts_numbers_under_unnormalised_headers(tmp_path: Path) -> None:
    path = tmp_path / "Jan 2026.xlsx"
    pd.DataFrame(
        {
            "Route Name": ["101", "101"],
            "Service Period": ["Weekday", "Weekday"],
            "Mth Board": ["1,000", "2,000"],
            "Days": ["10", "n/a"],
        }
    ).to_excel(path, index=False)

    df = mod.read_month_workbook("Jan-2026", path)

    assert df["MTH_BOARD"].tolist() == [1000.0, 2000.0]
    assert df["DAYS"].iloc[0] == 10.0
    assert pd.isna(df["DAYS"].iloc[1])


# ---------------------------------------------------------------------------
# aggregate_monthly_long
# ---------------------------------------------------------------------------


def test_aggregate_monthly_long_basic(fixture_df: pd.DataFrame) -> None:
    dt_dec = datetime(2025, 12, 1)
    raw = fixture_df[
        (fixture_df["MTH_YR"] == "December 2025") & fixture_df["ROUTE_NAME"].isin([101, 202])
    ].copy()
    raw["ROUTE_NAME"] = raw["ROUTE_NAME"].astype(str)
    raw["SERVICE_PERIOD"] = raw["SERVICE_PERIOD"].apply(mod.normalise_service_period)
    raw["period"] = "Dec-2025"
    raw["period_dt"] = dt_dec

    with (
        patch.object(mod, "ROUTES", ["101", "202"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt_dec])

    assert len(monthly_long) == 6  # 2 routes × 3 service periods
    assert ("101", dt_dec, "Weekday") in observed_keys
    assert ("202", dt_dec, "Saturday") in observed_keys


def test_aggregate_monthly_long_empty_raw_returns_na_grid() -> None:
    dt = datetime(2026, 1, 1)
    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(pd.DataFrame(), [dt])

    assert len(monthly_long) == 1
    assert observed_keys == set()
    assert pd.isna(monthly_long.iloc[0]["mth_board"])


def test_aggregate_monthly_long_computes_daily_avg(fixture_df: pd.DataFrame) -> None:
    dt_dec = datetime(2025, 12, 1)
    raw = fixture_df[
        (fixture_df["MTH_YR"] == "December 2025") & (fixture_df["ROUTE_NAME"] == 101)
    ].copy()
    raw["ROUTE_NAME"] = "101"
    raw["SERVICE_PERIOD"] = raw["SERVICE_PERIOD"].apply(mod.normalise_service_period)
    raw["period"] = "Dec-2025"
    raw["period_dt"] = dt_dec

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, _ = mod.aggregate_monthly_long(raw, [dt_dec])

    wd = monthly_long[
        (monthly_long["route"] == "101") & (monthly_long["service_period"] == "Weekday")
    ]
    assert not wd.empty
    # Fixture: MTH_BOARD=6278, DAYS=22
    assert float(wd["daily_avg"].iloc[0]) == pytest.approx(6278 / 22, rel=1e-3)


def _weekday_rows(rows: list[tuple[str, float | None, float | None]]) -> pd.DataFrame:
    """Build Jan-2026 Weekday raw rows from (route, boardings, days)."""
    df = pd.DataFrame(rows, columns=["ROUTE_NAME", "MTH_BOARD", "DAYS"])
    df["SERVICE_PERIOD"] = "Weekday"
    df["period"] = "Jan-2026"
    df["period_dt"] = datetime(2026, 1, 1)
    return df


def test_aggregate_monthly_long_keeps_all_blank_entry_blank() -> None:
    dt = datetime(2026, 1, 1)
    raw = _weekday_rows([("101", None, None), ("101", None, None)])

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})

    assert pd.isna(monthly_long["mth_board"].iloc[0])
    assert pd.isna(monthly_long["days"].iloc[0])
    assert flags["flag"].tolist() == ["missing_entry"]


# ---------------------------------------------------------------------------
# flag_outages
# ---------------------------------------------------------------------------


def test_flag_outages_zero_ridership_nonzero_days(fixture_df: pd.DataFrame) -> None:
    """Route 303, Dec-2025, Weekday has MTH_BOARD=0 and DAYS=22 in the fixture."""
    dt_dec = datetime(2025, 12, 1)
    raw = fixture_df[fixture_df["MTH_YR"] == "December 2025"].copy()
    raw["ROUTE_NAME"] = raw["ROUTE_NAME"].astype(str)
    raw["SERVICE_PERIOD"] = raw["SERVICE_PERIOD"].apply(mod.normalise_service_period)
    raw["period"] = "Dec-2025"
    raw["period_dt"] = dt_dec

    with (
        patch.object(mod, "ROUTES", ["101", "202", "303"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt_dec])
        flags = mod.flag_outages(monthly_long, [dt_dec], observed_keys, {dt_dec})

    zero_flags = flags[flags["flag"] == "zero_ridership_nonzero_days"]
    assert any(
        r == "303" and p == "Dec-2025" and sp == "Weekday"
        for r, p, sp in zip(zero_flags["route"], zero_flags["period"], zero_flags["service_period"])
    )


def test_flag_outages_zero_days(fixture_df: pd.DataFrame) -> None:
    """Route 404, Feb-2026, Sunday has DAYS=0 in the fixture."""
    dt_feb = datetime(2026, 2, 1)
    raw = fixture_df[fixture_df["MTH_YR"] == "February 2026"].copy()
    raw["ROUTE_NAME"] = raw["ROUTE_NAME"].astype(str)
    raw["SERVICE_PERIOD"] = raw["SERVICE_PERIOD"].apply(mod.normalise_service_period)
    raw["period"] = "Feb-2026"
    raw["period_dt"] = dt_feb

    with (
        patch.object(mod, "ROUTES", ["404"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt_feb])
        flags = mod.flag_outages(monthly_long, [dt_feb], observed_keys, {dt_feb})

    zero_day_flags = flags[flags["flag"] == "zero_days"]
    assert any(
        r == "404" and sp == "Sunday"
        for r, sp in zip(zero_day_flags["route"], zero_day_flags["service_period"])
    )


def test_flag_outages_missing_service_period() -> None:
    dt = datetime(2026, 1, 1)
    raw = pd.DataFrame(
        {
            "ROUTE_NAME": ["101"],
            "SERVICE_PERIOD": ["Weekday"],
            "MTH_BOARD": [5000.0],
            "DAYS": [21.0],
            "period": ["Jan-2026"],
            "period_dt": [dt],
        }
    )

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})

    missing = flags[flags["flag"] == "missing_service_period"]
    missing_sps = set(zip(missing["route"], missing["service_period"]))
    assert ("101", "Saturday") in missing_sps
    assert ("101", "Sunday") in missing_sps


def test_flag_outages_clean_data_no_flags() -> None:
    dt = datetime(2026, 1, 1)
    raw = pd.DataFrame(
        {
            "ROUTE_NAME": ["101", "101", "101"],
            "SERVICE_PERIOD": ["Weekday", "Saturday", "Sunday"],
            "MTH_BOARD": [5000.0, 800.0, 600.0],
            "DAYS": [21.0, 5.0, 4.0],
            "period": ["Jan-2026"] * 3,
            "period_dt": [dt] * 3,
        }
    )

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})

    assert flags.empty


def test_flag_outages_flags_partly_blank_entry_and_excludes_it_from_yoy() -> None:
    # Two schedule rows for the month; the second has no boardings, so the sum
    # understates the month.
    dt = datetime(2026, 1, 1)
    raw = _weekday_rows([("101", 1000.0, 10.0), ("101", None, 12.0)])

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})

    assert monthly_long["missing_value_rows"].iloc[0] == 1
    assert flags["flag"].tolist() == ["incomplete_entry"]
    assert pd.isna(mod.clean_daily_avg(monthly_long, flags)["daily_avg"].iloc[0])


@pytest.mark.parametrize(
    "board,days,flag",
    [(-50.0, 21.0, "negative_boardings"), (500.0, -1.0, "negative_days")],
)
def test_flag_outages_flags_negative_values(board: float, days: float, flag: str) -> None:
    dt = datetime(2026, 1, 1)
    raw = _weekday_rows([("101", board, days)])

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})

    assert flags["flag"].tolist() == [flag]


# ---------------------------------------------------------------------------
# apply_manual_fixes
# ---------------------------------------------------------------------------


def test_manual_fix_of_missing_entry_clears_its_flag_and_keeps_its_average() -> None:
    dt = datetime(2026, 1, 1)
    raw = _weekday_rows([("101", 5000.0, 21.0)])

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday"]),
        patch.object(mod, "PROMPT_FOR_FIXES", True),
        patch("builtins.input", side_effect=["800", "4"]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})
        monthly_long, fixed_keys = mod.apply_manual_fixes(monthly_long, flags)
        flags = mod.flag_outages(monthly_long, [dt], observed_keys | fixed_keys, {dt})

    assert fixed_keys == {("101", dt, "Saturday")}
    assert flags.empty
    cleaned = mod.clean_daily_avg(monthly_long, flags)
    sat = cleaned[cleaned["service_period"] == "Saturday"]
    assert float(sat["daily_avg"].iloc[0]) == pytest.approx(200.0)


def test_manual_fix_skipped_entry_stays_flagged() -> None:
    dt = datetime(2026, 1, 1)
    raw = _weekday_rows([("101", 1000.0, 10.0), ("101", None, 12.0)])

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday"]),
        patch.object(mod, "PROMPT_FOR_FIXES", True),
        patch("builtins.input", side_effect=["", ""]),
    ):
        monthly_long, observed_keys = mod.aggregate_monthly_long(raw, [dt])
        flags = mod.flag_outages(monthly_long, [dt], observed_keys, {dt})
        monthly_long, fixed_keys = mod.apply_manual_fixes(monthly_long, flags)
        flags = mod.flag_outages(monthly_long, [dt], observed_keys | fixed_keys, {dt})

    assert fixed_keys == set()
    assert flags["flag"].tolist() == ["incomplete_entry"]


# ---------------------------------------------------------------------------
# to_wide
# ---------------------------------------------------------------------------


def test_to_wide_has_expected_columns() -> None:
    dt = datetime(2026, 1, 1)
    monthly_long = pd.DataFrame(
        {
            "route": ["101"] * 3,
            "period_dt": [dt] * 3,
            "period": ["Jan-2026"] * 3,
            "service_period": ["Weekday", "Saturday", "Sunday"],
            "mth_board": [5000.0, 800.0, 600.0],
            "daily_avg": [238.1, 160.0, 150.0],
        }
    )

    wide = mod.to_wide(monthly_long)

    expected_cols = {
        "route",
        "period_dt",
        "period",
        "weekday_total",
        "saturday_total",
        "sunday_total",
        "weekday_avg",
        "saturday_avg",
        "sunday_avg",
    }
    assert expected_cols.issubset(set(wide.columns))


def test_to_wide_one_row_per_route_month() -> None:
    dt_dec = datetime(2025, 12, 1)
    dt_jan = datetime(2026, 1, 1)
    monthly_long = pd.DataFrame(
        {
            "route": ["101"] * 6,
            "period_dt": [dt_dec] * 3 + [dt_jan] * 3,
            "period": ["Dec-2025"] * 3 + ["Jan-2026"] * 3,
            "service_period": ["Weekday", "Saturday", "Sunday"] * 2,
            "mth_board": [6278.0, 575.0, 556.0, 6115.0, 734.0, 454.0],
            "daily_avg": [285.4, 143.8, 111.2, 291.2, 146.8, 113.5],
        }
    )

    wide = mod.to_wide(monthly_long)

    assert len(wide) == 2
    assert list(wide["period"]) == ["Dec-2025", "Jan-2026"]


def test_to_wide_values_match_long(fixture_df: pd.DataFrame) -> None:
    dt_dec = datetime(2025, 12, 1)
    raw = fixture_df[
        (fixture_df["MTH_YR"] == "December 2025") & (fixture_df["ROUTE_NAME"] == 101)
    ].copy()
    raw["ROUTE_NAME"] = "101"
    raw["SERVICE_PERIOD"] = raw["SERVICE_PERIOD"].apply(mod.normalise_service_period)
    raw["period"] = "Dec-2025"
    raw["period_dt"] = dt_dec

    with (
        patch.object(mod, "ROUTES", ["101"]),
        patch.object(mod, "SERVICE_PERIODS", ["Weekday", "Saturday", "Sunday"]),
    ):
        monthly_long, _ = mod.aggregate_monthly_long(raw, [dt_dec])

    wide = mod.to_wide(monthly_long)

    assert wide["weekday_total"].iloc[0] == pytest.approx(6278.0)
    assert wide["saturday_total"].iloc[0] == pytest.approx(575.0)
    assert wide["sunday_total"].iloc[0] == pytest.approx(556.0)


def test_to_wide_keeps_wholly_missing_month() -> None:
    months = [datetime(2026, 1, 1), datetime(2026, 2, 1), datetime(2026, 3, 1)]
    monthly_long = pd.DataFrame(
        {
            "route": ["101"] * 3,
            "period_dt": months,
            "period": ["Jan-2026", "Feb-2026", "Mar-2026"],
            "service_period": ["Weekday"] * 3,
            "mth_board": [1000.0, None, 1100.0],
            "daily_avg": [50.0, None, 52.4],
        }
    )

    wide = mod.to_wide(monthly_long)

    assert list(wide["period"]) == ["Jan-2026", "Feb-2026", "Mar-2026"]
    assert pd.isna(wide["weekday_total"].iloc[1])
    assert pd.isna(wide["weekday_avg"].iloc[1])


# ---------------------------------------------------------------------------
# compute_systemwide_perday_by_sp
# ---------------------------------------------------------------------------


def _raw_rows(period: str, rows: list[tuple[str, str, float | None, float]]) -> pd.DataFrame:
    """Build raw_all-shaped rows from (route, service_period, boardings, days)."""
    df = pd.DataFrame(rows, columns=["ROUTE_NAME", "SERVICE_PERIOD", "MTH_BOARD", "DAYS"])
    df["period"] = period
    df["period_dt"] = mod.parse_month(period)
    return df


def test_systemwide_perday_divides_by_month_service_days() -> None:
    # Four routes carry the same weekday ridership both years; two new low-ridership
    # routes start in Jul-2025. Systemwide boardings per weekday rise 2,800 -> 3,000,
    # whereas boardings per route-day would fall 700 -> 500.
    base = [("101", 1000.0), ("202", 800.0), ("303", 600.0), ("404", 400.0)]
    jul24 = _raw_rows("Jul-2024", [(r, "Weekday", per_day * 23, 23.0) for r, per_day in base])
    jul25 = _raw_rows(
        "Jul-2025",
        [
            (r, "Weekday", per_day * 23, 23.0)
            for r, per_day in [*base, ("505", 100.0), ("606", 100.0)]
        ],
    )

    result = mod.compute_systemwide_perday_by_sp(pd.concat([jul24, jul25], ignore_index=True), {})

    weekday = result["Weekday"]
    assert weekday[datetime(2024, 7, 1)] == pytest.approx(2800.0)
    assert weekday[datetime(2025, 7, 1)] == pytest.approx(3000.0)
    months = mod.month_range(datetime(2024, 7, 1), datetime(2025, 7, 1))
    yoy = mod.monthly_yoy_pct(weekday, months)
    assert yoy[datetime(2025, 7, 1)] == pytest.approx((3000 / 2800 - 1) * 100)


def test_systemwide_perday_counts_partial_month_route_in_proportion() -> None:
    # Route 303 ran 10 of the month's 20 weekdays: its boardings count toward the
    # 20-day month instead of adding 10 route-days to the denominator.
    raw = _raw_rows(
        "Jul-2024",
        [
            ("101", "Weekday", 4000.0, 20.0),
            ("202", "Weekday", 2000.0, 20.0),
            ("303", "Weekday", 1000.0, 10.0),
        ],
    )
    result = mod.compute_systemwide_perday_by_sp(raw, {})
    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(7000 / 20)


def test_systemwide_perday_subtracts_weekday_holidays_once() -> None:
    raw = _raw_rows(
        "Jul-2024",
        [
            ("101", "Weekday", 2300.0, 23.0),
            ("202", "Weekday", 4600.0, 23.0),
            ("101", "Saturday", 400.0, 4.0),
            ("202", "Saturday", 800.0, 4.0),
        ],
    )
    result = mod.compute_systemwide_perday_by_sp(raw, {"Jul-2024": 1})
    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(6900 / 22)
    assert result["Saturday"][datetime(2024, 7, 1)] == pytest.approx(1200 / 4)


def test_systemwide_perday_tie_in_service_days_goes_to_larger_count() -> None:
    raw = _raw_rows(
        "Jul-2024",
        [("101", "Weekday", 2000.0, 20.0), ("202", "Weekday", 1000.0, 10.0)],
    )
    result = mod.compute_systemwide_perday_by_sp(raw, {})
    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(3000 / 20)


def test_systemwide_perday_excludes_total_rows() -> None:
    raw = _raw_rows(
        "Jul-2024",
        [
            ("101", "Weekday", 2000.0, 20.0),
            ("202", "Weekday", 4000.0, 20.0),
            ("TOTAL", "Weekday", 6000.0, 20.0),
        ],
    )
    result = mod.compute_systemwide_perday_by_sp(raw, {})
    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(6000 / 20)


@pytest.mark.parametrize(
    "board,days",
    [(0.0, 20.0), (None, 20.0), (-10.0, 20.0)],
    ids=["zero_boardings", "blank_boardings", "negative_boardings"],
)
def test_systemwide_perday_leaves_out_flagged_route_and_warns(
    board: float | None, days: float, caplog: pytest.LogCaptureFixture
) -> None:
    raw = _raw_rows(
        "Jul-2024",
        [("101", "Weekday", 2000.0, 20.0), ("202", "Weekday", board, days)],
    )

    with caplog.at_level(logging.WARNING):
        result = mod.compute_systemwide_perday_by_sp(raw, {})

    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(2000 / 20)
    assert "Systemwide Weekday Jul-2024" in caplog.text
    assert "202 (" in caplog.text


def test_systemwide_perday_skips_route_with_no_service() -> None:
    raw = _raw_rows(
        "Jul-2024",
        [("101", "Sunday", 400.0, 4.0), ("202", "Sunday", 0.0, 0.0)],
    )
    result = mod.compute_systemwide_perday_by_sp(raw, {})
    assert result["Sunday"][datetime(2024, 7, 1)] == pytest.approx(100.0)


def test_systemwide_perday_warns_on_interior_gap_but_not_route_start(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 202 reports Jul and Sep but not Aug (a gap); 303 starts in Aug (not a gap).
    raw = pd.concat(
        [
            _raw_rows(
                "Jul-2024", [("101", "Weekday", 2000.0, 20.0), ("202", "Weekday", 1000.0, 20.0)]
            ),
            _raw_rows(
                "Aug-2024", [("101", "Weekday", 2000.0, 20.0), ("303", "Weekday", 400.0, 20.0)]
            ),
            _raw_rows(
                "Sep-2024",
                [
                    ("101", "Weekday", 2000.0, 20.0),
                    ("202", "Weekday", 1000.0, 20.0),
                    ("303", "Weekday", 400.0, 20.0),
                ],
            ),
        ],
        ignore_index=True,
    )

    with caplog.at_level(logging.WARNING):
        weekday = mod.compute_systemwide_perday_by_sp(raw, {})["Weekday"]

    assert weekday[datetime(2024, 7, 1)] == pytest.approx(150.0)
    assert weekday[datetime(2024, 8, 1)] == pytest.approx(2400 / 20)
    assert weekday[datetime(2024, 9, 1)] == pytest.approx(170.0)
    warnings = [r.getMessage() for r in caplog.records]
    assert all("Weekday Aug-2024" in w for w in warnings)
    assert "202 (missing_service_period)" in warnings[0]
    # 202 carried 1000/3000 of boardings in Jul and 1000/3400 in Sep.
    assert "about 31.4% of systemwide boardings" in warnings[1]


@pytest.mark.parametrize("threshold,expect_share_warning", [(5.0, True), (50.0, False)])
def test_systemwide_perday_warns_when_missing_routes_carry_large_share(
    threshold: float, expect_share_warning: bool, caplog: pytest.LogCaptureFixture
) -> None:
    # 202 carries a third of boardings in Jul and Sep and is missing in Aug.
    both = [("101", "Weekday", 2000.0, 20.0), ("202", "Weekday", 1000.0, 20.0)]
    raw = pd.concat(
        [
            _raw_rows("Jul-2024", both),
            _raw_rows("Aug-2024", [("101", "Weekday", 2000.0, 20.0)]),
            _raw_rows("Sep-2024", both),
        ],
        ignore_index=True,
    )

    with (
        patch.object(mod, "SYSTEMWIDE_MISSING_SHARE_WARN_PCT", threshold),
        caplog.at_level(logging.WARNING),
    ):
        mod.compute_systemwide_perday_by_sp(raw, {})

    assert ("202 33.3%" in caplog.text) is expect_share_warning
    assert "202 (missing_service_period)" in caplog.text


def test_nearby_share_averages_nearest_month_on_each_side() -> None:
    history = pd.Series(
        [0.10, 0.20, 0.40],
        index=pd.DatetimeIndex([datetime(2024, 1, 1), datetime(2024, 3, 1), datetime(2024, 6, 1)]),
    )
    assert mod._nearby_share(history, datetime(2024, 4, 1)) == pytest.approx(0.30)
    assert mod._nearby_share(history, datetime(2024, 8, 1)) == pytest.approx(0.40)
    assert mod._nearby_share(None, datetime(2024, 4, 1)) is None


def test_systemwide_perday_uses_manual_fixes() -> None:
    raw = _raw_rows(
        "Jul-2024",
        [("101", "Weekday", 2000.0, 20.0), ("202", "Weekday", 0.0, 20.0)],
    )
    fixed = pd.DataFrame(
        {
            "route": ["202"],
            "period_dt": [datetime(2024, 7, 1)],
            "service_period": ["Weekday"],
            "mth_board": [1000.0],
            "days": [20.0],
        }
    )

    result = mod.compute_systemwide_perday_by_sp(raw, {}, fixed)

    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(3000 / 20)


def test_systemwide_perday_sums_schedule_rows_before_counting_service_days() -> None:
    # A mid-month pick splits every route into two schedule rows (10 + 12 days);
    # the month still has 22 service days, not 12.
    raw = _raw_rows(
        "Jul-2024",
        [
            ("101", "Weekday", 1000.0, 10.0),
            ("101", "Weekday", 1200.0, 12.0),
            ("202", "Weekday", 500.0, 10.0),
            ("202", "Weekday", 600.0, 12.0),
        ],
    )
    result = mod.compute_systemwide_perday_by_sp(raw, {})
    assert result["Weekday"][datetime(2024, 7, 1)] == pytest.approx(3300 / 22)


# ---------------------------------------------------------------------------
# Service change markers
# ---------------------------------------------------------------------------


def test_load_service_change_dates_reads_gtfs_service_change_dates_output(
    tmp_path: Path,
) -> None:
    # Written by the producing script's own table builder, so a change to its
    # CSV layout breaks this test.
    changes = [
        change_dates_mod.MergedChange(
            date(2024, 6, 9), "Service change", frozenset({"A"}), frozenset(), ("f1",), ()
        ),
        change_dates_mod.MergedChange(
            date(2025, 1, 12), "Service change", frozenset({"B"}), frozenset({"A"}), ("f2",), ()
        ),
        change_dates_mod.MergedChange(
            date(2025, 3, 30), "New service period", frozenset(), frozenset(), ("f3",), ()
        ),
    ]
    csv_path = tmp_path / "service_changes.csv"
    change_dates_mod.build_changes_table(changes).to_csv(csv_path, index=False)

    result = mod.load_service_change_dates(csv_path, datetime(2024, 7, 1), datetime(2025, 3, 1))

    # Jun-2024 is before the window; 30 Mar 2025 falls inside its last month.
    assert result == [datetime(2025, 1, 12), datetime(2025, 3, 30)]


def test_load_service_change_dates_none_draws_no_markers() -> None:
    assert mod.load_service_change_dates(None, datetime(2024, 1, 1), datetime(2025, 1, 1)) == []


def test_load_service_change_dates_warns_on_unreadable_or_wrong_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    wrong = tmp_path / "wrong.csv"
    wrong.write_text("date,notes\n2025-01-12,x\n")
    bounds = (datetime(2024, 1, 1), datetime(2025, 12, 1))

    with caplog.at_level(logging.WARNING):
        assert mod.load_service_change_dates(tmp_path / "missing.csv", *bounds) == []
        assert mod.load_service_change_dates(wrong, *bounds) == []

    assert "Could not read SERVICE_CHANGES_CSV" in caplog.text
    assert "no change_date column" in caplog.text


def test_load_service_change_dates_skips_unparseable_dates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    csv_path = tmp_path / "service_changes.csv"
    csv_path.write_text("change_date\n2025-01-12\n1/26/2025\n2025-01-12\n")

    with caplog.at_level(logging.WARNING):
        result = mod.load_service_change_dates(csv_path, datetime(2025, 1, 1), datetime(2025, 1, 1))

    assert result == [datetime(2025, 1, 12)]
    assert "1/26/2025" in caplog.text


def test_draw_service_changes_adds_one_line_per_date_and_one_legend_entry() -> None:
    fig, ax = plt.subplots()
    try:
        mod.draw_service_changes(ax, [datetime(2025, 1, 12), datetime(2025, 3, 30)])
        assert len(ax.lines) == 2
        assert ax.get_legend_handles_labels()[1] == ["GTFS service change"]
    finally:
        plt.close(fig)


# ---------------------------------------------------------------------------
# Stale outputs
# ---------------------------------------------------------------------------


def test_plot_route_change_removes_stale_chart_when_nothing_to_draw(tmp_path: Path) -> None:
    stale = tmp_path / "plots" / "yoy_percent_change.png"
    stale.parent.mkdir()
    stale.write_bytes(b"old")
    change = pd.DataFrame(
        {
            "period_dt": [datetime(2026, 1, 1)],
            "weekday_yoy_pct": [float("nan")],
            "weekday_yoy_rolling_pct": [float("nan")],
        }
    )

    with patch.object(mod, "SERVICE_PERIODS", ["Weekday"]):
        mod.plot_route_change(tmp_path, "101", change)

    assert not stale.exists()


def test_export_route_removes_stale_change_outputs_when_disabled(tmp_path: Path) -> None:
    route_dir = tmp_path / "route_101"
    (route_dir / "plots").mkdir(parents=True)
    stale_csv = route_dir / "yoy_percent_change.csv"
    stale_png = route_dir / "plots" / "yoy_percent_change.png"
    stale_csv.write_text("old")
    stale_png.write_bytes(b"old")
    dt = datetime(2026, 1, 1)
    monthly_long = pd.DataFrame(
        {
            "route": ["101"],
            "period_dt": [dt],
            "period": ["Jan-2026"],
            "service_period": ["Weekday"],
            "mth_board": [1000.0],
            "days": [20.0],
            "daily_avg": [50.0],
        }
    )
    flags = pd.DataFrame(columns=["route", "period", "service_period", "flag", "mth_board", "days"])

    with patch.object(mod, "OUTPUT_ROOT", tmp_path):
        mod.export_route("101", monthly_long, mod.to_wide(monthly_long), flags, None)

    assert not stale_csv.exists()
    assert not stale_png.exists()
    assert (route_dir / "plots" / "monthly_totals.png").exists()


# ---------------------------------------------------------------------------
# Integration: main() with mocked read_month_workbook
# ---------------------------------------------------------------------------


def test_main_integration(fixture_df: pd.DataFrame, tmp_path: Path) -> None:
    test_workbooks = {
        "Dec-2025": tmp_path / "dec.xlsx",
        "Jan-2026": tmp_path / "jan.xlsx",
        "Feb-2026": tmp_path / "feb.xlsx",
    }

    def mock_read_month_workbook(period: str, path: Path) -> pd.DataFrame:
        dt = datetime.strptime(period, "%b-%Y")
        fixture_month_str = dt.strftime("%B %Y")
        period_df = fixture_df[fixture_df["MTH_YR"] == fixture_month_str].copy()
        if period_df.empty:
            return pd.DataFrame()
        period_df["ROUTE_NAME"] = period_df["ROUTE_NAME"].apply(mod.normalise_route)
        period_df["SERVICE_PERIOD"] = period_df["SERVICE_PERIOD"].apply(
            mod.normalise_service_period
        )
        period_df["MTH_BOARD"] = pd.to_numeric(period_df["MTH_BOARD"], errors="coerce")
        period_df["DAYS"] = pd.to_numeric(period_df["DAYS"], errors="coerce")
        period_df["period"] = period
        period_df["period_dt"] = dt
        return period_df

    changes_csv = tmp_path / "service_changes.csv"
    changes_csv.write_text("change_date,change_type\n2026-01-12,Service change\n")

    with (
        patch.object(mod, "SERVICE_CHANGES_CSV", changes_csv),
        patch.object(mod, "draw_service_changes", wraps=mod.draw_service_changes) as draw,
        patch.object(mod, "discover_workbooks", return_value=mod.WorkbookScan(test_workbooks, [])),
        patch.object(mod, "START_MONTH", "Dec-2025"),
        patch.object(mod, "END_MONTH", "Feb-2026"),
        patch.object(mod, "ROUTES", ["101", "202"]),
        patch.object(mod, "DATA_ROOT", tmp_path),
        patch.object(mod, "OUTPUT_ROOT", tmp_path),
        patch.object(mod, "read_month_workbook", side_effect=mock_read_month_workbook),
    ):
        assert mod.main() == 0

    # Totals and averages plots for both routes marked the change date.
    assert draw.call_count == 4
    assert all(list(call.args[1]) == [datetime(2026, 1, 12)] for call in draw.call_args_list)

    # Only configured routes get output directories
    assert (tmp_path / "route_101").exists()
    assert (tmp_path / "route_202").exists()
    assert not (tmp_path / "route_303").exists()

    route_dir = tmp_path / "route_101"
    for fname in ("monthly_long.csv", "monthly_wide.csv", "outage_flags.csv"):
        assert (route_dir / fname).exists(), f"Missing {fname}"
    assert (route_dir / "plots" / "monthly_totals.png").exists()
    assert (route_dir / "plots" / "daily_averages.png").exists()

    # All three months present in monthly_long
    df_long = pd.read_csv(route_dir / "monthly_long.csv")
    assert {"Dec-2025", "Jan-2026", "Feb-2026"} == set(df_long["period"].unique())

    # One row per month in monthly_wide
    df_wide = pd.read_csv(route_dir / "monthly_wide.csv")
    assert len(df_wide) == 3

    # Combined outputs exist
    combined = tmp_path / "_combined"
    assert (combined / "all_routes_monthly_long.csv").exists()
    assert (combined / "all_routes_monthly_wide.csv").exists()
    assert (combined / "all_routes_outage_flags.csv").exists()


# ---------------------------------------------------------------------------
# Workbook discovery and reading safeguards
# ---------------------------------------------------------------------------


def _write_sheet(path: Path, frame: pd.DataFrame, sheet: str = "Sheet1") -> Path:
    frame.to_excel(path, sheet_name=sheet, index=False)
    return path


def _month_rows(**overrides: list[object]) -> pd.DataFrame:
    rows: dict[str, list[object]] = {
        "ROUTE_NAME": ["101"],
        "SERVICE_PERIOD": ["Weekday"],
        "MTH_BOARD": [1000],
        "DAYS": [20],
    }
    rows.update(overrides)
    return pd.DataFrame(rows)


def test_discover_workbooks_skips_unparseable_names_and_lock_files(tmp_path: Path) -> None:
    for name in ("ntd_2024_jan.xlsx", "Feb 2024.xlsx", "summary.xlsx", "~$ntd_2024_mar.xlsx"):
        (tmp_path / name).write_bytes(b"")
    scan = mod.discover_workbooks(tmp_path)
    assert scan.workbooks == {
        "Jan-2024": tmp_path / "ntd_2024_jan.xlsx",
        "Feb-2024": tmp_path / "Feb 2024.xlsx",
    }
    assert scan.skipped == [tmp_path / "summary.xlsx"]


def test_discover_workbooks_stops_when_two_files_name_one_month(tmp_path: Path) -> None:
    for name in ("Ridership May 2024.xlsx", "Ridership May 2024 (revised).xlsx", "Jun 2024.xlsx"):
        (tmp_path / name).write_bytes(b"")
    with pytest.raises(mod.WorkbookError, match=r"May-2024: .*\(revised\)\.xlsx, .*May 2024\.xlsx"):
        mod.discover_workbooks(tmp_path)


def test_read_month_workbook_stops_on_several_sheets_unless_one_is_named(tmp_path: Path) -> None:
    path = tmp_path / "Jan 2024.xlsx"
    with pd.ExcelWriter(path) as xw:
        _month_rows().to_excel(xw, sheet_name="Ridership", index=False)
        pd.DataFrame({"note": ["x"]}).to_excel(xw, sheet_name="Notes", index=False)
    with pytest.raises(mod.WorkbookError, match="2 sheets"):
        mod.read_month_workbook("Jan-2024", path)
    with patch.object(mod, "WORKBOOK_SHEET", "Ridership"):
        assert mod.read_month_workbook("Jan-2024", path)["MTH_BOARD"].tolist() == [1000.0]
    with (
        patch.object(mod, "WORKBOOK_SHEET", "Data"),
        pytest.raises(mod.WorkbookError, match="no sheet 'Data'"),
    ):
        mod.read_month_workbook("Jan-2024", path)


def test_read_month_workbook_stops_on_missing_required_column(tmp_path: Path) -> None:
    path = _write_sheet(tmp_path / "Jan 2024.xlsx", _month_rows().drop(columns="DAYS"))
    with pytest.raises(mod.WorkbookError, match="lacks required column.*DAYS"):
        mod.read_month_workbook("Jan-2024", path)


def test_read_month_workbook_stops_on_unreadable_file(tmp_path: Path) -> None:
    path = tmp_path / "Jan 2024.xlsx"
    path.write_text("not a workbook")
    with pytest.raises(mod.WorkbookError, match="could not be read"):
        mod.read_month_workbook("Jan-2024", path)


@pytest.mark.parametrize("mth_yr", ["February 2024", datetime(2024, 2, 1)])
def test_read_month_workbook_stops_when_mth_yr_names_another_month(
    tmp_path: Path, mth_yr: object
) -> None:
    path = _write_sheet(tmp_path / "Jan 2024.xlsx", _month_rows(MTH_YR=[mth_yr]))
    with pytest.raises(mod.WorkbookError, match="name says Jan-2024 but its MTH_YR.*Feb-2024"):
        mod.read_month_workbook("Jan-2024", path)


def test_read_month_workbook_accepts_matching_and_warns_on_unread_mth_yr(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _write_sheet(tmp_path / "Jan 2024.xlsx", _month_rows(MTH_YR=["January 2024"]))
    assert len(mod.read_month_workbook("Jan-2024", path)) == 1
    path = _write_sheet(tmp_path / "Jan 2024.xlsx", _month_rows(MTH_YR=["01/2024"]))
    with caplog.at_level(logging.WARNING):
        assert len(mod.read_month_workbook("Jan-2024", path)) == 1
    assert "'01/2024' name no month" in caplog.text


def test_read_month_workbook_drops_blank_route_rows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rows = _month_rows(
        ROUTE_NAME=[101, None, " "],
        SERVICE_PERIOD=["Weekday"] * 3,
        MTH_BOARD=[2200, 50, 0],
        DAYS=[22] * 3,
    )
    path = _write_sheet(tmp_path / "Jul 2024.xlsx", rows)
    with caplog.at_level(logging.WARNING):
        df = mod.read_month_workbook("Jul-2024", path)
    assert df["ROUTE_NAME"].tolist() == ["101"]
    assert "dropped 2 row(s) with a blank ROUTE_NAME" in caplog.text


def test_load_raw_blanks_optional_columns_a_workbook_lacks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    jan = _write_sheet(tmp_path / "Jan 2024.xlsx", _month_rows(MTH_REV_HOURS=["50"]))
    feb = _write_sheet(tmp_path / "Feb 2024.xlsx", _month_rows())
    with caplog.at_level(logging.WARNING):
        raw = mod.load_raw({"Jan-2024": jan, "Feb-2024": feb}, ["Jan-2024", "Feb-2024"])
    assert set(mod.OPTIONAL_COLS) <= set(raw.columns)
    assert raw["MTH_REV_HOURS"].iloc[0] == 50.0
    assert pd.isna(raw["MTH_REV_HOURS"].iloc[1])
    assert "MTH_REV_HOURS is missing from 1 workbook(s) (Feb-2024)" in caplog.text
    assert "ASCH_TRIPS is missing from 2 workbook(s) (Jan-2024, Feb-2024)" in caplog.text


# ---------------------------------------------------------------------------
# Settings: list files, routes, holidays, time windows, decline exclusions
# ---------------------------------------------------------------------------


def test_read_list_file_skips_comments_and_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "routes.txt"
    path.write_text("# trend routes\n101\n\n 202  # inline comment\n", encoding="utf-8")
    assert mod.read_list_file(str(path), "ROUTES_FILE") == ["101", "202"]
    assert mod.read_list_file(None, "ROUTES_FILE") == []
    assert mod.read_list_file("  ", "ROUTES_FILE") == []


def test_read_list_file_stops_on_missing_file(tmp_path: Path) -> None:
    with pytest.raises(mod.SettingsError, match="ROUTES_FILE .* cannot be read"):
        mod.read_list_file(str(tmp_path / "missing.txt"), "ROUTES_FILE")


def test_resolve_routes_unions_normalises_and_dedupes(tmp_path: Path) -> None:
    path = tmp_path / "routes.txt"
    path.write_text("202\n303.0\n101\n", encoding="utf-8")
    with patch.object(mod, "ROUTES", ["101", " 202 "]), patch.object(mod, "ROUTES_FILE", str(path)):
        assert mod.resolve_routes() == ["101", "202", "303"]


def test_resolve_holidays_unions_and_counts_each_date_once(tmp_path: Path) -> None:
    path = tmp_path / "holidays.txt"
    path.write_text("# Optional additional Holiday dates\n2024-07-04\n2024-11-28\n", "utf-8")
    with (
        patch.object(mod, "HOLIDAYS", [datetime(2024, 7, 4)]),
        patch.object(mod, "HOLIDAYS_FILE", str(path)),
    ):
        holidays = mod.resolve_holidays()
    assert holidays == [datetime(2024, 7, 4), datetime(2024, 11, 28)]
    assert mod.weekday_holiday_counts(holidays) == {"Jul-2024": 1, "Nov-2024": 1}


def test_resolve_holidays_rejects_a_bad_date(tmp_path: Path) -> None:
    path = tmp_path / "holidays.txt"
    path.write_text("07/04/2024\n", encoding="utf-8")
    with (
        patch.object(mod, "HOLIDAYS_FILE", str(path)),
        pytest.raises(mod.SettingsError, match="'07/04/2024'; use YYYY-MM-DD"),
    ):
        mod.resolve_holidays()


def test_parse_time_windows_reads_whole_month_spans() -> None:
    assert mod.parse_time_windows({"FY25": ("2024-07-01", "2025-06-30")}) == [
        mod.TimeWindow("FY25", datetime(2024, 7, 1), datetime(2025, 6, 30))
    ]


@pytest.mark.parametrize(
    "windows",
    [
        {"../FY25": ("2024-07-01", "2025-06-30")},
        {"CON": ("2024-07-01", "2025-06-30")},
        {"route_101": ("2024-07-01", "2025-06-30")},
        {"FY25": ("2024-07-01", "2025-06-30"), "fy25": ("2024-07-01", "2025-06-30")},
        {"FY25": ("2024-07-02", "2025-06-30")},
        {"FY25": ("2024-07-01", "2025-06-29")},
        {"FY25": ("2025-07-01", "2024-06-30")},
        {"FY25": ("2024-07-01",)},
        {"FY25": ("07/01/2024", "2025-06-30")},
    ],
)
def test_parse_time_windows_rejects_unsafe_or_partial_windows(windows: dict) -> None:
    with pytest.raises(mod.SettingsError):
        mod.parse_time_windows(windows)


def test_parse_decline_exclusions() -> None:
    assert mod.parse_decline_exclusions({"Mar-2025": "*", "jun-2025": ["101", "202.0"]}) == {
        "Mar-2025": "*",
        "Jun-2025": frozenset({"101", "202"}),
    }
    for bad in ({"March 2025": "*"}, {"Mar-2025": "101"}, {"Mar-2025": []}):
        with pytest.raises(mod.SettingsError):
            mod.parse_decline_exclusions(bad)


# ---------------------------------------------------------------------------
# All-route tables: flags, derived columns, summaries
# ---------------------------------------------------------------------------


def _entry_rows(*rows: tuple[str, str, str, float | None, float | None]) -> pd.DataFrame:
    frame = pd.DataFrame(
        list(rows), columns=["ROUTE_NAME", "period", "SERVICE_PERIOD", "MTH_BOARD", "DAYS"]
    ).astype({"MTH_BOARD": float, "DAYS": float})
    frame["period_dt"] = [mod.parse_month(p) for p in frame["period"]]
    return frame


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


def test_safe_div_guards_zero_and_blank() -> None:
    assert mod.safe_div(10, 4) == 2.5
    assert mod.safe_div(1, 3, precision=3) == pytest.approx(0.333)
    assert mod.safe_div(10, 0) is None
    assert mod.safe_div(float("nan"), 4) is None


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


def test_calculate_derived_columns(single_row_df: pd.DataFrame) -> None:
    result = mod.calculate_derived_columns(single_row_df)
    row = result.iloc[0]
    assert row["TOTAL_TRIPS"] == pytest.approx(72 * 22)
    assert row["BOARDS_PER_HOUR"] == pytest.approx(round(6278 / 803, 1))
    assert row["MTH_REV_MILES"] == pytest.approx(520 * 22)
    assert row["PASSENGERS_PER_TRIP"] == pytest.approx(round(6278 / (72 * 22), 1))
    assert row["PASSENGERS_PER_MILE"] == pytest.approx(round(6278 / (520 * 22), 3))
    assert set(single_row_df.columns) == {
        "ASCH_TRIPS",
        "DAYS",
        "MTH_BOARD",
        "MTH_REV_HOURS",
        "REV_MILES",
    }


def test_calculate_derived_columns_zero_or_blank_hours_gives_nan(
    single_row_df: pd.DataFrame,
) -> None:
    for hours in (0.0, float("nan")):
        result = mod.calculate_derived_columns(single_row_df.assign(MTH_REV_HOURS=[hours]))
        assert pd.isna(result["BOARDS_PER_HOUR"].iloc[0])


def _route_rows(**overrides: list[object]) -> pd.DataFrame:
    """Two weekday months for route 101 and one for route 202."""
    base: dict[str, list[object]] = {
        "ROUTE_NAME": ["202", "101", "101"],
        "period": ["Jul-2024", "Jul-2024", "Aug-2024"],
        "SERVICE_PERIOD": ["Weekday"] * 3,
        "MTH_BOARD": [3000.0, 4400.0, 4400.0],
        "DAYS": [22.0, 22.0, 20.0],
        "MTH_REV_HOURS": [300.0, 400.0, 360.0],
        "MTH_PASS_MILES": [9000.0, 10000.0, 9000.0],
        "MTH_REV_MILES": [6000.0, 11000.0, 10000.0],
        "TOTAL_TRIPS": [600.0, 1000.0, 900.0],
    }
    base.update(overrides)
    return pd.DataFrame(base)


def test_route_level_summary_sums_by_route_and_sorts() -> None:
    result = mod.route_level_summary(_route_rows())
    assert result["ROUTE_NAME"].tolist() == ["101", "202"]
    row = result.iloc[0]
    assert row["MTH_BOARD"] == 8800.0
    assert row["DAYS"] == 42.0
    assert row["DAILY_AVG"] == pytest.approx(round(8800 / 42, 1))
    assert row["BOARDS_PER_HOUR"] == pytest.approx(round(8800 / 760, 1))
    assert "service_type" not in result.columns


def test_route_level_summary_leaves_a_column_no_workbook_had_blank() -> None:
    nan = float("nan")
    result = mod.route_level_summary(_route_rows(MTH_REV_HOURS=[nan, nan, nan]))
    assert result["MTH_REV_HOURS"].isna().all()
    assert result["BOARDS_PER_HOUR"].isna().all()


def test_with_weekday_ex_holiday_columns_adds_adjusted_columns() -> None:
    weekday_df = _route_rows()
    summary = mod.route_level_summary(weekday_df)
    # 3 weekday holidays across 101's two months → denominator 42 - 3 = 39.
    result = mod.with_weekday_ex_holiday_columns(
        summary, weekday_df, {"Jul-2024": 2, "Aug-2024": 1}
    )
    row = result[result["ROUTE_NAME"] == "101"].iloc[0]
    assert row["DAYS_EX_HOLIDAYS"] == pytest.approx(39.0)
    assert row["DAILY_AVG_EX_HOLIDAYS"] == pytest.approx(round(8800 / 39, 1))
    assert row["DAILY_AVG"] == pytest.approx(round(8800 / 42, 1))
    # Route 202 ran in July only.
    assert result.loc[result["ROUTE_NAME"] == "202", "DAYS_EX_HOLIDAYS"].iloc[0] == 20.0


@pytest.mark.parametrize("holiday_counts", [{}, {"Dec-2024": 2}])
def test_with_weekday_ex_holiday_columns_unchanged_without_holidays_in_range(
    holiday_counts: dict[str, int],
) -> None:
    weekday_df = _route_rows()
    summary = mod.route_level_summary(weekday_df)
    result = mod.with_weekday_ex_holiday_columns(summary, weekday_df, holiday_counts)
    assert "DAYS_EX_HOLIDAYS" not in result.columns


def test_summarize_service_days_uses_the_most_common_days() -> None:
    df = pd.DataFrame(
        {
            "period": ["Jul-2024"] * 5,
            "SERVICE_PERIOD": ["Weekday", "Weekday", "Weekday", "Saturday", "Sunday"],
            "DAYS": [22.0, 22.0, 10.0, 4.0, 5.0],
        }
    )
    result = mod.summarize_service_days(df, ["Jul-2024", "Aug-2024"], {"Jul-2024": 1})
    assert list(result.columns) == ["period", "Weekday", "Saturday", "Sunday", "Holidays"]
    assert result.iloc[0].tolist() == ["Jul-2024", 22, 4, 5, 1]
    assert result.iloc[1].tolist() == ["Aug-2024", 0, 0, 0, 0]


@pytest.mark.parametrize("days", [[10.0, 20.0], [20.0, 10.0]])
def test_summarize_service_days_tie_goes_to_larger_count(days: list[float]) -> None:
    df = pd.DataFrame({"period": ["Jul-2024"] * 2, "SERVICE_PERIOD": ["Weekday"] * 2, "DAYS": days})
    assert mod.summarize_service_days(df, ["Jul-2024"])["Weekday"].iloc[0] == 20


def _timeseries_input(routes: list[str], boards: list[float], days: list[float]) -> pd.DataFrame:
    n = len(routes)
    return pd.DataFrame(
        {
            "period": ["Jul-2024"] * n,
            "ROUTE_NAME": routes,
            "SERVICE_PERIOD": ["Weekday"] * n,
            "MTH_BOARD": boards,
            "DAYS": days,
            "MTH_REV_HOURS": [100.0] * n,
            "TOTAL_TRIPS": [200.0] * n,
            "MTH_REV_MILES": [400.0] * n,
        }
    )


def test_build_monthly_timeseries_route_rows() -> None:
    result = mod.build_monthly_timeseries(
        _timeseries_input(["101", "202"], [6600.0, 1000.0], [22.0, 22.0]), ["Jul-2024"]
    )
    assert list(result.columns) == mod._TIMESERIES_COLUMNS
    row = result[result["route"] == "101"].iloc[0]
    assert row["weekday_avg"] == pytest.approx(round(6600 / 22, 1))
    assert row["pph"] == pytest.approx(66.0)
    assert set(result["route"]) == {"101", "202", "SYSTEMWIDE"}


def test_build_monthly_timeseries_systemwide_avgs_divide_by_month_service_days() -> None:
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
    result = mod.build_monthly_timeseries(df, ["Jul-2024"])
    row = result[result["route"] == "SYSTEMWIDE"].iloc[0]
    assert row["weekday_avg"] == pytest.approx(6000 / 20)
    assert row["saturday_avg"] == pytest.approx(1200 / 4)
    assert row["sunday_avg"] == pytest.approx(800 / 4)


def test_build_monthly_timeseries_systemwide_counts_partial_route_and_drops_totals() -> None:
    # Route 303 ran 10 of the month's 20 weekdays: its boardings count toward the
    # 20-day month. The TOTAL row is left out by SYSTEMWIDE_EXCLUDE_ROUTES_REGEX.
    df = _timeseries_input(
        ["101", "202", "303", "TOTAL"], [4000.0, 2000.0, 1000.0, 7000.0], [20.0, 20.0, 10.0, 20.0]
    )
    result = mod.build_monthly_timeseries(df, ["Jul-2024"])
    row = result[result["route"] == "SYSTEMWIDE"].iloc[0]
    assert row["weekday_avg"] == pytest.approx(7000 / 20)
    assert row["total_ridership"] == 7000.0
    assert "TOTAL" in set(result["route"])  # still a row of its own


# ---------------------------------------------------------------------------
# Decline flags
# ---------------------------------------------------------------------------

# 14 consecutive months: Jan-2024 .. Feb-2025.
_TREND_PERIODS = [
    mod.format_month(m) for m in mod.month_range(datetime(2024, 1, 1), datetime(2025, 2, 1))
]


def _trend_df(vals: list[float], route: str = "101") -> pd.DataFrame:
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


def test_detect_negative_trends_flags_large_decline() -> None:
    # Baseline months 1-12 = 100, month 13 (prev) = 80, month 14 (latest) = 70
    result = mod.detect_negative_trends(_trend_df([100.0] * 12 + [80.0, 70.0]), _TREND_PERIODS, {})
    assert result[["route", "metric"]].to_records(index=False).tolist() == [("101", "weekday_avg")]
    baseline = (11 * 100.0 + 80.0) / 12  # the 12 months before the latest
    assert result["pct_change"].iloc[0] == pytest.approx(100 * (70.0 - baseline) / baseline)


def test_detect_negative_trends_no_flag_below_threshold() -> None:
    with patch.object(mod, "DECLINE_REQUIRE_TWO_MONTHS", False):
        result = mod.detect_negative_trends(_trend_df([100.0] * 13 + [95.0]), _TREND_PERIODS, {})
    assert result.empty


def test_detect_negative_trends_require_two_months_blocks_single_month_drop() -> None:
    df = _trend_df([100.0] * 13 + [70.0])
    assert mod.detect_negative_trends(df, _TREND_PERIODS, {}).empty
    with patch.object(mod, "DECLINE_REQUIRE_TWO_MONTHS", False):
        assert not mod.detect_negative_trends(df, _TREND_PERIODS, {}).empty


def test_detect_negative_trends_counts_missing_month_as_gap() -> None:
    # Without Jun-2024, the 12-month baseline still spans that calendar month, so
    # only 11 of its 12 months hold data and full coverage fails.
    df = _trend_df([100.0] * 12 + [80.0, 70.0])
    with patch.object(mod, "DECLINE_MIN_COVERAGE", 1.0):
        assert not mod.detect_negative_trends(df, _TREND_PERIODS, {}).empty
        gapped = df[df["period"] != "Jun-2024"]
        assert mod.detect_negative_trends(gapped, _TREND_PERIODS, {}).empty


@pytest.mark.parametrize("spec", ["*", frozenset({"101"})])
def test_detect_negative_trends_honours_exclusions(spec: object) -> None:
    df = _trend_df([100.0] * 12 + [80.0, 70.0])
    assert mod.detect_negative_trends(df, _TREND_PERIODS, {"Feb-2025": spec}).empty
    assert not mod.detect_negative_trends(df, _TREND_PERIODS, {"Feb-2025": frozenset({"9"})}).empty


def test_write_trend_log(tmp_path: Path) -> None:
    out = mod.write_trend_log(pd.DataFrame(), tmp_path)
    assert out == tmp_path / "NegativeTrendFlags.txt"
    assert "No negative trends" in out.read_text(encoding="utf-8")
    flags = pd.DataFrame(
        {
            "route": ["101"],
            "metric": ["weekday_avg"],
            "latest_value": [75.0],
            "baseline_mean": [100.0],
            "pct_change": [-25.0],
            "window_months": [12],
        }
    )
    content = mod.write_trend_log(flags, tmp_path).read_text(encoding="utf-8")
    assert "Route 101:" in content
    assert "weekday_avg ↓ 25.0%" in content


def test_slice_for_window_is_inclusive() -> None:
    df = pd.DataFrame({"period": ["Jun-2024", "Jul-2024", "Jun-2025", "Jul-2025"]})
    window = mod.TimeWindow("FY25", datetime(2024, 7, 1), datetime(2025, 6, 30))
    assert set(mod.slice_for_window(df, window)["period"]) == {"Jul-2024", "Jun-2025"}
    assert mod.slice_for_window(df.iloc[0:0], window).empty


# ---------------------------------------------------------------------------
# main(): all-route tables end to end
# ---------------------------------------------------------------------------


def _write_month_workbook(path: Path, boards_per_day: float) -> pd.DataFrame:
    rows = pd.DataFrame(
        [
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
            for service_period, days in (("Weekday", 22), ("Saturday", 4), ("Sunday", 5))
        ]
    )
    rows.to_excel(path, sheet_name="Sheet1", index=False)
    return rows


def _write_months(tmp_path: Path, *months: tuple[str, float]) -> Path:
    folder = tmp_path / "workbooks"
    folder.mkdir(exist_ok=True)
    for name, boards in months:
        _write_month_workbook(folder / f"ntd_{name}_2024.xlsx", boards)
    return folder


def _run_main(tmp_path: Path, **settings: object) -> int:
    values: dict[str, object] = {
        "DATA_ROOT": tmp_path / "workbooks",
        "OUTPUT_ROOT": tmp_path / "out",
        "START_MONTH": "",
        "END_MONTH": "",
        "ROUTES": ["101"],
        "ROUTES_FILE": None,
        "HOLIDAYS": [],
        "HOLIDAYS_FILE": None,
        "TIME_WINDOWS": {"FY25": ("2024-07-01", "2025-06-30")},
        "SERVICE_CHANGES_CSV": None,
        "PROMPT_FOR_FIXES": False,
    }
    values.update(settings)
    with ExitStack() as stack:
        for name, value in values.items():
            stack.enter_context(patch.object(mod, name, value))
        return mod.main()


def test_main_writes_all_route_tables_and_route_folders(tmp_path: Path) -> None:
    _write_months(tmp_path, ("jul", 100.0), ("aug", 90.0))
    holidays = tmp_path / "holidays.txt"
    holidays.write_text("2024-07-04\n", encoding="utf-8")
    assert _run_main(tmp_path, HOLIDAYS_FILE=str(holidays)) == 0

    out = tmp_path / "out"
    for name in (
        "DetailedAllPeriods_for_plotting.csv",
        "MonthlySheets.xlsx",
        "RouteLevelSummary_Combined.xlsx",
        "RouteLevelSummary_Weekday.xlsx",
        "RouteLevelSummary_Saturday.xlsx",
        "RouteLevelSummary_Sunday.xlsx",
        "NegativeTrendFlags.txt",
        "outage_flags.csv",
        "FY25/detailed_FY25_for_plotting.csv",
        "FY25/RouteLevelSummary_Combined.xlsx",
        "route_101/monthly_wide.csv",
        "_combined/all_routes_monthly_long.csv",
    ):
        assert (out / name).exists(), name
    assert not (out / "route_202").exists()
    assert not list(out.rglob("AggByServiceType*"))
    detail = pd.read_csv(out / "DetailedAllPeriods_for_plotting.csv")
    assert "period_dt" not in detail.columns
    assert len(detail) == 12
    assert list(pd.read_excel(out / "MonthlySheets.xlsx", sheet_name=None)) == [
        "Jul-2024",
        "Aug-2024",
    ]
    weekday = pd.read_excel(out / "RouteLevelSummary_Weekday.xlsx", dtype={"ROUTE_NAME": str})
    assert weekday["ROUTE_NAME"].tolist() == ["101", "202"]
    # Jul 4 2024 is a Thursday, so the weekday summary gains holiday-free columns.
    assert weekday["DAYS_EX_HOLIDAYS"].tolist() == [43, 43]
    log = (out / "ntd_route_trends_runlog.txt").read_text(encoding="utf-8")
    assert "Jul-2024: " in log and "ntd_jul_2024.xlsx" in log
    assert "Routes with their own folder (1): 101" in log
    assert "Holidays (1): 2024-07-04" in log
    assert "SERVICE-DAY COUNTS PER MONTH" in log


def test_main_flags_a_route_missing_between_reported_months(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = _write_months(tmp_path, ("jul", 100.0), ("aug", 90.0), ("sep", 95.0))
    rows = pd.read_excel(folder / "ntd_aug_2024.xlsx")
    sunday_202 = (rows["Route Name"] == 202) & (rows["Service Period"] == "Sunday")
    rows[~sunday_202].to_excel(folder / "ntd_aug_2024.xlsx", sheet_name="Sheet1", index=False)

    with caplog.at_level(logging.WARNING):
        assert _run_main(tmp_path) == 0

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
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = _write_months(tmp_path, ("jul", 100.0), ("aug", 90.0))
    aug = folder / "ntd_aug_2024.xlsx"
    rows = pd.read_excel(aug)
    rows["MTH_BOARD"] = rows["MTH_BOARD"].astype(float)
    sunday_202 = (rows["Route Name"] == 202) & (rows["Service Period"] == "Sunday")
    saturday_101 = (rows["Route Name"] == 101) & (rows["Service Period"] == "Saturday")
    rows.loc[sunday_202, "MTH_BOARD"] = 0.0
    rows.loc[saturday_101, "MTH_BOARD"] = float("nan")
    rows.to_excel(aug, sheet_name="Sheet1", index=False)

    with caplog.at_level(logging.WARNING):
        assert _run_main(tmp_path) == 0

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


def test_main_with_no_routes_writes_only_the_all_route_tables(tmp_path: Path) -> None:
    _write_months(tmp_path, ("jul", 100.0))
    assert _run_main(tmp_path, ROUTES=[]) == 0
    out = tmp_path / "out"
    assert (out / "RouteLevelSummary_Combined.xlsx").exists()
    assert not list(out.glob("route_*"))
    assert not (out / "_combined").exists()


def test_main_warns_about_routes_in_no_workbook(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_months(tmp_path, ("jul", 100.0))
    with caplog.at_level(logging.WARNING):
        assert _run_main(tmp_path, ROUTES=["101", "999"]) == 0
    assert "found in no workbook in range: 999" in caplog.text


def test_main_stops_on_two_workbooks_for_one_month(tmp_path: Path) -> None:
    folder = _write_months(tmp_path, ("jul", 100.0))
    _write_month_workbook(folder / "ntd_jul_2024 (revised).xlsx", 100.0)
    assert _run_main(tmp_path) == 1
    assert not (tmp_path / "out" / "RouteLevelSummary_Combined.xlsx").exists()


def test_main_stops_on_a_workbook_whose_mth_yr_disagrees(tmp_path: Path) -> None:
    folder = _write_months(tmp_path, ("jul", 100.0))
    rows = pd.read_excel(folder / "ntd_jul_2024.xlsx").assign(MTH_YR="August 2024")
    rows.to_excel(folder / "ntd_jul_2024.xlsx", sheet_name="Sheet1", index=False)
    assert _run_main(tmp_path) == 1


@pytest.mark.parametrize(
    "settings",
    [
        {"ROUTES_FILE": "missing_routes.txt"},
        {"TIME_WINDOWS": {"route_x": ("2024-07-01", "2024-07-31")}},
        {"EXCLUDE_FROM_DECLINE_FLAGS": {"Jul-2024": "101"}},
        {"DECLINE_MIN_COVERAGE": 0.0},
    ],
)
def test_main_returns_2_on_a_settings_error(tmp_path: Path, settings: dict) -> None:
    _write_months(tmp_path, ("jul", 100.0))
    assert _run_main(tmp_path, **settings) == 2
    assert not (tmp_path / "out").exists()
