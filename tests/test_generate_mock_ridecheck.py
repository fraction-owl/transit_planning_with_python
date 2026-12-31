"""Verify that generated workbook data is independent of source records."""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment

from dev_tools import generate_mock_ridecheck as gen
from scripts.ridership_tools import (
    data_request_by_stop_processor as by_stop,
)
from scripts.ridership_tools import (
    load_factor_monitor as loads,
)
from scripts.ridership_tools import (
    ntd_monthly_summary as ntd,
)
from scripts.ridership_tools import (
    ridership_by_hour as hourly,
)
from scripts.ridership_tools import (
    stops_ridership_joiner_gpd as joiner,
)

FIXTURES = Path(__file__).parent / "fixtures" / "avl_apc_exports"
TRIP = (
    "ROUTE_NUMBER,ROUTE_NAME,DIRECTION_NAME,TRIP_NUMBER,TRIP_START_TIME,"
    "PASSENGERS_ON,PASSENGERS_OFF,TRIPS_COUNT,REVENUE_HOURS,REVENUE_MILES"
)


def test_reports_reconcile_and_load(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    day = source / "holiday"
    day.mkdir(parents=True)
    for filename in (
        "mock_statistics_by_route_and_trip_dc.xlsx",
        "mock_ridership_by_route_and_stop_dc.xlsx",
        "stop_usage_by_stop_id_sample.csv",
    ):
        shutil.copy(FIXTURES / filename, day)
    (day / "ridership.csv").write_text(TRIP, encoding="utf-8")
    (source / "ntd.csv").write_text(
        "SERVICE_PERIOD,ROUTE_NAME,MTH_BOARD,MTH_REV_HOURS,MTH_PASS_MILES,"
        "ASCH_TRIPS,ACTUAL_TRIPS,DAYS,REV_MILES",
        encoding="utf-8",
    )
    result = tmp_path / "test.zip"
    assert (
        gen.main(
            ["--input", str(source), "--output", str(result), "--signup", "2", "--seats", "50"]
        )
        == 0
    )
    out = tmp_path / "result"
    with zipfile.ZipFile(result) as archive:
        assert len(archive.namelist()) == 5
        archive.extractall(out)
    folder = out / "signup_02" / "holiday"
    statistics = folder / f"{gen.STATISTICS}.xlsx"
    sample = loads.load_data(str(statistics))
    assert len(sample) == 36
    assert set(sample.ROUTE_NAME) == {"001", "002", "003"}
    assert set(sample.TRIPS_COUNT) == {2}
    assert (sample.ALL_RECORDS_MAX_LOAD >= sample.MAX_LOAD).all()
    assert (sample.MAX_LOAD_P - sample.MAX_LOAD / 50).abs().max() < 0.0001
    assert set(pd.read_excel(statistics)) == set(
        pd.read_excel(FIXTURES / "mock_statistics_by_route_and_trip_dc.xlsx")
    )
    trips = hourly.load_route_trip_workbook(folder / f"{gen.RIDERSHIP}.xlsx", "holiday")
    assert trips.trip_id.tolist() == sample.TRIP_NUMBER.tolist()
    assert (trips.boardings == trips.alightings).all()
    stops = by_stop.read_excel_file(folder / f"{gen.BY_STOP}.xlsx")
    by_stop.verify_required_columns(stops, by_stop.REQUIRED_COLUMNS)
    by_stop.validate_identifiers(stops)
    usage, issues = joiner.read_and_filter_excel(folder / f"{gen.USAGE}.xlsx")
    assert issues.empty
    keys = ["ROUTE_NAME", "STOP_ID"]
    for actual, other in [("BOARD_ALL", "XBOARDINGS"), ("ALIGHT_ALL", "XALIGHTINGS")]:
        assert stops[actual].sum() == pytest.approx(trips.boardings.sum())
        pd.testing.assert_series_equal(
            stops.groupby(keys)[actual].sum(),
            usage.groupby(keys)[other].sum(),
            check_names=False,
            check_dtype=False,
        )
    monkeypatch.setattr(ntd, "DATA_ROOT", out / "monthly")
    monkeypatch.setattr(ntd, "OUTPUT_DIR", out / "analysis")
    monkeypatch.setattr(ntd, "CONFIG_MODE", "MANUAL")
    frames = ntd.read_excel_data(ntd.load_config())
    assert len(frames["Jan-2026"]) == 9


def test_no_source_values_or_metadata(tmp_path: Path) -> None:
    secret = "PRIVATE_9371"
    source = tmp_path / f"{secret}.xlsx"
    book = Workbook()
    book.properties.creator = secret
    sheet = book.active
    sheet.title = secret
    sheet.append([secret])
    sheet.append(["TRIP_START_TIME", "PASSENGERS_ON", "ROUTE_NUMBER", secret, "=2+2"])
    sheet.append([secret, 95123467, secret, secret, "=1+1"])
    sheet["A3"].comment = Comment(secret, secret)
    sheet["A3"].hyperlink = f"https://example.org/{secret}"
    hidden = book.create_sheet("hidden")
    hidden.sheet_state = "hidden"
    hidden.append([secret])
    book.save(source)
    original = source.read_bytes()
    target = tmp_path / "share.zip"
    args = ["--input", str(source), "--output", str(target), "--header-row", "2", "--routes", "1"]
    assert gen.main(args) == 0
    assert source.read_bytes() == original
    with zipfile.ZipFile(target) as z:
        assert z.namelist() == ["signup_01/unspecified/ridership_by_route_and_trip.xlsx"]
        content = z.read(z.namelist()[0])
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        for name in z.namelist():
            assert secret.encode() not in z.read(name)
            assert b"95123467" not in z.read(name)
    output = load_workbook(io.BytesIO(content))
    assert output.sheetnames == ["Synthetic"]
    rows = list(output.active.values)
    assert len(rows) == 13
    assert rows[0][-2:] == ("EXTRA_004", "EXTRA_005")
    assert all(r[-2:] == (None, None) for r in rows[1:])
    assert not any(c.data_type == "f" for row in output.active for c in row)
    before = target.read_bytes()
    assert gen.main(args) == 2
    assert target.read_bytes() == before


def test_only_headers_matter(tmp_path: Path) -> None:
    path = tmp_path / "trips.csv"

    def generate(index: int, seed: int, data: str) -> list[tuple]:
        path.write_text(TRIP + "\n" + data, encoding="utf-8-sig")
        dest = tmp_path / f"{index}.zip"
        assert (
            gen.main(
                [
                    "--input",
                    str(path),
                    "--output",
                    str(dest),
                    "--seed",
                    str(seed),
                    "--day-type",
                    "saturday",
                    "--trips",
                    "2",
                ]
            )
            == 0
        )
        with zipfile.ZipFile(dest) as archive:
            raw = archive.read("signup_01/saturday/ridership_by_route_and_trip.xlsx")
        return list(load_workbook(io.BytesIO(raw)).active.values)

    one = generate(1, 7, "")
    assert one == generate(2, 7, "Private,Private,Private\n" * 100)
    assert one != generate(3, 8, "")


def test_batch_validation(tmp_path: Path) -> None:
    dest = tmp_path / "result.zip"
    args = ["--input", str(tmp_path), "--output", str(dest)]
    (tmp_path / "first.csv").write_text(TRIP, encoding="utf-8")
    (tmp_path / "second.csv").write_text(TRIP, encoding="utf-8")
    assert gen.main(args) == 2
    (tmp_path / "second.csv").write_text("PRIVATE,SECRET", encoding="utf-8")
    assert gen.main(args) == 2
    assert gen.main([*args, "--stops", "1"]) == 2
    assert not dest.exists()


def test_expand_days_from_one_template(tmp_path: Path) -> None:
    source = tmp_path / "export.csv"
    source.write_text(TRIP, encoding="utf-8")
    dest = tmp_path / "days.zip"
    assert gen.main(["--input", str(source), "--output", str(dest), "--day-type", "all"]) == 0
    with zipfile.ZipFile(dest) as archive:
        assert len(archive.namelist()) == 4
        assert {name.split("/")[1] for name in archive.namelist()} == {
            "weekday",
            "saturday",
            "sunday",
            "holiday",
        }
