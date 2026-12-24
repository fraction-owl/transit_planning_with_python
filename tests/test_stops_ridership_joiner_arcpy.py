"""Tests for scripts/ridership_tools/stops_ridership_joiner_arcpy.py (arcpy stubbed)."""

from __future__ import annotations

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


# --- Stop keys and stop filter -------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2133", "2133"),
        ("2133.0", "2133"),
        (2133.0, "2133"),
        (" 0123 ", "0123"),
        ("12A", "12A"),
        ("2133.5", "2133.5"),
        (None, ""),
        (pd.NA, ""),
    ],
)
def test_normalize_stop_key(target: ModuleType, value: object, expected: str) -> None:
    assert target.normalize_stop_key(value) == expected


def test_load_stop_filter_list_dedupes_and_normalizes(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "STOP_FILTER_LIST", ["2133", "2133.0", " 7111 ", ""])
    assert target.load_stop_filter() == ["2133", "7111"]


def test_load_stop_filter_empty_config_means_no_filter(target: ModuleType) -> None:
    assert target.load_stop_filter() == []


def test_load_stop_filter_file_overrides_list(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop_file = tmp_path / "stops.txt"
    stop_file.write_text("﻿# Glade Dr\n2142\n\n  2143  \n", encoding="utf-8")
    monkeypatch.setattr(target, "STOP_FILTER_FILE", str(stop_file))
    monkeypatch.setattr(target, "STOP_FILTER_LIST", ["9999"])
    assert target.load_stop_filter() == ["2142", "2143"]


def test_load_stop_filter_rejects_comment_only_file(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop_file = tmp_path / "stops.txt"
    stop_file.write_text("# nothing here\n\n", encoding="utf-8")
    monkeypatch.setattr(target, "STOP_FILTER_FILE", str(stop_file))
    with pytest.raises(ValueError, match="no usable identifiers"):
        target.load_stop_filter()


def test_load_stop_filter_rejects_non_txt_and_missing_file(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "STOP_FILTER_FILE", str(tmp_path / "stops.csv"))
    with pytest.raises(ValueError, match=r"\.txt"):
        target.load_stop_filter()
    monkeypatch.setattr(target, "STOP_FILTER_FILE", str(tmp_path / "missing.txt"))
    with pytest.raises(FileNotFoundError):
        target.load_stop_filter()


# --- Ridership schema and summary rows -----------------------------------------


def test_select_ridership_columns_auto_picks_the_complete_pair(target: ModuleType) -> None:
    assert target.select_ridership_columns(["STOP_ID", "XBOARDINGS", "XALIGHTINGS"]) == (
        "XBOARDINGS",
        "XALIGHTINGS",
    )
    # An incomplete X pair does not count, so BOARD_ALL is unambiguous.
    assert target.select_ridership_columns(["XBOARDINGS", "BOARD_ALL", "ALIGHT_ALL"]) == (
        "BOARD_ALL",
        "ALIGHT_ALL",
    )


def test_select_ridership_columns_both_pairs_need_explicit_schema(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = ["XBOARDINGS", "XALIGHTINGS", "BOARD_ALL", "ALIGHT_ALL"]
    with pytest.raises(ValueError, match="RIDERSHIP_SCHEMA"):
        target.select_ridership_columns(both)
    monkeypatch.setattr(target, "RIDERSHIP_SCHEMA", "board_all")
    assert target.select_ridership_columns(both) == ("BOARD_ALL", "ALIGHT_ALL")


def test_select_ridership_columns_rejects_bad_or_unmet_schema(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "RIDERSHIP_SCHEMA", "x")
    with pytest.raises(ValueError, match="requires columns"):
        target.select_ridership_columns(["BOARD_ALL", "ALIGHT_ALL"])
    monkeypatch.setattr(target, "RIDERSHIP_SCHEMA", "daily")
    with pytest.raises(ValueError, match="must be"):
        target.select_ridership_columns(["XBOARDINGS", "XALIGHTINGS"])


def test_reject_overlapping_summaries(target: ModuleType) -> None:
    detail = pd.DataFrame(
        {
            "ROUTE_NAME": ["101", "101"],
            "STOP_ID": ["2133", "2133"],
            "TIME_PERIOD": ["AM PEAK", "PM PEAK"],
        },
        dtype="string",
    )
    target.reject_overlapping_summaries(detail)  # all detail: fine

    summary_only = detail.assign(TIME_PERIOD=["All Day", " TOTAL "])
    target.reject_overlapping_summaries(summary_only)  # all summary: fine

    mixed = detail.assign(TIME_PERIOD=["AM PEAK", "All Day"])
    with pytest.raises(ValueError, match="TIME_PERIOD contains summary and detail"):
        target.reject_overlapping_summaries(mixed)


# --- Reading the workbook ------------------------------------------------------


def _write_workbook(path: Path, rows: list[dict[str, object]]) -> str:
    pd.DataFrame(rows).to_excel(path, index=False)
    return str(path)


def test_read_and_filter_sums_detail_rows_to_route_stop(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        # Route 101 / stop 2133: two periods x two directions -> summed.
        {
            "route_name": "101",
            "STOP_ID": 2133,
            "TIME_PERIOD": "AM",
            "DIRECTION_NAME": "NB",
            "BOARD_ALL": "1,200",
            "ALIGHT_ALL": 10,
            "TRIPS_ALL": 40,
        },
        {
            "route_name": "101",
            "STOP_ID": 2133,
            "TIME_PERIOD": "PM",
            "DIRECTION_NAME": "NB",
            "BOARD_ALL": 3,
            "ALIGHT_ALL": 20,
            "TRIPS_ALL": 40,
        },
        {
            "route_name": "101",
            "STOP_ID": 2133,
            "TIME_PERIOD": "AM",
            "DIRECTION_NAME": "SB",
            "BOARD_ALL": 5,
            "ALIGHT_ALL": 30,
            "TRIPS_ALL": 40,
        },
        # Same stop on another route stays a separate route/stop record.
        {
            "route_name": "202",
            "STOP_ID": 2133,
            "TIME_PERIOD": "AM",
            "DIRECTION_NAME": "NB",
            "BOARD_ALL": 7,
            "ALIGHT_ALL": 1,
            "TRIPS_ALL": 12,
        },
        # Not in the stop filter -> dropped.
        {
            "route_name": "101",
            "STOP_ID": 9999,
            "TIME_PERIOD": "AM",
            "DIRECTION_NAME": "NB",
            "BOARD_ALL": 100,
            "ALIGHT_ALL": 100,
            "TRIPS_ALL": 40,
        },
    ]
    monkeypatch.setattr(target, "EXCEL_FILE", _write_workbook(tmp_path / "rc.xlsx", rows))
    monkeypatch.setattr(target, "STOP_FILTER_LIST", ["2133.0", "4444"])

    out = target.read_and_filter_ridership_data()

    by_route = out.set_index("ROUTE_NAME")
    assert list(out["STOP_ID"].unique()) == ["2133"]
    assert by_route.loc["101", "XBOARDINGS"] == 1208.0
    assert by_route.loc["101", "XALIGHTINGS"] == 60.0
    assert by_route.loc["101", "TOTAL"] == 1268.0
    assert by_route.loc["202", "TOTAL"] == 8.0
    assert "TRIPS_ALL" not in out.columns


def test_read_and_filter_applies_direction_and_time_filters(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {
            "STOP_ID": "2133",
            "TIME_PERIOD": "AM",
            "DIRECTION_NAME": "NB",
            "XBOARDINGS": 1,
            "XALIGHTINGS": 2,
        },
        {
            "STOP_ID": "2133",
            "TIME_PERIOD": "PM",
            "DIRECTION_NAME": "NB",
            "XBOARDINGS": 10,
            "XALIGHTINGS": 20,
        },
        {
            "STOP_ID": "2133",
            "TIME_PERIOD": "AM",
            "DIRECTION_NAME": "SB",
            "XBOARDINGS": 100,
            "XALIGHTINGS": 200,
        },
    ]
    monkeypatch.setattr(target, "EXCEL_FILE", _write_workbook(tmp_path / "rc.xlsx", rows))
    monkeypatch.setattr(target, "TIME_PERIOD_FILTER_LIST", [" am "])
    monkeypatch.setattr(target, "DIRECTION_FILTER_LIST", ["nb"])

    out = target.read_and_filter_ridership_data()

    assert out[["XBOARDINGS", "XALIGHTINGS"]].to_numpy().tolist() == [[1.0, 2.0]]


def test_read_and_filter_reports_nonnumeric_excel_row(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"STOP_ID": "2133", "XBOARDINGS": 1, "XALIGHTINGS": 2},
        {"STOP_ID": "2134", "XBOARDINGS": "n/a", "XALIGHTINGS": 2},
    ]
    monkeypatch.setattr(target, "EXCEL_FILE", _write_workbook(tmp_path / "rc.xlsx", rows))
    with pytest.raises(ValueError, match=r"XBOARDINGS values at Excel rows \[3\]"):
        target.read_and_filter_ridership_data()


def test_read_and_filter_requires_route_column_when_splitting(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"STOP_ID": "2133", "XBOARDINGS": 1, "XALIGHTINGS": 2}]
    monkeypatch.setattr(target, "EXCEL_FILE", _write_workbook(tmp_path / "rc.xlsx", rows))
    monkeypatch.setattr(target, "SPLIT_BY_ROUTE", True)
    with pytest.raises(ValueError, match="missing route column 'ROUTE_NAME'"):
        target.read_and_filter_ridership_data()


def test_read_and_filter_rejects_summary_mixed_with_detail(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"STOP_ID": "2133", "DIRECTION_NAME": "NB", "XBOARDINGS": 1, "XALIGHTINGS": 2},
        {"STOP_ID": "2133", "DIRECTION_NAME": "Both Directions", "XBOARDINGS": 1, "XALIGHTINGS": 2},
    ]
    monkeypatch.setattr(target, "EXCEL_FILE", _write_workbook(tmp_path / "rc.xlsx", rows))
    with pytest.raises(ValueError, match="DIRECTION_NAME contains summary and detail"):
        target.read_and_filter_ridership_data()


# --- GIS steps (arcpy stubbed) -------------------------------------------------


class _FakeUpdateCursor:
    def __init__(self, rows: list[list[object]]) -> None:
        self.rows = rows
        self.updated: list[list[object]] = []

    def __enter__(self) -> _FakeUpdateCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def __iter__(self) -> Iterator[list[object]]:
        return iter([list(row) for row in self.rows])

    def updateRow(self, row: list[object]) -> None:  # arcpy cursor method name
        self.updated.append(row)


def test_update_bus_stops_ridership_matches_numeric_key_field(
    target: ModuleType, tmp_path: Path
) -> None:
    cursor = _FakeUpdateCursor([[2133.0, None, None, None], [9999.0, None, None, None]])
    target.arcpy.da.UpdateCursor = mock.MagicMock(return_value=cursor)
    joined = pd.DataFrame(
        {"stop_code": ["2133"], "XBOARDINGS": [5.0], "XALIGHTINGS": [3.0], "TOTAL": [8.0]}
    )

    target.update_bus_stops_ridership(str(tmp_path / "stops.shp"), joined, "stop_code")

    assert cursor.updated == [[2133.0, 5.0, 3.0, 8.0], [9999.0, 0, 0, 0]]


def test_single_run_validates_ridership_before_creating_gis_outputs(
    target: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_fc = mock.MagicMock()
    monkeypatch.setattr(target, "create_bus_stops_feature_class", create_fc)
    monkeypatch.setattr(
        target, "read_and_filter_ridership_data", mock.MagicMock(side_effect=ValueError("bad"))
    )
    with pytest.raises(ValueError, match="bad"):
        target.process_stops_for_single_run()
    with pytest.raises(ValueError, match="bad"):
        target.process_stops_per_route()
    create_fc.assert_not_called()


def test_main_checks_stop_filter_file_before_creating_folders(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    monkeypatch.setattr(target, "BUS_STOPS_INPUT", str(tmp_path / "feed.zip"))
    monkeypatch.setattr(target, "EXCEL_FILE", str(tmp_path / "rc.xlsx"))
    monkeypatch.setattr(target, "OUTPUT_FOLDER", str(out_dir))
    monkeypatch.setattr(target, "SHAPEFILE_DIR", str(out_dir / "shapefiles"))
    monkeypatch.setattr(target, "POLYGON_LAYER", "")
    monkeypatch.setattr(target, "STOP_FILTER_FILE", str(tmp_path / "missing.txt"))

    with pytest.raises(FileNotFoundError):
        target.main()
    assert not out_dir.exists()
