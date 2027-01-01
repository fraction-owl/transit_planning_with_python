"""Check the single-month NTD job with synthetic workbooks only."""

from __future__ import annotations

import csv
import logging
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook

import run_planning_tools as runner
from scripts.ridership_tools import ntd_route_productivity as ntd

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = {
    "ROUTE_NAME": "10",
    "SERVICE_PERIOD": "Weekday",
    "MTH_YR": "Oct-26",
    "SCHEDULE_NAME": "A",
    "DAYS": 20,
    "MTH_BOARD": "10,000",
    "MTH_REV_HOURS": "1,250.00",
    "ACTUAL_TRIPS": 25,
    "ASCH_TRIPS": 50,
    "REV_MILES": "1,000.00",
    "MTH_PASS_MILES": "52,345.60",
}


def workbook(folder: Path, *changes: dict, omit: tuple[str, ...] = ()) -> Path:
    path = folder / "OCT_2026 NTD.xlsx"
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Detail"
    headers = [key for key in EXAMPLE if key not in omit]
    if any("MTH_REV_MILES" in row for row in changes):
        headers.append("MTH_REV_MILES")
    sheet.append(headers)
    sheet.append(["Report heading"])
    sheet.append([])
    for row in changes:
        values = {**EXAMPLE, **row}
        sheet.append([values.get(k) for k in headers])
    sheet["G4"].number_format = "#,##0.00"
    book.save(path)
    return path


def test_native_text_and_three_schedules(tmp_path: Path) -> None:
    path = workbook(
        tmp_path,
        {},
        {
            "SCHEDULE_NAME": "B",
            "DAYS": 1.5,
            "MTH_BOARD": 500,
            "MTH_REV_HOURS": 50,
            "ACTUAL_TRIPS": 10,
            "ASCH_TRIPS": 20,
            "REV_MILES": 100,
        },
        {"SERVICE_PERIOD": "HOL", "DAYS": 1, "MTH_YR": date(2026, 10, 1), "MTH_REV_HOURS": 1250.0},
    )
    data, flags, message = ntd.read_detail(path, "2026-10")
    assert flags.empty
    assert "8 comma-formatted text cells parsed" in message
    table = ntd.by_day(data, ntd.route_index({"A": "10"}, []))
    assert set(table.Day) == {"Weekday", "Holiday"}
    row = table.loc[table.Day == "Weekday"].iloc[0]
    assert row["Route ID"] == "A"
    assert row["Daily boardings"] == round(10500 / 21.5, 4)
    assert row.PPH == round(10500 / 1300, 4)
    assert row["PPT actual"] == round(10500 / 515, 4)
    assert row["PPT scheduled"] == round(10500 / 1030, 4)
    assert row.PPM == round(10500 / 20150, 4)


@pytest.mark.parametrize(
    ("field", "value", "unavailable"),
    [
        ("MTH_PASS_MILES", None, set()),
        ("MTH_PASS_MILES", "1,2", set()),
        ("MTH_REV_HOURS", "1,25.50", {"PPH"}),
        ("REV_MILES", 0, {"PPM"}),
        ("ASCH_TRIPS", -1, {"PPT scheduled"}),
        ("ACTUAL_TRIPS", None, {"PPT actual"}),
        ("DAYS", None, {"Daily boardings", "PPT actual", "PPT scheduled", "PPM"}),
        ("MTH_BOARD", "bad", set(ntd.RATIOS)),
    ],
)
def test_one_bad_cell_in_split_schedule(
    tmp_path: Path, field: str, value: object, unavailable: set[str]
) -> None:
    path = workbook(tmp_path, {}, {"SCHEDULE_NAME": "B", "DAYS": 1, field: value})
    data, flags, summary = ntd.read_detail(path, "2026-10")
    assert len(flags) == 1
    issue = flags.iloc[0]
    assert issue.workbook == path.name and issue.sheet == "Detail"
    assert issue.excel_row == 5 and issue.field == field and issue.reason
    assert issue.cell == chr(65 + list(EXAMPLE).index(field)) + "5"
    assert "ntd_flags.csv" in summary and "1 route/day" in summary
    row = ntd.by_day(data, ntd.route_index(None, [])).iloc[0]
    assert {name for name in ntd.RATIOS if pd.isna(row[name])} == unavailable
    if field in {"MTH_PASS_MILES", "MTH_BOARD"}:
        unavailable.add(ntd.TRIP_LENGTH)
    if field in {"MTH_PASS_MILES", "REV_MILES", "DAYS"}:
        unavailable.add(ntd.LOAD)
    assert set(issue.affected_metrics.split(", ")) == unavailable
    system = ntd.monthly_totals(ntd.by_day(data, ntd.route_index(None, []))).iloc[-1]
    for record in (data.iloc[-1], row, system):
        for metric in (ntd.TRIP_LENGTH, ntd.LOAD):
            assert pd.isna(record[metric]) == (metric in unavailable)
            assert bool(record[metric + " reason"]) == (metric in unavailable)


@pytest.mark.parametrize(
    "value", ["1,23", "1,,000", "12,345,67", "1.234,5", "nan", float("inf"), True]
)
def test_bad_numbers(value: object) -> None:
    assert ntd.number(value) is None


def test_boardings_only_and_matching(tmp_path: Path) -> None:
    path = workbook(
        tmp_path,
        {"ROUTE_NAME": "001"},
        {"ROUTE_NAME": "A"},
        {"ROUTE_NAME": "2"},
        {"ROUTE_NAME": "3"},
        {"ROUTE_NAME": "4"},
        omit=("MTH_YR", "ACTUAL_TRIPS", "MTH_PASS_MILES", "MTH_REV_HOURS", "REV_MILES"),
    )
    data, flags, summary = ntd.read_detail(path, "2026-10")
    assert flags.empty and "Month from filename" in summary and "ACTUAL_TRIPS" in summary
    result = ntd.by_day(data, ntd.route_index({"A": "001", "B": "2", "C": "2", "D": "4"}, ["D"]))
    assert result.Match.tolist() == [
        "Overlapping keys",
        "Ambiguous",
        "Unmatched",
        "Excluded",
        "Overlapping keys",
    ]
    assert result["PPT actual"].isna().all() and result["PPT scheduled"].eq(10).all()
    assert result["Daily boardings"].eq(500).all()
    assert result[ntd.LOAD].isna().all()
    assert result[ntd.TRIP_LENGTH + " reason"].str.contains("passenger miles").all()
    system = ntd.monthly_totals(result).iloc[-1]
    assert system["Included groups"] == 0 and system["Omitted groups"] == 5
    assert pd.isna(system.Boardings) and pd.isna(system[ntd.LOAD])


def test_duplicate_and_month_guards(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="rows 4, 5"):
        ntd.read_detail(workbook(tmp_path, {}, {}), "2026-10")
    with pytest.raises(ValueError, match="row 4.*MTH_YR"):
        ntd.read_detail(workbook(tmp_path, {"MTH_YR": "Nov-26"}), "2026-10")
    with pytest.raises(ValueError, match="DAYS exceed"):
        ntd.read_detail(workbook(tmp_path, {"DAYS": 31.6}), "2026-10")


def test_missing_schedule_or_multiple_sheets(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="SCHEDULE_NAME"):
        ntd.read_detail(workbook(tmp_path, {}, {"SCHEDULE_NAME": None, "DAYS": 1}), "2026-10")
    path = tmp_path / "two.xlsx"
    book = Workbook()
    book.create_sheet("Extra").sheet_state = "hidden"
    book.save(path)
    with pytest.raises(ValueError, match="one detail sheet"):
        ntd.read_detail(path, "2026-10")


def test_valid_zero_and_malformed_header(tmp_path: Path) -> None:
    path = workbook(tmp_path, {"MTH_BOARD": 0, "MTH_PASS_MILES": 0})
    data, flags, _ = ntd.read_detail(path, "2026-10")
    assert flags.flag.tolist() == ["zero_ridership_nonzero_days"]
    row = ntd.by_day(data, ntd.route_index(None, [])).iloc[0]
    assert row["Daily boardings"] == row[ntd.LOAD] == 0
    assert pd.isna(row[ntd.TRIP_LENGTH]) and "boardings" in row[ntd.TRIP_LENGTH + " reason"]
    path = workbook(tmp_path, {}, omit=("DAYS",))
    with pytest.raises(ValueError, match="row 1.*DAYS"):
        ntd.read_detail(path, "2026-10")


@pytest.mark.parametrize("normalized", [True, False])
def test_monthly_miles_and_valid_zero(tmp_path: Path, normalized: bool) -> None:
    inputs = {"MTH_PASS_MILES": "1,200", "MTH_BOARD": 300, "REV_MILES": 10}
    if normalized:
        inputs["MTH_REV_MILES"] = 200
    path = workbook(
        tmp_path,
        inputs,
        {**inputs, "ROUTE_NAME": "20", "MTH_PASS_MILES": 0},
        omit=("REV_MILES",) if normalized else (),
    )
    data, flags, summary = ntd.read_detail(path, "2026-10")
    assert flags.empty and "Missing columns" not in summary
    by_day = ntd.by_day(data, ntd.route_index(None, []))
    for frame in (data, by_day):
        assert frame["Revenue mi"].tolist() == [200, 200]
        assert frame[ntd.TRIP_LENGTH].tolist() == [4, 0]
        assert frame[ntd.LOAD].tolist() == [6, 0]
    assert by_day.PPM.tolist() == [1.5, 1.5]
    system = ntd.monthly_totals(by_day).iloc[-1]
    assert system[ntd.TRIP_LENGTH] == 2 and system[ntd.LOAD] == 3
    assert "unchecked" in system.Basis


def test_monthly_mileage_independent_of_days(tmp_path: Path) -> None:
    path = workbook(tmp_path, {"DAYS": None, "MTH_REV_MILES": 500}, omit=("REV_MILES",))
    data, flags, _ = ntd.read_detail(path, "2026-10")
    assert flags.affected_metrics.tolist() == ["Daily boardings, PPT actual, PPT scheduled"]
    row = ntd.by_day(data, ntd.route_index(None, [])).iloc[0]
    assert row.PPM == 20 and row[ntd.LOAD] == pytest.approx(52345.6 / 500)
    path = workbook(tmp_path, {"MTH_REV_MILES": 1})
    data, _, message = ntd.read_detail(path, "2026-10")
    assert "Ignored MTH_REV_MILES" in message and data["Revenue mi"].iloc[0] == 20000


def test_weighting_scope_and_overlapping_aliases(tmp_path: Path) -> None:
    path = workbook(
        tmp_path,
        {"MTH_BOARD": 300, "MTH_PASS_MILES": 1200, "REV_MILES": 10},
        {"SCHEDULE_NAME": "B", "MTH_BOARD": 10, "MTH_PASS_MILES": 20, "DAYS": 2, "REV_MILES": 5},
        {
            "SERVICE_PERIOD": "HOL",
            "MTH_BOARD": 50,
            "MTH_PASS_MILES": 75,
            "DAYS": 1,
            "REV_MILES": 15,
        },
        {"ROUTE_NAME": "20", "MTH_BOARD": 200, "MTH_PASS_MILES": 300, "REV_MILES": 8},
        {"ROUTE_NAME": "30"},
        {"ROUTE_NAME": "C"},
        {"ROUTE_NAME": "40"},
        {"ROUTE_NAME": "unknown"},
    )
    data, _, _ = ntd.read_detail(path, "2026-10")
    routes = {"A": "10", "B": "20", "C": "30", "D": "40"}
    table = ntd.by_day(data, ntd.route_index(routes, ["D"]))
    day = table[(table["Route ID"] == "A") & (table.Day == "Weekday")].iloc[0]
    assert day[ntd.TRIP_LENGTH] == pytest.approx(1220 / 310)
    assert day[ntd.LOAD] == pytest.approx(1220 / 210)
    totals = ntd.monthly_totals(table, feed_count=3)
    route = totals[totals["Route ID"] == "A"].iloc[0]
    assert route[ntd.TRIP_LENGTH] == pytest.approx(1295 / 360)
    assert route[ntd.LOAD] == pytest.approx(1295 / 225)
    weekday = totals[totals.Day == "Weekday"].iloc[0]
    assert weekday[ntd.TRIP_LENGTH] == pytest.approx(1520 / 510)
    assert weekday[ntd.LOAD] == pytest.approx(1520 / 370)
    system = totals.iloc[-1]
    assert system.Month == "2026-10" and system.Scope == "System" and system.Day == "All"
    assert system["Included routes"] == 2 and system["Feed passenger routes"] == 3
    assert system["Included groups"] == 3 and system["Omitted groups"] == 4
    assert "Overlapping keys (2)" in system.Omissions
    assert "Excluded (1)" in system.Omissions and "Unmatched (1)" in system.Omissions
    assert (system["Passenger mi"], system.Boardings, system["Revenue mi"]) == (1595, 560, 385)
    assert system[ntd.TRIP_LENGTH] == pytest.approx(1595 / 560)
    assert system[ntd.LOAD] == pytest.approx(1595 / 385)


def test_aliases_cannot_exceed_calendar_days(tmp_path: Path) -> None:
    path = workbook(tmp_path, {}, {"ROUTE_NAME": "A", "SERVICE_PERIOD": "SAT"})
    data, _, _ = ntd.read_detail(path, "2026-10")
    table = ntd.by_day(data, ntd.route_index({"A": "10"}, []))
    assert table.Match.eq("Overlapping keys").all()
    assert ntd.monthly_totals(table)["Included groups"].eq(0).all()


def run_job(tmp_path: Path, validate: bool = False, end: str = "2026-10-31") -> tuple[Path, dict]:
    runner.templates(tmp_path)
    paths = tmp_path / "input_paths.txt"
    source = tmp_path / "OCT_2026 NTD.xlsx"
    gtfs = ROOT / "tests/fixtures/gtfs/mock_gtfs_dc.zip"
    paths.write_text(
        paths.read_text()
        .replace("gtfs = ", f"gtfs = {gtfs}", 1)
        .replace('ntd_workbook = ""', f"ntd_workbook = {source}")
    )
    settings = tmp_path / "run_settings.txt"
    settings.write_text(
        settings.read_text()
        .replace("period_start = ", "period_start = 2026-10-01")
        .replace("period_end = ", f"period_end = {end}")
    )
    cfg = runner.settings_from(tmp_path)
    assert "ntd" in runner.selection(cfg) and "ridership" not in runner.selection(cfg)
    args = [
        "--only",
        "ntd",
        "--settings-dir",
        str(tmp_path),
        "--output-dir",
        str(tmp_path / "runs"),
    ]
    code = runner.main([*args, "--validate-only"] if validate else args)
    summary = next(tmp_path.rglob("run_summary.csv"))
    with summary.open(encoding="utf-8-sig") as handle:
        report = next(csv.DictReader(handle))
    assert code == (2 if report["status"] == "BLOCKED" else 0)
    return summary.parent / "ntd", report


@pytest.mark.parametrize("validate", [True, False])
def test_runner_points_to_issue_and_preserves_metrics(tmp_path: Path, validate: bool) -> None:
    path = workbook(tmp_path, {"MTH_PASS_MILES": "bad"})
    before = path.read_bytes()
    job, report = run_job(tmp_path, validate)
    assert path.read_bytes() == before
    assert report["status"] == ("READY" if validate else "SUCCESS")
    assert "ntd/ntd_flags.csv" in report["detail"]
    assert "MTH_PASS_MILES" in report["detail"]
    assert (job / "ntd_flags_runlog.txt").is_file()
    assert (job / "ntd_flags.csv").read_text(encoding="utf-8-sig").count("K4") == 1
    assert (job / "ntd_by_day.csv").exists() != validate
    assert (job / "ntd_totals.csv").exists() != validate
    if not validate:
        assert "ntd/ntd_totals.csv" in report["detail"]
        assert (job / "ntd_totals_runlog.txt").is_file()
        for name in ("ntd_detail", "ntd_by_day", "ntd_totals"):
            frame = pd.read_csv(job / (name + ".csv"))
            for metric in (ntd.TRIP_LENGTH, ntd.LOAD):
                assert frame[metric].isna().all()
                assert frame[metric + " reason"].str.contains("passenger miles").all()
        row = pd.read_csv(job / "ntd_by_day.csv").iloc[0]
        assert row["Route ID"] == "DC_R10" and row.PPH == 8 and row["Daily boardings"] == 500
        assert row["PPT actual"] == 20 and row["PPT scheduled"] == 10 and row.PPM == 0.5


def test_partial_period_points_to_summary_without_log(tmp_path: Path, caplog) -> None:
    workbook(tmp_path, {})
    with caplog.at_level(logging.INFO, logger="planning"):
        folder, report = run_job(tmp_path, end="2026-10-15")
    assert report["status"] == "BLOCKED" and "full calendar month" in report["detail"]
    assert not folder.exists() and "ntd/console.log" not in caplog.text
    assert "run_summary.csv" in caplog.text


def test_invalid_workbook_is_blocked(tmp_path: Path) -> None:
    workbook(tmp_path, {"MTH_YR": "Sep-26"})
    folder, report = run_job(tmp_path, True)
    assert report["status"] == "BLOCKED" and "row 4" in report["detail"]
    assert (folder / "console.log").exists()
