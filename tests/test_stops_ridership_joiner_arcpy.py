"""Tests for scripts/ridership_tools/stops_ridership_joiner_arcpy.py (arcpy stubbed)."""

from __future__ import annotations

import importlib
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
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
    zipped = FIXTURES / "mock_gtfs_dc.zip"
    monkeypatch.setattr(target, "OUTPUT_FOLDER", str(tmp_path / "out"))

    table = Path(target.resolve_stops_table(str(zipped)))

    assert table == tmp_path / "out" / "stops_from_zip_tmp.txt"
    with zipfile.ZipFile(zipped) as zf:
        assert table.read_bytes() == zf.read("dc/stops.txt")


def test_read_gtfs_table_reads_zipped_feed(target: ModuleType) -> None:
    zipped = str(FIXTURES / "mock_gtfs_dc.zip")
    routes = target._read_gtfs_table(zipped, "routes.txt", ["route_id", "route_short_name"])
    assert isinstance(routes, pd.DataFrame) and not routes.empty


def test_read_gtfs_table_missing_file_exits(target: ModuleType, tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        target._read_gtfs_table(str(tmp_path), "shapes.txt", ["shape_id"])


def test_polygon_rows_to_drop_keeps_lowest_id_per_stop(target: ModuleType) -> None:
    rows = [
        (1, 10, "B"),  # stop 10 on the edge B and A share
        (2, 10, "A"),
        (3, 20, "B"),  # stop 20 inside B only
        (4, 30, None),  # stop 30 outside every polygon (KEEP_ALL row)
        (5, 40, " "),  # stop 40 touches a blank-ID polygon and Z
        (6, 40, "Z"),
        (7, 50, "C"),  # stop 50 touches two polygons sharing an ID
        (8, 50, "C"),
    ]
    assert target._polygon_rows_to_drop(rows) == {1, 5, 8}


def test_spatial_join_assigns_shared_edge_stop_once(
    target: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [[1, 0, "B"], [2, 0, "A"], [3, 1, "B"]]
    deleted: list[int] = []

    class _Cursor:
        def __init__(self, data: list) -> None:
            self._data = data
            self._current: object = None

        def __enter__(self) -> "_Cursor":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def __iter__(self) -> Iterator[list]:
            for row in self._data:
                self._current = row
                yield row

        def deleteRow(self) -> None:  # noqa: N802 - arcpy's name
            deleted.append(self._current[0])

    def search(fc: str, fields: list) -> _Cursor:
        if fields[0] == "OID@":
            return _Cursor([list(r) for r in rows])
        return _Cursor([])

    def update(fc: str, fields: list) -> _Cursor:
        return _Cursor([[r[0]] for r in rows])

    arcpy = target.arcpy
    arcpy.ListFields.return_value = [
        SimpleNamespace(name=n) for n in ("FID", "TARGET_FID", "JOIN_FID", "GEOID")
    ]
    arcpy.da.SearchCursor.side_effect = search
    arcpy.da.UpdateCursor.side_effect = update
    monkeypatch.setattr(target, "POLYGON_LAYER", "polys.shp")
    monkeypatch.setattr(target, "OUTPUT_CSV", str(tmp_path / "out.csv"))

    target.spatial_join_bus_stops_to_polygons("stops.shp", ["stop_code", "GEOID"])

    kwargs = arcpy.SpatialJoin_analysis.call_args.kwargs
    assert kwargs["join_operation"] == "JOIN_ONE_TO_MANY"
    assert kwargs["match_option"] == "INTERSECT"
    assert deleted == [1]
