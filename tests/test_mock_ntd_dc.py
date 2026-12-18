"""Tests that the mock NTD workbooks mesh with the mock GTFS editions.

tests/fixtures/ntd/mock_ntd_dc.zip is written by dev_tools/generate_mock_ntd.py from
tests/fixtures/gtfs/mock_gtfs_dc_archive.zip: one workbook per month from January 2024 to
December 2026, keyed by GTFS route_id, each month's service from its own year's feed.
It seeds a rise (route 40), a drop (route 10) and an outage (route 20) for the NTD
scripts' checks to find.
"""

from __future__ import annotations

import calendar
import csv
import io
import re
import zipfile
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

import scripts.ridership_tools.ntd_anchor_builder as anchor
import scripts.ridership_tools.ntd_monthly_summary as summary
import scripts.ridership_tools.ntd_monthly_trends_export as trends
from dev_tools import generate_mock_ntd as gen

FIXTURES = Path(__file__).parent / "fixtures"
NTD_ZIP = FIXTURES / "ntd" / "mock_ntd_dc.zip"
GTFS_ARCHIVE = FIXTURES / "gtfs" / "mock_gtfs_dc_archive.zip"
MONTHS = gen.iter_months((2024, 1), (2026, 12))
# Routes that run every weekday, by year: dc_2025 discontinues route 15 and starts route 40.
REGULAR_ROUTES = {
    2024: ("DC_R10", "DC_R15", "DC_R20", "DC_R30"),
    2025: ("DC_R10", "DC_R20", "DC_R30", "DC_R40"),
    2026: ("DC_R10", "DC_R20", "DC_R30", "DC_R40"),
}
ALL_REGULAR_ROUTES = sorted(set().union(*REGULAR_ROUTES.values()))


def _gtfs_table(year: int, name: str) -> list[dict[str, str]]:
    with zipfile.ZipFile(GTFS_ARCHIVE) as archive:
        with archive.open(f"dc_{year}/{name}") as handle:
            return list(csv.DictReader(io.TextIOWrapper(handle, encoding="utf-8-sig")))


def _date(text: str) -> date:
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


@pytest.fixture(scope="module")
def workbooks() -> dict[tuple[int, int], pd.DataFrame]:
    names = {gen.workbook_name(year, month): (year, month) for year, month in MONTHS}
    out = {}
    with zipfile.ZipFile(NTD_ZIP) as archive:
        for member in archive.namelist():
            name = Path(member).name
            frame = pd.read_excel(io.BytesIO(archive.read(member)), sheet_name=gen.SHEET_NAME)
            out[names[name]] = frame
    return out


@pytest.fixture(scope="module")
def ntd_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("ntd")
    with zipfile.ZipFile(NTD_ZIP) as archive:
        archive.extractall(root)
    return root / gen.ZIP_FOLDER


@pytest.fixture(scope="module")
def trends_combined(ntd_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("trends")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trends, "DATA_ROOT", ntd_dir)
        mp.setattr(trends, "OUTPUT_ROOT", out)
        mp.setattr(trends, "ROUTES", [*ALL_REGULAR_ROUTES, "DC_R50H"])
        mp.setattr(trends, "START_MONTH", "")
        mp.setattr(trends, "END_MONTH", "")
        mp.setattr(trends, "SERVICE_CHANGES_CSV", None)
        mp.setattr(trends, "PROMPT_FOR_FIXES", False)
        assert trends.main() == 0
    return out / "_combined"


def _rows(frame: pd.DataFrame, route: str, period: str) -> pd.DataFrame:
    return frame[(frame["ROUTE_NAME"] == route) & (frame["SERVICE_PERIOD"] == period)]


def test_one_workbook_per_month_named_for_its_month() -> None:
    with zipfile.ZipFile(NTD_ZIP) as archive:
        names = archive.namelist()
    assert names == [f"{gen.ZIP_FOLDER}/{gen.workbook_name(y, m)}" for y, m in MONTHS]
    # ntd_anchor_builder.py and ntd_monthly_trends_export.py read the month from the name.
    for (year, month), member in zip(MONTHS, names):
        expected = f"{calendar.month_abbr[month]}-{year}"
        assert anchor.parse_filename_period(Path(member).name) == expected
        assert trends.parse_filename_period(Path(member).name) is not None


def test_rows_are_labeled_with_their_month(workbooks: dict) -> None:
    for (year, month), frame in workbooks.items():
        assert set(frame["MTH_YR"]) == {f"{calendar.month_name[month]} {year}"}


def test_routes_are_route_ids_in_that_years_feed(workbooks: dict) -> None:
    for (year, _month), frame in workbooks.items():
        route_ids = {row["route_id"] for row in _gtfs_table(year, "routes.txt")}
        assert set(frame["ROUTE_NAME"]) <= route_ids


def test_columns_cover_what_the_ntd_scripts_read(workbooks: dict) -> None:
    needed = {
        *anchor.REQUIRED_COLS,
        *summary.REQUIRED_NUMERIC_COLS,
        *trends.REQUIRED_COLS,
        "ROUTE_NAME",
        "SERVICE_PERIOD",
    }
    for frame in workbooks.values():
        assert needed <= set(frame.columns)
        assert not frame[sorted(needed)].isna().any().any()


def test_weekday_days_leave_out_the_holidays_only_route_50h_runs(workbooks: dict) -> None:
    # Weekday service is removed on each holiday and holiday service (route 50H) added.
    for (year, month), frame in workbooks.items():
        removed = {
            _date(row["date"])
            for row in _gtfs_table(year, "calendar_dates.txt")
            if row["service_id"] == "weekday" and row["exception_type"] == "2"
        }
        holidays = {
            _date(row["date"])
            for row in _gtfs_table(year, "calendar_dates.txt")
            if row["service_id"] == "holiday" and row["exception_type"] == "1"
        }
        days = [date(year, month, d) for d in range(1, calendar.monthrange(year, month)[1] + 1)]
        weekdays = [d for d in days if d.weekday() < 5]
        expected = len([d for d in weekdays if d not in removed])
        for route in REGULAR_ROUTES[year]:
            assert _rows(frame, route, "Weekday")["DAYS"].tolist() == [expected], (year, month)
        holiday_days = len([d for d in weekdays if d in holidays])
        loop = _rows(frame, "DC_R50H", "Weekday")["DAYS"].tolist()
        assert loop == ([holiday_days] if holiday_days else [])


def test_service_changes_show_in_the_workbooks(workbooks: dict) -> None:
    # dc_2025 replaces route 15 with route 40, adds Sunday service, adds route 10's
    # weekday late-night tail and runs route 30 every 15 instead of 20 minutes.
    for (year, _month), frame in workbooks.items():
        assert set(frame["ROUTE_NAME"]) - {"DC_R50H"} == set(REGULAR_ROUTES[year])
        sundays = set(frame.loc[frame["SERVICE_PERIOD"] == "Sunday", "ROUTE_NAME"])
        assert sundays == (set() if year == 2024 else {"DC_R10", "DC_R30", "DC_R40"})
        # Route 20 is a weekday peak express.
        assert set(frame.loc[frame["ROUTE_NAME"] == "DC_R20", "SERVICE_PERIOD"]) == {"Weekday"}
    for route in ("DC_R10", "DC_R30"):
        trips_2024 = _rows(workbooks[(2024, 6)], route, "Weekday")["ASCH_TRIPS"].item()
        trips_2025 = _rows(workbooks[(2025, 6)], route, "Weekday")["ASCH_TRIPS"].item()
        assert trips_2025 > trips_2024, route


def test_monthly_totals_agree_with_daily_averages(workbooks: dict) -> None:
    for frame in workbooks.values():
        days = frame["DAYS"]
        # Both hours columns are rounded to 0.1, the daily one before it is multiplied.
        hours_gap = (frame["MTH_REV_HOURS"] - frame["REV_HOURS"] * days).abs()
        assert (hours_gap <= 0.05 * days + 0.051).all()
        assert ((frame["MTH_BOARD"] - frame["BOARD"] * days).abs() <= 0.5 * days).all()
        assert (frame["ALIGHT"] == frame["BOARD"]).all()


def test_fixture_matches_the_generator_output(workbooks: dict) -> None:
    frames = gen.generate(GTFS_ARCHIVE, (2024, 1), (2026, 12), gen.RANDOM_SEED)
    assert list(frames) == MONTHS
    for key, rows in frames.items():
        actual = pd.read_excel(io.BytesIO(gen.workbook_bytes(rows)), sheet_name=gen.SHEET_NAME)
        pd.testing.assert_frame_equal(actual, workbooks[key], obj=str(key))


def test_workbook_bytes_are_reproducible() -> None:
    rows = gen.generate(GTFS_ARCHIVE, (2026, 1), (2026, 1), gen.RANDOM_SEED)[(2026, 1)]
    assert gen.workbook_bytes(rows) == gen.workbook_bytes(rows)


def test_anchor_builder_reads_every_month_and_drops_the_outage(
    ntd_dir: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    args = ["--data-root", str(ntd_dir), "--output-dir", str(out), "--grain", "panel"]
    assert anchor.main(args) == 0
    result = pd.read_csv(out / "ntd_anchor.csv", dtype={"route_id": str, "period": str})
    # Four regular routes every month, plus route 50H in the nine months with holidays,
    # less route 20 in June 2025: no weekday boardings to model.
    assert len(result) == 4 * len(MONTHS) + 9 - 1
    assert result[(result["route_id"] == "DC_R20") & (result["period"] == "2025-06")].empty
    assert set(result["route_id"]) == {*ALL_REGULAR_ROUTES, "DC_R50H"}
    for route, first, last in (("DC_R15", "2024-01", "2024-12"), ("DC_R40", "2025-01", "2026-12")):
        periods = result.loc[result["route_id"] == route, "period"]
        assert (periods.min(), periods.max()) == (first, last), route
    assert result["period"].min() == "2024-01"
    assert result["period"].max() == "2026-12"


def test_outage_reports_zero_boardings_on_scheduled_service(workbooks: dict) -> None:
    zero = [
        (key, row.ROUTE_NAME, row.SERVICE_PERIOD)
        for key, frame in workbooks.items()
        for row in frame[frame["MTH_BOARD"] == 0].itertuples()
    ]
    assert zero == [((2025, 6), "DC_R20", "Weekday")]
    outage = _rows(workbooks[(2025, 6)], "DC_R20", "Weekday")
    before = _rows(workbooks[(2025, 5)], "DC_R20", "Weekday")
    assert outage["DAYS"].item() > 0
    assert outage["ASCH_TRIPS"].item() == before["ASCH_TRIPS"].item()


def test_trends_export_flags_the_outage(trends_combined: Path) -> None:
    flags = pd.read_csv(trends_combined / "all_routes_outage_flags.csv")
    # Every other flag marks a route and service period with no service that month.
    found = flags.loc[
        flags["flag"] != "missing_service_period", ["route", "period", "service_period", "flag"]
    ]
    assert found.to_numpy().tolist() == [
        ["DC_R20", "Jun-2025", "Weekday", "zero_ridership_nonzero_days"]
    ]


def test_trends_export_shows_the_rise_above_the_systemwide_band(trends_combined: Path) -> None:
    change = pd.read_csv(trends_combined / "all_routes_yoy_percent_change.csv")
    route_40 = change[change["route"] == "DC_R40"].set_index("period")
    for sp in ("weekday", "saturday", "sunday"):
        gap = route_40[f"{sp}_yoy_rolling_pct"] - route_40[f"{sp}_sys_rolling_pct"]
        above = gap[gap > trends.SYSTEMWIDE_BAND_PCT].index.tolist()
        # The rise starts in March 2026; the rolling line clears the band months later.
        assert {"Oct-2026", "Nov-2026", "Dec-2026"} <= set(above), sp
        assert all(period.endswith("2026") for period in above), sp
        assert (route_40.loc[["Mar-2026", "Dec-2026"], f"{sp}_yoy_pct"] > 25).all(), sp


def test_summary_flags_the_drop_and_nothing_else(ntd_dir: Path, tmp_path: Path) -> None:
    periods = "\n".join(
        f"{calendar.month_abbr[m]}-{y} = {gen.workbook_name(y, m)} | {gen.SHEET_NAME}"
        for y, m in MONTHS
    )
    config_path = tmp_path / "ntd_monthly_config.txt"
    config_path.write_text(
        f"""[paths]
data_root = {ntd_dir}
output_dir = {tmp_path / "out"}

[periods]
{periods}

[time_windows]
[holidays]
dates =
[service_types]
[corridors]

[trend]
rolling_window = 12
min_coverage = 0.75
decline_thresh_pct = 10.0
require_two_months = true

[exclude_data]

[logging]
level = INFO
require_run_log = true
""",
        encoding="utf-8",
    )
    assert summary.main(config_path) == 0
    text = (tmp_path / "out" / "NegativeTrendFlags.txt").read_text(encoding="utf-8")
    assert re.findall(r"^Route (\S+):$", text, flags=re.MULTILINE) == ["DC_R10"]
    for metric in ("weekday_avg", "pph", "ppt", "ppm"):
        assert f"{metric} ↓" in text
