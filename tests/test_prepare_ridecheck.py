import csv
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from dev_tools import generate_mock_ridecheck as generator
from scripts.conversion_tools import prepare_ridecheck as rc

STOP = ["ROUTE_NAME", "STOP_ID", "DIRECTION_NAME", "TIME_PERIOD", "BOARD_ALL", "ALIGHT_ALL"]
USAGE = ["ROUTE_NAME", "STOP_ID", "XBOARDINGS", "XALIGHTINGS"]
LOAD = ["ROUTE_NAME", "TRIP_START_TIME", "MAX_LOAD", "ALL_RECORDS_MAX_LOAD", "TRIPS_COUNT"]
TRIP = ["ROUTE_NAME", "TRIP_START_TIME", "PASSENGERS_ON", "PASSENGERS_OFF", "TRIPS_COUNT"]


def save(path: Path, headers: list, *rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    sheet = book.active
    sheet.title = "Detail"
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    book.save(path)


def read(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def run(tmp_path: Path, *extra: str) -> int:
    return rc.main(
        [
            "--input-folder",
            str(tmp_path / "2026_JUN"),
            "--output-dir",
            str(tmp_path / "out"),
            *extra,
        ]
    )


def test_all_generated_reports(tmp_path: Path) -> None:
    templates = tmp_path / "templates"
    templates.mkdir()
    for name, fields in zip(rc.REPORTS, (LOAD, TRIP, STOP, USAGE + ["DIRECTION_NAME"])):
        (templates / f"{name}.csv").write_text(",".join(fields), encoding="utf-8")
    archive = tmp_path / "reports.zip"
    assert (
        generator.main(
            [
                "--input",
                str(templates),
                "--output",
                str(archive),
                "--day-type",
                "all",
                "--routes",
                "2",
                "--trips",
                "6",
                "--stops",
                "5",
            ]
        )
        == 0
    )
    with ZipFile(archive) as files:
        files.extractall(tmp_path)
    root = tmp_path / "signup_01"
    before = {p: p.stat().st_mtime_ns for p in root.rglob("*.xlsx")}
    out = tmp_path / "out"
    assert (
        rc.main(["--input-folder", str(root), "--output-dir", str(out), "--units", "daily_average"])
        == 0
    )
    assert {p: p.stat().st_mtime_ns for p in root.rglob("*.xlsx")} == before
    inventory = read(out / "inventory.csv")
    assert len(inventory) == 16 and all(r["status"] == "ok" for r in inventory)
    assert {r["day_type"] for r in inventory} == set(rc.DAYS.values())
    routes = read(out / "routes_by_day.csv")
    assert len(routes) == 8
    assert {r["route"] for r in routes} == {"001", "002"}
    for r in routes:
        assert float(r["boardings"]) == pytest.approx(float(r["trips_boardings"]))
        assert r["comparison"] == "matched"
        assert r["start_date"] == r["end_date"] == ""
        assert r["measured_loads"] == "6"
    assert all(r["comparison"] == "matched" for r in read(out / "stops_by_route_day.csv"))
    assert read(out / "loads_holiday.csv")[0]["observations"]
    for p in out.glob("*.csv"):
        assert "INPUT_FOLDER" in (out / f"{p.stem}_runlog.txt").read_text()


@pytest.mark.parametrize("source,expected", [("auto", "1001.5"), ("stop_usage", "900.0")])
def test_one_source_per_day(tmp_path: Path, source: str, expected: str) -> None:
    root = tmp_path / "2026_JUN"
    save(
        root / generator.BY_STOP / "WKDY" / "report.XLSX",
        STOP,
        ["007", "001", "N", "AM", "1,000", 0],
        ["007", "001", "S", "PM", 1.5, None],
    )
    save(root / generator.USAGE / "WKDY" / "other.xlsx", USAGE, ["007", "001", 900, 0])
    save(root / generator.USAGE / "WKDY" / "~$other.xlsx", USAGE)
    assert run(tmp_path, "--stop-source", source, "--units", "daily_average") == 0
    (row,) = read(tmp_path / "out" / "stops_by_route_day.csv")
    assert row["boardings"] == expected and row["stop"] == "001"
    assert row["difference_boardings"] == "101.5" and not row["difference_alightings"]
    assert row["comparison"] == "incomplete"
    assert row["alightings"] == ("" if source == "auto" else "0.0")
    assert sum(r["status"] == "absent" for r in read(tmp_path / "out" / "inventory.csv")) == 14


@pytest.mark.parametrize("value", ["1,2", -1, "=1+1", "nan", "bad"])
def test_bad_cells_have_file_sheet_and_row(tmp_path: Path, value) -> None:
    root = tmp_path / "2026_JUN"
    save(
        root / generator.USAGE / "HOL" / "bad.xlsx", USAGE, ["4", "01", 1, 1], ["4", "02", value, 0]
    )
    save(root / generator.RIDERSHIP / "SAT" / "ok.xlsx", TRIP, ["4", "06:42", 0, 0, 4])
    assert run(tmp_path) == 2
    out = tmp_path / "out"
    assert (out / "trips_saturday.csv").exists() and not (out / "stop_usage_holiday.csv").exists()
    (bad,) = [r for r in read(out / "inventory.csv") if r["status"] == "blocked"]
    assert bad["file"].endswith("bad.xlsx") and bad["sheet"] == "Detail"
    assert "Row 3" in bad["issue"] and "XBOARDINGS" in bad["issue"]


@pytest.mark.parametrize("case", ["file", "duplicate", "summary", "sheet", "headers"])
def test_ambiguous_report_never_silently_switches_sources(tmp_path: Path, case: str) -> None:
    root = tmp_path / "2026_JUN"
    folder = root / generator.BY_STOP / "SUN"
    row = ["R", "S", "In", "AM", 1, 2]
    path = folder / "one.xlsx"
    save(path, STOP, row)
    if case == "file":
        save(folder / "two.xlsx", STOP, row)
    elif case == "summary":
        save(path, STOP, row, ["R", "S", "In", "All Day", 1, 2])
    elif case == "duplicate":
        save(path, STOP, row, row)
    elif case == "sheet":
        book = Workbook()
        book.create_sheet()
        book.save(path)
    else:
        save(path, STOP[:-1], row[:-1])
    save(root / generator.USAGE / "SUN" / "valid.xlsx", USAGE, ["R", "S", 10, 0])
    assert run(tmp_path, "--units", "daily_average") == 2
    (route,) = read(tmp_path / "out" / "routes_by_day.csv")
    assert route["source"] == "route_stop" and not route["boardings"]
    assert route["stop_usage_boardings"] == "10.0"


def test_unknown_units_do_not_create_daily_figures(tmp_path: Path) -> None:
    root = tmp_path / "2026_JUN"
    save(root / generator.USAGE / "holiday" / "stop.xlsx", USAGE, ["001", "006", 11, 0])
    assert run(tmp_path, "--start-date", "2026-06-01") == 2
    assert run(tmp_path, "--start-date", "2026-06-01", "--end-date", "2026-05-31") == 2
    assert run(tmp_path) == 0
    (r,) = read(tmp_path / "out" / "routes_by_day.csv")
    assert r["units"] == "unconfirmed" and r["boardings"] == r["start_date"] == ""
    assert read(tmp_path / "out" / "stop_usage_holiday.csv")[0]["boardings"] == "11.0"
    assert run(tmp_path) == 2
