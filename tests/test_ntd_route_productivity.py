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
    sheet.append(headers)
    sheet.append(["Report heading"])
    sheet.append([])
    for row in changes:
        values = {**EXAMPLE, **row}
        sheet.append([values[k] for k in headers])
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
    assert issue.affected_metrics == (
        ", ".join(k for k in ntd.RATIOS if k in unavailable) or "None"
    )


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
    assert ntd.by_day(data, ntd.route_index(None, [])).iloc[0]["Daily boardings"] == 0
    path = workbook(tmp_path, {}, omit=("DAYS",))
    with pytest.raises(ValueError, match="row 1.*DAYS"):
        ntd.read_detail(path, "2026-10")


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
    if not validate:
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
