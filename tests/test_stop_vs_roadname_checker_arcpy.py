"""Tests for scripts/gtfs_data_quality/stop_vs_roadname_checker_arcpy.py.

ArcPy is unavailable outside ArcGIS Pro, so a minimal stand-in module is installed
for the import. The pandas and matching logic is exercised directly; ``main()``
runs with its geoprocessing steps replaced by fakes.
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
import types
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

MODULE = "scripts.gtfs_data_quality.stop_vs_roadname_checker_arcpy"


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    """Import the script against a stand-in ``arcpy`` without leaking either module."""
    stub = types.ModuleType("arcpy")
    stub.env = types.SimpleNamespace(overwriteOutput=False)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "arcpy", stub)
    sys.modules.pop(MODULE, None)
    yield importlib.import_module(MODULE)
    sys.modules.pop(MODULE, None)


def _stops(*rows: tuple[str, str]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["stop_id", "stop_name"])


# ---------------------------------------------------------------------------
# load_gtfs_stops
# ---------------------------------------------------------------------------


def test_load_gtfs_stops_keeps_literal_na_and_drops_blank_coords(
    mod: types.ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "stops.txt").write_text(
        "stop_id,stop_name,stop_lat,stop_lon\nNA,NA,38.9,-77.0\nS2,Station, , \nS3,Main,,\n",
        encoding="utf-8",
    )
    df = mod.load_gtfs_stops(str(tmp_path))
    assert df["stop_id"].tolist() == ["NA"]
    assert df["stop_name"].tolist() == ["NA"]
    assert df["stop_lat"].tolist() == [38.9]


def test_load_gtfs_stops_reads_zipped_feed(mod: types.ModuleType, tmp_path: Path) -> None:
    zipped = tmp_path / "feed.zip"
    with zipfile.ZipFile(zipped, "w") as zf:
        zf.writestr("feed/stops.txt", "stop_id,stop_name,stop_lat,stop_lon\nNA,NA,38.9,-77.0\n")
    df = mod.load_gtfs_stops(str(zipped))
    assert df["stop_id"].tolist() == ["NA"]
    assert df["stop_lon"].tolist() == [-77.0]


def test_load_gtfs_stops_missing_stops_raises(mod: types.ModuleType, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="stops.txt"):
        mod.load_gtfs_stops(str(tmp_path))


# ---------------------------------------------------------------------------
# normalize_street
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("St Johns Rd", "st johns"),
        ("Johns Rd", "johns"),
        ("St Paul St", "st paul"),
        ("Mount St Albans Rd", "mount st albans"),
        ("N St Johns Rd", "n st johns"),
        ("N St NW", "n nw"),
        ("St", "st"),
    ],
)
def test_normalize_street_strips_only_last_non_leading_modifier(
    mod: types.ModuleType, name: str, expected: str
) -> None:
    assert mod.normalize_street(name, {"st", "rd"}) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Buckley's Gate Dr", "buckleys gate"),
        ("Buckley’s Gate Dr", "buckleys gate"),
        ("Buckleys Gate Dr", "buckleys gate"),
        ("Franconia-Springfield Pkwy", "franconia springfield"),
        ("Franconia Springfield Pkwy", "franconia springfield"),
        ("U.S.G.S Dr", "usgs"),
        ("Mt. Vernon Hwy", "mt vernon"),
    ],
)
def test_normalize_street_drops_apostrophes_and_periods_spaces_hyphens(
    mod: types.ModuleType, name: str, expected: str
) -> None:
    assert mod.normalize_street(name, {"dr", "pkwy", "hwy"}) == expected


def test_normalize_street_ignores_empty_modifier(mod: types.ModuleType) -> None:
    # "" in the pattern matched at the end of every name, so nothing was removed.
    assert mod.normalize_street("Johns Rd", {"st", "rd", ""}) == "johns"
    assert mod.normalize_street("St Johns Rd", {"st", "rd", ""}) == "st johns"


# ---------------------------------------------------------------------------
# modifiers_from_roads
# ---------------------------------------------------------------------------


def test_modifiers_from_roads_skips_blank_values(mod: types.ModuleType) -> None:
    rows = [("RD",), (" St ",), ("    ",), ("",), (None,), ("rd",)]

    class _Cursor:
        def __enter__(self) -> list[tuple[Any]]:
            return rows

        def __exit__(self, *exc: object) -> None:
            return None

    mod.arcpy.da = types.SimpleNamespace(SearchCursor=lambda *a, **k: _Cursor())
    # ArcPy reads an empty shapefile text field as spaces; it must not become "".
    assert mod.modifiers_from_roads("roads_proj", "RW_TYPE_US") == {"rd", "st"}


# ---------------------------------------------------------------------------
# split_stop_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stop_name",
    ["Mainn St & Elm St", "Mainn St&Elm St", "Mainn St@Elm St", "Mainn St + Elm St"],
)
def test_split_stop_name_splits_symbols_with_or_without_spaces(
    mod: types.ModuleType, stop_name: str
) -> None:
    assert mod.split_stop_name(stop_name, {"st"}) == ["mainn", "elm"]


def test_split_stop_name_keeps_and_inside_words(mod: types.ModuleType) -> None:
    assert mod.split_stop_name("Anderson Rd and Elm St", set()) == ["anderson rd", "elm st"]


@pytest.mark.parametrize(
    "stop_name",
    [
        "Richmond Hwy at Lockhed Blvd",
        "RICHMOND HWY AT LOCKHED BLVD",
        "Intersection of Richmond Hwy and Lockhed Blvd",
        "Intersection of Richmond Hwy & Lockhed Blvd",
    ],
)
def test_split_stop_name_splits_at_and_leading_intersection_of(
    mod: types.ModuleType, stop_name: str
) -> None:
    assert mod.split_stop_name(stop_name, {"hwy", "blvd"}) == ["richmond", "lockhed"]


def test_split_stop_name_keeps_at_inside_words(mod: types.ModuleType) -> None:
    assert mod.split_stop_name("Battery Ln", {"ln"}) == ["battery"]


# ---------------------------------------------------------------------------
# detect_typos
# ---------------------------------------------------------------------------


def test_detect_typos_skips_stop_without_nearby_roads(mod: types.ModuleType) -> None:
    # Stop 9 has no roads in its buffer; it must not be compared region-wide.
    stop2roads = {"1": {"main": {"Main St"}}}
    out = mod.detect_typos(_stops(("9", "Mainn St")), stop2roads, {"st"}, 80)
    assert out.empty


def test_detect_typos_reports_only_originals_inside_buffer(mod: types.ModuleType) -> None:
    # "Main Rd" elsewhere also normalizes to "main" but is not in this buffer.
    stop2roads = {"1": {"main": {"Main St"}}}
    out = mod.detect_typos(_stops(("1", "Mainn St")), stop2roads, {"st", "rd"}, 80)
    assert out["similar_road_name_orig"].tolist() == ["Main St"]


def test_detect_typos_flags_typo_after_at(mod: types.ModuleType) -> None:
    # Unsplit, "richmond at lockhed" scored 51.9 against "lockheed" and was dropped.
    stop2roads = {"1": {"richmond": {"Richmond Hwy"}, "lockheed": {"Lockheed Blvd"}}}
    stops = _stops(("1", "Richmond Hwy at Lockhed Blvd"))
    out = mod.detect_typos(stops, stop2roads, {"hwy", "blvd"}, 80)
    assert out["street_in_stop_name"].tolist() == ["lockhed"]
    assert out["similar_road_name_orig"].tolist() == ["Lockheed Blvd"]


def test_detect_typos_flags_dropped_saint(mod: types.ModuleType) -> None:
    # Stripping every "St" made both names "mount albans", so the exact-match skip hid them.
    mods = {"st", "rd"}
    stop2roads = {"1": {mod.normalize_street("Mount Albans Rd", mods): {"Mount Albans Rd"}}}
    out = mod.detect_typos(_stops(("1", "Mount St Albans Rd")), stop2roads, mods, 80)
    assert out["street_in_stop_name"].tolist() == ["mount st albans"]
    assert out["similar_road_name_orig"].tolist() == ["Mount Albans Rd"]


@pytest.mark.parametrize(
    ("stop_name", "road", "score"),
    [("Geble Rd", "Glebe Rd", 80.0), ("Alaamba Ave", "Alabama Ave", 85.7)],
)
def test_detect_typos_filters_on_reported_score(
    mod: types.ModuleType, stop_name: str, road: str, score: float
) -> None:
    # get_close_matches scored (road, fragment): 60.0 and 71.4 here, below 80,
    # so these pairs were dropped though their reported score meets it.
    mods = {"rd", "ave"}
    stop2roads = {"1": {mod.normalize_street(road, mods): {road}}}
    out = mod.detect_typos(_stops(("1", stop_name)), stop2roads, mods, 80)
    assert out["similar_road_name_orig"].tolist() == [road]
    assert out["similarity_score"].tolist() == [score]


def test_detect_typos_reports_at_most_three_roads(mod: types.ModuleType) -> None:
    # "mainn" scores 88.9 against "main" and 80.0 against the other three.
    stop2roads = {"1": {name: {name.title()} for name in ("main", "maine", "mains", "mainz")}}
    out = mod.detect_typos(_stops(("1", "Mainn")), stop2roads, set(), 80)
    assert len(out) == 3
    assert out["similar_road_name_clean"].iloc[0] == "main"


def test_detect_typos_never_reports_below_threshold(mod: types.ModuleType) -> None:
    # Reported order scores 69.6; the old filter order scored 87.0.
    stop2roads = {"1": {"connecticut": {"Connecticut"}}}
    assert mod.detect_typos(_stops(("1", "Connecttiuct")), stop2roads, set(), 80).empty


def test_detect_typos_empty_result_keeps_columns(mod: types.ModuleType) -> None:
    out = mod.detect_typos(_stops(("1", "Main St")), {"1": {"main": {"Main St"}}}, {"st"}, 80)
    assert out.empty
    assert "similar_road_name_orig" in out.columns


# ---------------------------------------------------------------------------
# make_stops_fc
# ---------------------------------------------------------------------------


def test_make_stops_fc_sets_text_field_lengths(mod: types.ModuleType) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _Cursor:
        def __enter__(self) -> _Cursor:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def insertRow(self, row: list[Any]) -> None:  # noqa: N802 - arcpy API name
            pass

    arcpy = mod.arcpy
    arcpy.Exists = lambda path: False
    arcpy.SpatialReference = lambda wkid: wkid
    arcpy.management = types.SimpleNamespace(
        CreateFeatureclass=lambda *a, **k: None,
        AddField=lambda *a, **k: calls.append((a, k)),
    )
    arcpy.da = types.SimpleNamespace(InsertCursor=lambda *a, **k: _Cursor())

    long_id = "x" * 60
    df = pd.DataFrame(
        {"stop_id": ["1", long_id], "stop_name": ["A", "B"], "stop_lat": [0, 0], "stop_lon": [0, 0]}
    )
    mod.make_stops_fc(df, "work.gdb/stops_raw", 4326)

    lengths = {a[1]: k["field_length"] for a, k in calls}
    assert lengths == {"stop_id": 60, "stop_name": 255}
    assert all(len(a) == 3 for a, _ in calls)  # nothing passed as field_precision


# ---------------------------------------------------------------------------
# safe_project_or_copy
# ---------------------------------------------------------------------------


def _fake_projection(
    mod: types.ModuleType, src_name: str, src_wkid: int, project_fails: bool = False
) -> list[str]:
    """Fake the geoprocessing ``safe_project_or_copy`` uses; return the tools it runs."""
    calls: list[str] = []
    created: set[str] = set()

    class ExecuteError(Exception):
        pass

    def project(in_fc: str, out_fc: str, sr: Any) -> None:
        calls.append("Project")
        if project_fails:
            raise ExecuteError("ERROR 999999: simulated failure")
        created.add(out_fc)

    def copy(in_fc: str, out_fc: str) -> None:
        calls.append("CopyFeatures")
        created.add(out_fc)

    arcpy = mod.arcpy
    arcpy.ExecuteError = ExecuteError
    arcpy.Exists = lambda path: path in created
    arcpy.Describe = lambda path: types.SimpleNamespace(
        spatialReference=types.SimpleNamespace(name=src_name, factoryCode=src_wkid)
    )
    arcpy.SpatialReference = lambda wkid: types.SimpleNamespace(name="Target", factoryCode=wkid)
    arcpy.management = types.SimpleNamespace(
        Project=project, CopyFeatures=copy, Delete=created.discard
    )
    return calls


def test_safe_project_or_copy_projects_other_sr(mod: types.ModuleType) -> None:
    calls = _fake_projection(mod, "GCS_WGS_1984", 4326)
    mod.safe_project_or_copy("roads.shp", "work.gdb/roads_proj", 2248)
    assert calls == ["Project"]


def test_safe_project_or_copy_copies_when_already_in_target_sr(mod: types.ModuleType) -> None:
    calls = _fake_projection(mod, "NAD_1983_StatePlane_Maryland_FIPS_1900_Feet", 2248)
    mod.safe_project_or_copy("roads.shp", "work.gdb/roads_proj", 2248)
    assert calls == ["CopyFeatures"]


def test_safe_project_or_copy_failed_projection_stops(mod: types.ModuleType) -> None:
    # The old fallback copied the input unprojected and carried on.
    calls = _fake_projection(mod, "GCS_WGS_1984", 4326, project_fails=True)
    with pytest.raises(RuntimeError, match="Could not project roads.shp to WKID 2248"):
        mod.safe_project_or_copy("roads.shp", "work.gdb/roads_proj", 2248)
    assert calls == ["Project"]


def test_safe_project_or_copy_unknown_sr_stops_before_projecting(mod: types.ModuleType) -> None:
    calls = _fake_projection(mod, "Unknown", 0)
    with pytest.raises(RuntimeError, match="no defined coordinate system"):
        mod.safe_project_or_copy("roads.shp", "work.gdb/roads_proj", 2248)
    assert calls == []


# ---------------------------------------------------------------------------
# main (geoprocessing faked)
# ---------------------------------------------------------------------------


def _run_main(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stop_name: str,
    col_map: dict[str, str],
    nearby_roads: list[tuple[str, float]] | None = None,
    expected_code: int = 0,
) -> pd.DataFrame:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir(exist_ok=True)
    (gtfs / "stops.txt").write_text(
        f"stop_id,stop_name,stop_lat,stop_lon\n1,{stop_name},38.9,-77.0\n", encoding="utf-8"
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)

    road_names = ["Main St"]

    def fake_modifiers(fc: str, fld: str) -> set[str]:
        # Mirrors modifiers_from_roads: unique lower-cased values of ``fld``.
        values = {"FULLNAME": road_names, "RW_TYPE_US": ["St"]}[fld]
        return {v.lower() for v in values}

    def fake_candidates(join_fc: str, fullname: str, mods: set[str]) -> dict[str, Any]:
        return {"1": {mod.normalize_street(n, mods): {n} for n in road_names}}

    for name in ("make_stops_fc", "safe_project_or_copy", "buffer_fc", "spatial_join_fc"):
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    monkeypatch.setattr(mod, "create_work_gdb", lambda base: str(tmp_path / "work.gdb"))
    monkeypatch.setattr(mod, "map_road_fields", lambda fc: col_map)
    monkeypatch.setattr(mod, "modifiers_from_roads", fake_modifiers)
    monkeypatch.setattr(mod, "stop_to_candidate_roads", fake_candidates)
    # Street-type check: road names and distances (US survey feet) near stop 1.
    roads_near_stop = nearby_roads if nearby_roads is not None else [("Main St", 0.0)]
    monkeypatch.setattr(mod, "within_distance_join_fc", lambda *a, **k: None)
    monkeypatch.setattr(mod, "road_distances_by_stop", lambda *a, **k: {"1": roads_near_stop})
    monkeypatch.setattr(
        mod.arcpy,
        "SpatialReference",
        lambda wkid: types.SimpleNamespace(metersPerUnit=1200 / 3937, linearUnitName="Foot_US"),
        raising=False,
    )
    monkeypatch.setattr(mod, "GTFS_FOLDER", str(gtfs))
    monkeypatch.setattr(mod, "OUTPUT_DIR", str(out_dir))

    assert mod.main() == expected_code
    return pd.read_csv(out_dir / mod.OUTPUT_CSV, dtype=str, keep_default_na=False)


def test_main_without_street_type_field_still_flags_typo(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # RW_TYPE_US unmapped: modifiers used to come from FULLNAME, blanking "Main St".
    out = _run_main(mod, monkeypatch, tmp_path, "Mainn St", {"FULLNAME": "FULLNAME"})
    assert out["similar_road_name_orig"].tolist() == ["Main St"]


def test_main_clean_rerun_replaces_stale_csv(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    col_map = {"FULLNAME": "FULLNAME", "RW_TYPE_US": "RW_TYPE_US"}
    first = _run_main(mod, monkeypatch, tmp_path, "Mainn St", col_map)
    assert first["street_in_stop_name"].tolist() == ["mainn"]

    second = _run_main(mod, monkeypatch, tmp_path, "Main St", col_map)
    assert second.empty
    assert "stop_id" in second.columns


# ---------------------------------------------------------------------------
# create_work_gdb
# ---------------------------------------------------------------------------


def test_create_work_gdb_survives_datetime_rebound_to_module(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A notebook kernel shares one namespace, so an ``import datetime`` elsewhere can
    # leave the bare name bound to the module; ``datetime.now()`` then raised.
    import datetime as datetime_module

    created: list[tuple[str, str]] = []
    monkeypatch.setattr(mod, "datetime", datetime_module, raising=False)
    monkeypatch.setattr(mod.arcpy, "Exists", lambda path: False, raising=False)
    monkeypatch.setattr(
        mod.arcpy,
        "management",
        types.SimpleNamespace(CreateFileGDB=lambda base, name: created.append((base, name))),
        raising=False,
    )

    gdb = mod.create_work_gdb(str(tmp_path))

    assert len(created) == 1
    base, name = created[0]
    assert base == str(tmp_path)
    assert re.fullmatch(r"typo_work_\d{8}_\d{6}\.gdb", name)
    assert gdb == str(tmp_path / name)


def test_main_writes_street_type_mismatches(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    col_map = {"FULLNAME": "FULLNAME", "RW_TYPE_US": "RW_TYPE_US"}
    _run_main(mod, monkeypatch, tmp_path, "Main Ave", col_map, nearby_roads=[("Main St", 50.0)])
    out = pd.read_csv(tmp_path / "out" / mod.STREET_TYPE_OUTPUT_CSV, dtype=str)
    assert out["candidate_road_name"].tolist() == ["Main St"]
    assert out["distance_unit"].tolist() == ["Foot_US"]
    # 100 ft and 200 ft expressed in US survey feet.
    assert float(out["candidate_radius"].iloc[0]) == pytest.approx(99.9998, abs=1e-4)
    assert float(out["ambiguity_radius"].iloc[0]) == pytest.approx(199.9996, abs=1e-4)


def test_main_skips_street_type_check_when_disabled(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mod, "CHECK_STREET_TYPES", False)
    col_map = {"FULLNAME": "FULLNAME", "RW_TYPE_US": "RW_TYPE_US"}
    _run_main(mod, monkeypatch, tmp_path, "Main Ave", col_map, nearby_roads=[("Main St", 50.0)])
    assert not (tmp_path / "out" / mod.STREET_TYPE_OUTPUT_CSV).exists()


# ---------------------------------------------------------------------------
# distance_in_sr_units
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "unit", "meters_per_unit", "expected"),
    [
        (100, "feet", 1200 / 3937, 99.9998),
        (100, "Feet", 0.3048, 100.0),
        (100, "meters", 1.0, 100.0),
        (100, "feet", 1.0, 30.48),
    ],
)
def test_distance_in_sr_units(
    mod: types.ModuleType, value: float, unit: str, meters_per_unit: float, expected: float
) -> None:
    assert mod.distance_in_sr_units(value, unit, meters_per_unit) == pytest.approx(
        expected, abs=1e-4
    )


def test_distance_in_sr_units_rejects_unknown_unit(mod: types.ModuleType) -> None:
    with pytest.raises(ValueError, match="not supported"):
        mod.distance_in_sr_units(100, "miles", 1.0)


def test_distance_in_sr_units_rejects_unprojected_sr(mod: types.ModuleType) -> None:
    with pytest.raises(ValueError, match="projected TARGET_CRS"):
        mod.distance_in_sr_units(100, "feet", 0.0)


# ---------------------------------------------------------------------------
# parse_street_type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Wolftrap Rd", ("wolftrap", "RD")),
        ("Wolftrap Road", ("wolftrap", "RD")),
        ("WILTSHIRE LA", ("wiltshire", "LN")),
        ("Park St SE", ("park se", "ST")),
        ("N Washington St", ("n washington", "ST")),
        ("St Johns Rd", ("st johns", "RD")),
        ("Old Court Rd", ("old court", "RD")),
        ("Buckley's Gate Dr", ("buckleys gate", "DR")),
        ("Broadway", ("broadway", "")),
        ("Court", ("court", "")),
        ("Columbia Pike", ("columbia", "PIKE")),
        ("Hunter Mill Crossing", ("hunter mill", "XING")),
        ("Shady Grove Place", ("shady grove", "PL")),
        ("Green Mdw", ("green", "MDW")),
        ("Elm Cutoff", ("elm cutoff", "")),
        ("", ("", "")),
    ],
)
def test_parse_street_type(mod: types.ModuleType, name: str, expected: tuple[str, str]) -> None:
    assert mod.parse_street_type(name) == expected


def test_parse_street_type_non_string_is_empty(mod: types.ModuleType) -> None:
    assert mod.parse_street_type(None) == ("", "")


# ---------------------------------------------------------------------------
# within_distance_join_fc / road_distances_by_stop
# ---------------------------------------------------------------------------


def test_within_distance_join_fc_joins_one_to_many_within_distance(mod: types.ModuleType) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    mod.arcpy.Exists = lambda path: False
    mod.arcpy.analysis = types.SimpleNamespace(SpatialJoin=lambda *a, **k: calls.append((a, k)))
    mod.within_distance_join_fc("stops_proj", "roads_proj", "near", 200, "feet")
    assert calls == [
        (
            ("stops_proj", "roads_proj", "near"),
            {
                "join_operation": "JOIN_ONE_TO_MANY",
                "join_type": "KEEP_COMMON",
                "match_option": "WITHIN_A_DISTANCE",
                "search_radius": "200 feet",
            },
        )
    ]


def test_road_distances_by_stop_pairs_joined_features(mod: types.ModuleType) -> None:
    class _Geom:
        def __init__(self, y: float) -> None:
            self.y = y

        def distanceTo(self, other: _Geom) -> float:  # noqa: N802 - arcpy API name
            return abs(self.y - other.y)

    tables: dict[str, list[tuple[Any, ...]]] = {
        # TARGET_FID, JOIN_FID; -1 marks a stop with no road in range.
        "near": [(1, 10), (1, 11), (2, -1), (3, 10)],
        "stops": [(1, _Geom(0), "S1"), (2, _Geom(0), "S2"), (3, _Geom(500), "S3")],
        "roads": [(10, _Geom(30), "Main St"), (11, _Geom(80), "Main Ave"), (12, _Geom(5), "X")],
    }

    class _Cursor:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self.rows = rows

        def __enter__(self) -> list[tuple[Any, ...]]:
            return self.rows

        def __exit__(self, *exc: object) -> None:
            return None

    mod.arcpy.da = types.SimpleNamespace(SearchCursor=lambda fc, fields: _Cursor(tables[fc]))
    out = mod.road_distances_by_stop("near", "stops", "roads", "FULLNAME")
    assert out == {"S1": [("Main St", 30), ("Main Ave", 80)], "S3": [("Main St", 470)]}


# ---------------------------------------------------------------------------
# detect_street_type_mismatches
# ---------------------------------------------------------------------------


def _type_check(
    mod: types.ModuleType,
    stop_name: str,
    roads: list[tuple[str, float]],
    candidate: float = 100.0,
    ambiguity: float = 200.0,
) -> pd.DataFrame:
    return mod.detect_street_type_mismatches(
        _stops(("1", stop_name)), {"1": roads}, candidate, ambiguity, "Foot_US"
    )


def test_street_type_flags_mismatch_within_candidate_radius(mod: types.ModuleType) -> None:
    out = _type_check(mod, "Wolftrap Dr", [("Wolftrap Rd", 30.0)])
    assert out.to_dict("records") == [
        {
            "stop_id": "1",
            "stop_name": "Wolftrap Dr",
            "street_in_stop_name": "wolftrap dr",
            "issue_type": "street_type_mismatch",
            "street_base": "wolftrap",
            "stop_street_type": "DR",
            "road_street_type": "RD",
            "candidate_road_name": "Wolftrap Rd",
            "candidate_distance": 30.0,
            "distance_unit": "Foot_US",
            "candidate_radius": 100.0,
            "ambiguity_radius": 200.0,
        }
    ]


def test_street_type_candidate_radius_is_inclusive(mod: types.ModuleType) -> None:
    assert len(_type_check(mod, "Wolftrap Dr", [("Wolftrap Rd", 100.0)])) == 1


def test_street_type_skips_road_beyond_candidate_radius(mod: types.ModuleType) -> None:
    assert _type_check(mod, "Wolftrap Dr", [("Wolftrap Rd", 150.0)]).empty


def test_street_type_competing_type_within_ambiguity_radius_suppresses(
    mod: types.ModuleType,
) -> None:
    assert _type_check(mod, "Larne Dr", [("Larne Ct", 30.0), ("Larne Rd", 150.0)]).empty


def test_street_type_ignores_roads_beyond_ambiguity_radius(mod: types.ModuleType) -> None:
    # The join can return a road just past the radius; it must not count.
    out = _type_check(mod, "Larne Dr", [("Larne Ct", 30.0), ("Larne Rd", 250.0)])
    assert out["road_street_type"].tolist() == ["CT"]


def test_street_type_same_base_road_without_type_suppresses(mod: types.ModuleType) -> None:
    assert _type_check(mod, "Elm Ave", [("Elm St", 30.0), ("Elm", 150.0)]).empty


def test_street_type_equivalent_spelling_is_not_a_mismatch(mod: types.ModuleType) -> None:
    assert _type_check(mod, "Main St", [("Main Street", 30.0)]).empty


def test_street_type_reports_closest_of_equivalent_variants(mod: types.ModuleType) -> None:
    roads = [("Main Street", 60.0), ("Main St", 30.0), ("Main St", 80.0)]
    out = _type_check(mod, "Main Ave", roads)
    assert out["candidate_road_name"].tolist() == ["Main St"]
    assert out["candidate_distance"].tolist() == [30.0]


def test_street_type_checks_each_street_in_intersection_name(mod: types.ModuleType) -> None:
    out = _type_check(mod, "Oak Ave & Elm Rd", [("Oak St", 30.0), ("Elm Rd", 40.0)])
    assert out["street_in_stop_name"].tolist() == ["oak ave"]


def test_street_type_keeps_trailing_direction_in_base(mod: types.ModuleType) -> None:
    assert len(_type_check(mod, "Park St SE", [("Park Ave SE", 30.0)])) == 1
    assert _type_check(mod, "Park St SE", [("Park Ave NE", 30.0)]).empty


@pytest.mark.parametrize(
    ("stop_name", "road"),
    [("Broadway", "Broadway St"), ("Elm Cutoff", "Elm Rd")],
)
def test_street_type_skips_stop_without_recognized_type(
    mod: types.ModuleType, stop_name: str, road: str
) -> None:
    assert _type_check(mod, stop_name, [(road, 30.0)]).empty


def test_street_type_skips_stop_without_nearby_roads(mod: types.ModuleType) -> None:
    out = mod.detect_street_type_mismatches(_stops(("9", "Main Ave")), {}, 100.0, 200.0, "Foot_US")
    assert out.empty
    assert "candidate_road_name" in out.columns


def test_street_type_ignores_null_road_name(mod: types.ModuleType) -> None:
    out = _type_check(mod, "Oak Ave", [(None, 10.0), ("Oak St", 30.0)])  # type: ignore[list-item]
    assert out["candidate_road_name"].tolist() == ["Oak St"]


@pytest.mark.parametrize(
    ("candidate", "ambiguity"),
    [(0.0, 200.0), (300.0, 200.0), (float("nan"), 200.0), (100.0, float("inf"))],
)
def test_street_type_rejects_invalid_radii(
    mod: types.ModuleType, candidate: float, ambiguity: float
) -> None:
    with pytest.raises(ValueError, match="candidate_distance <= ambiguity_distance"):
        _type_check(mod, "Main St", [("Main Rd", 30.0)], candidate, ambiguity)


# ---------------------------------------------------------------------------
# run log
# ---------------------------------------------------------------------------


def test_main_writes_run_log_next_to_each_output(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    col_map = {"FULLNAME": "FULLNAME", "RW_TYPE_US": "RW_TYPE_US"}
    _run_main(mod, monkeypatch, tmp_path, "Main Ave", col_map, nearby_roads=[("Main St", 50.0)])
    out_dir = tmp_path / "out"
    for name, log_name in [
        (mod.OUTPUT_CSV, "potential_typos_runlog.txt"),
        (mod.STREET_TYPE_OUTPUT_CSV, "street_type_mismatches_runlog.txt"),
    ]:
        log = (out_dir / log_name).read_text(encoding="utf-8")
        assert f"Output file:   {out_dir / name}" in log
        assert "Roadway field mapping: FULLNAME -> FULLNAME, RW_TYPE_US -> RW_TYPE_US" in log
        assert f"Work geodatabase: {tmp_path / 'work.gdb'}" in log
        assert "Street-type mismatches: 1" in log
        assert "STREET_TYPE_CANDIDATE_DISTANCE" in log  # verbatim CONFIGURATION
        assert "=== BEGIN CONFIG ===" not in log


def test_main_run_log_when_street_type_check_disabled(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mod, "CHECK_STREET_TYPES", False)
    _run_main(mod, monkeypatch, tmp_path, "Main Ave", {"FULLNAME": "FULLNAME"})
    out_dir = tmp_path / "out"
    log = (out_dir / "potential_typos_runlog.txt").read_text(encoding="utf-8")
    assert "Street-type check: disabled" in log
    assert not (out_dir / "street_type_mismatches_runlog.txt").exists()


@pytest.mark.parametrize(("require", "expected_code"), [(True, 1), (False, 0)])
def test_main_run_log_failure_respects_require_run_log(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    require: bool,
    expected_code: int,
) -> None:
    def _no_markers(_source_file: object) -> str:
        raise ValueError("Config markers not found")

    monkeypatch.setattr(mod, "extract_config_block", _no_markers)
    monkeypatch.setattr(mod, "REQUIRE_RUN_LOG", require)
    col_map = {"FULLNAME": "FULLNAME"}
    out = _run_main(mod, monkeypatch, tmp_path, "Mainn St", col_map, expected_code=expected_code)
    assert out["similar_road_name_orig"].tolist() == ["Main St"]  # CSV comes first
    assert not list((tmp_path / "out").glob("*_runlog.txt"))


def test_write_run_log_without_source_file(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A notebook has no __file__; the log is still written, without the block.
    monkeypatch.delattr(mod, "__file__")
    assert mod.resolve_source_file() is None
    assert mod.write_run_log(tmp_path / "potential_typos.csv", ["Stops loaded: 1"])
    log = (tmp_path / "potential_typos_runlog.txt").read_text(encoding="utf-8")
    assert "Source script: <interactive>" in log
    assert "Stops loaded: 1" in log


def test_extract_config_block_reads_this_scripts_configuration(mod: types.ModuleType) -> None:
    block = mod.extract_config_block(mod.resolve_source_file())
    assert "GTFS_FOLDER" in block
    assert "REQUIRE_RUN_LOG" in block


# ---------------------------------------------------------------------------
# build_street_type_lookup (USPS Publication 28, Appendix C1)
# ---------------------------------------------------------------------------


def test_build_street_type_lookup_uses_usps_list(mod: types.ModuleType) -> None:
    lookup = mod.build_street_type_lookup({})
    assert len(mod.USPS_STREET_SUFFIXES) == 202  # 206 primary names, 4 share a standard
    assert lookup["pike"] == lookup["pikes"] == "PIKE"
    assert lookup["parks"] == "PARK"
    assert lookup["place"] == "PL"  # primary name, though not listed as a spelling
    assert lookup["mdw"] == "MDW"  # MEADOW's standard, also listed under MEADOWS
    assert lookup["meadows"] == "MDWS"
    assert lookup["tpke"] == "TPKE"  # standards map to themselves
    assert "la" not in lookup  # not in Publication 28


def test_build_street_type_lookup_local_aliases_take_precedence(mod: types.ModuleType) -> None:
    lookup = mod.build_street_type_lookup({"LA": "ln", "lake": ""})
    assert lookup["la"] == "LN"
    assert mod.parse_street_type("Burke Lake", lookup) == ("burke lake", "")


def test_street_type_flags_pike(mod: types.ModuleType) -> None:
    out = _type_check(mod, "Columbia Rd", [("Columbia Pike", 30.0)])
    assert out["road_street_type"].tolist() == ["PIKE"]


def test_street_type_lists_match_geopandas_script(mod: types.ModuleType) -> None:
    # The two scripts carry separate copies; read the other one's as data.
    source = Path("scripts/gtfs_data_quality/stop_vs_roadname_checker_gpd.py").read_text(
        encoding="utf-8"
    )
    values = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            name = getattr(target, "id", "")
            if name in ("USPS_STREET_SUFFIXES", "STREET_TYPE_ALIASES") and node.value is not None:
                values[name] = ast.literal_eval(node.value)
    assert values["USPS_STREET_SUFFIXES"] == mod.USPS_STREET_SUFFIXES
    assert values["STREET_TYPE_ALIASES"] == mod.STREET_TYPE_ALIASES
