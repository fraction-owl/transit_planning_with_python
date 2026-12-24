"""Tests for scripts/ridership_tools/stops_ridership_joiner_arcpy.py (arcpy stubbed)."""

from __future__ import annotations

import ast
import importlib
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest import mock

import pandas as pd
import pytest

FIXTURES = Path(__file__).parent / "fixtures"
MODULE = "scripts.ridership_tools.stops_ridership_joiner_arcpy"


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    monkeypatch.setitem(sys.modules, "arcpy", mock.MagicMock())
    sys.modules.pop(MODULE, None)
    yield importlib.import_module(MODULE)
    sys.modules.pop(MODULE, None)


def test_resolve_gtfs_dir_returns_zip_as_is(target: ModuleType) -> None:
    assert target.resolve_gtfs_dir(r"C:\data\feed.zip") == r"C:\data\feed.zip"
    assert target.resolve_gtfs_dir(r"C:\data\stops.shp") is None


def test_resolve_stops_table_copies_stops_out_of_zip(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zipped = FIXTURES / "gtfs" / "mock_gtfs_dc.zip"
    monkeypatch.setattr(target, "OUTPUT_FOLDER", str(tmp_path / "out"))

    table = Path(target.resolve_stops_table(str(zipped)))

    assert table == tmp_path / "out" / "stops_from_zip_tmp.txt"
    with zipfile.ZipFile(zipped) as zf:
        assert table.read_bytes() == zf.read("dc/stops.txt")


def test_read_gtfs_table_reads_zipped_feed(target: ModuleType) -> None:
    zipped = str(FIXTURES / "gtfs" / "mock_gtfs_dc.zip")
    routes = target._read_gtfs_table(zipped, "routes.txt", ["route_id", "route_short_name"])
    assert isinstance(routes, pd.DataFrame) and not routes.empty


def test_read_gtfs_table_missing_file_exits(target: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        target._read_gtfs_table(str(tmp_path), "shapes.txt", ["shape_id"])


# ---------------------------------------------------------------------------
# Ridership sources (RIDERSHIP_SOURCE)
# ---------------------------------------------------------------------------

SCRIPTS = Path(__file__).parent.parent / "scripts" / "ridership_tools"

# Helpers both joiner scripts carry; the copies must stay identical.
SHARED_TIDES_HELPERS = (
    "gtfs_key_field",
    "_clean_id",
    "validate_ridership_settings",
    "_tides_weekday_numbers",
    "_parse_setting_date",
    "_parse_tides_dates",
    "_tides_status",
    "load_tides_ridership",
)


def _write_tides(folder: Path) -> tuple[Path, Path]:
    """Write a small TIDES pair exercising every exclusion rule.

    Mon 2026-01-05 and Tue 2026-01-06 are kept weekdays; Sat 2026-01-10 is
    dropped by the weekday filter. stop_visits writes dates as M/D/YYYY and
    trips_performed as ISO, so the join must compare them parsed.
    """
    folder.mkdir(parents=True, exist_ok=True)
    trips = folder / "trips_performed.csv"
    trips.write_text(
        "service_date,trip_id_performed,route_id,trip_type,schedule_relationship\n"
        "2026-01-05,T1,R1,In service,Scheduled\n"
        "2026-01-06,T1,R1,In service,Scheduled\n"
        "2026-01-05,T2,R1,In service,Canceled\n"
        "2026-01-05,T3,,Pullout,Scheduled\n"
        "2026-01-06,T4,R2,In service,Scheduled\n"
        "2026-01-10,T5,R1,In service,Scheduled\n",
        encoding="utf-8",
    )
    visits = folder / "stop_visits.csv"
    visits.write_text(
        "service_date,trip_id_performed,trip_stop_sequence,stop_id,"
        "boarding_1,boarding_2,alighting_1,alighting_2,schedule_relationship\n"
        # T1 Monday: stop A 3 on (door 2 blank counts 0), stop B skipped.
        "1/5/2026,T1,1,A,3,,1,0,Scheduled\n"
        "1/5/2026,T1,2,B,9,9,9,9,Skipped\n"
        # Exact duplicate of the first visit: removed.
        "1/5/2026,T1,1,A,3,,1,0,Scheduled\n"
        # T1 Tuesday: stop A 4 + 1 on, stop B 2 on.
        "1/6/2026,T1,1,A,4,1,0,0,Scheduled\n"
        "1/6/2026,T1,2,B,2,0,3,0,Scheduled\n"
        # Canceled and pull-out trips: left out.
        "1/5/2026,T2,1,A,50,0,0,0,Scheduled\n"
        "1/5/2026,T3,1,A,50,0,0,0,Scheduled\n"
        # T4 has a non-numeric count, so the whole trip is unobserved.
        "1/6/2026,T4,1,A,7,0,0,0,Scheduled\n"
        "1/6/2026,T4,2,C,n/a,0,0,0,Scheduled\n"
        # Saturday: outside TIDES_DAYS_OF_WEEK.
        "1/10/2026,T5,1,A,100,0,0,0,Scheduled\n",
        encoding="utf-8",
    )
    return visits, trips


def test_load_tides_ridership_averages_kept_visits_per_day(
    target: ModuleType, tmp_path: Path
) -> None:
    visits, trips = _write_tides(tmp_path)

    out = target.load_tides_ridership(str(visits), str(trips)).set_index(["route_id", "stop_id"])

    # Two kept weekdays: A = (3 + 5) / 2 on and (1 + 0) / 2 off; B = 2 / 2 on.
    assert set(out.index) == {("R1", "A"), ("R1", "B")}
    assert out.loc[("R1", "A"), "avg_daily_boardings"] == pytest.approx(4.0)
    assert out.loc[("R1", "A"), "avg_daily_alightings"] == pytest.approx(0.5)
    assert out.loc[("R1", "B"), "avg_daily_boardings"] == pytest.approx(1.0)
    assert out.loc[("R1", "B"), "avg_daily_alightings"] == pytest.approx(1.5)


def test_load_tides_ridership_date_filters(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visits, trips = _write_tides(tmp_path)
    monkeypatch.setattr(target, "TIDES_DAYS_OF_WEEK", [])
    monkeypatch.setattr(target, "TIDES_EXCLUDE_DATES", ["2026-01-06"])

    out = target.load_tides_ridership(str(visits), str(trips)).set_index(["route_id", "stop_id"])

    # Monday and Saturday are kept: A = (3 + 100) / 2.
    assert out.loc[("R1", "A"), "avg_daily_boardings"] == pytest.approx(51.5)


def test_load_tides_ridership_nothing_left_raises(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visits, trips = _write_tides(tmp_path)
    monkeypatch.setattr(target, "TIDES_START_DATE", "2027-01-01")
    with pytest.raises(ValueError, match="No TIDES stop visits"):
        target.load_tides_ridership(str(visits), str(trips))


def test_validate_ridership_settings_rejects_bad_values(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", "apc")
    with pytest.raises(ValueError, match="RIDERSHIP_SOURCE"):
        target.validate_ridership_settings()
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", "tides")
    monkeypatch.setattr(target, "TIDES_DAYS_OF_WEEK", ["Mon", "Funday"])
    with pytest.raises(ValueError, match="Funday"):
        target.validate_ridership_settings()
    monkeypatch.setattr(target, "TIDES_DAYS_OF_WEEK", ["mon", "Tuesday"])
    monkeypatch.setattr(target, "TIDES_END_DATE", "2026-02-30")
    with pytest.raises(ValueError, match="TIDES_END_DATE"):
        target.validate_ridership_settings()


def test_read_tides_source_renames_and_filters_routes(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    visits, trips = _write_tides(tmp_path)
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", "tides")
    monkeypatch.setattr(target, "TIDES_STOP_VISITS_PATH", str(visits))
    monkeypatch.setattr(target, "TIDES_TRIPS_PERFORMED_PATH", str(trips))
    monkeypatch.setattr(target, "ROUTE_FILTER_LIST", ["R1"])

    df = target.read_and_filter_ridership_data()

    assert list(df.columns) == ["ROUTE_NAME", "STOP_ID", "XBOARDINGS", "XALIGHTINGS", "TOTAL"]
    assert set(df["STOP_ID"]) == {"A", "B"}
    assert target.gtfs_key_field() == "stop_id"


def test_read_route_and_stop_export_sums_time_periods(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    excel = tmp_path / "RIDERSHIP_BY_ROUTE_AND_STOP.xlsx"
    pd.DataFrame(
        {
            "TIME_PERIOD": ["AM PEAK", "MIDDAY", "AM PEAK", "AM PEAK"],
            "ROUTE_NAME": [101, 101, 101, "20A"],
            "STOP": ["Oak", "Oak", "Elm", "Oak"],
            "STOP_ID": [1001, 1001, 1002, 1001],
            "BOARD_ALL": [2.5, 1.5, 4.0, 3.0],
            "ALIGHT_ALL": [1.0, 0.5, 2.0, None],
        }
    ).to_excel(excel, index=False)
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", "ridership_by_route_and_stop")
    monkeypatch.setattr(target, "EXCEL_FILE", str(excel))
    monkeypatch.setattr(target, "ROUTE_FILTER_LIST", ["101"])

    df = target.read_and_filter_ridership_data().set_index(["ROUTE_NAME", "STOP_ID"])

    assert set(df.index) == {("101", "1001"), ("101", "1002")}
    assert df.loc[("101", "1001"), "XBOARDINGS"] == pytest.approx(4.0)
    assert df.loc[("101", "1001"), "TOTAL"] == pytest.approx(5.5)
    assert target.gtfs_key_field() == "stop_code"


def test_wrong_excel_layout_names_the_right_source(
    target: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    excel = tmp_path / "r.xlsx"
    pd.DataFrame(
        {"ROUTE_NAME": ["1"], "STOP_ID": ["1001"], "BOARD_ALL": [1.0], "ALIGHT_ALL": [1.0]}
    ).to_excel(excel, index=False)
    monkeypatch.setattr(target, "EXCEL_FILE", str(excel))

    with pytest.raises(SystemExit):
        target.read_and_filter_ridership_data()
    assert "RIDERSHIP_SOURCE = 'ridership_by_route_and_stop'" in caplog.text


@pytest.mark.parametrize(
    ("source", "flagged", "not_flagged"),
    [
        ("tides", "TIDES_STOP_VISITS_PATH, TIDES_TRIPS_PERFORMED_PATH", "EXCEL_FILE"),
        ("stop_usage", "EXCEL_FILE", "TIDES_"),
        ("ridership_by_route_and_stop", "EXCEL_FILE", "TIDES_"),
    ],
)
def test_placeholder_guard_checks_only_the_source_paths(
    target: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    source: str,
    flagged: str,
    not_flagged: str,
) -> None:
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", source)
    monkeypatch.setattr(target, "BUS_STOPS_INPUT", str(tmp_path / "gtfs.zip"))
    monkeypatch.setattr(target, "OUTPUT_FOLDER", str(tmp_path / "out"))
    monkeypatch.setattr(target, "POLYGON_LAYER", "")

    assert target.main() == 2
    assert flagged in caplog.text
    assert not_flagged not in caplog.text
    assert not (tmp_path / "out").exists()


def test_main_returns_2_for_unknown_source(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", "apc")
    assert target.main() == 2


def test_tides_plot_lookups_use_gtfs_ids(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    zipped = str(FIXTURES / "mock_gtfs_dc.zip")
    monkeypatch.setattr(target, "RIDERSHIP_SOURCE", "tides")

    coords = target.load_stop_coords(zipped)
    polylines, _colors = target.build_route_shape_lookup(zipped, "route_id")

    assert list(coords.columns) == ["stop_id", "stop_lat", "stop_lon"]
    assert "DC_R10" in polylines


def test_shared_tides_helpers_match_gpd_copy() -> None:
    def functions(path: Path) -> dict[str, str]:
        source = path.read_text(encoding="utf-8")
        return {
            node.name: ast.get_source_segment(source, node) or ""
            for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef)
        }

    arcpy_funcs = functions(SCRIPTS / "stops_ridership_joiner_arcpy.py")
    gpd_funcs = functions(SCRIPTS / "stops_ridership_joiner_gpd.py")
    for name in SHARED_TIDES_HELPERS:
        assert arcpy_funcs[name] == gpd_funcs[name], f"{name} differs between the joiners"
