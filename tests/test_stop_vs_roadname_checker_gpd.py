"""Tests for scripts/gtfs_data_quality/stop_vs_roadname_checker_gpd.py."""

from __future__ import annotations

import logging
import sys
import zipfile
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, Point

script_dir = Path("scripts/gtfs_data_quality").resolve()
if str(script_dir) not in sys.path:
    sys.path.append(str(script_dir))

import stop_vs_roadname_checker_gpd as target  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
TARGET_CRS = "EPSG:32618"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_stops_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _extract_dc_gtfs(tmp_path: Path) -> Path:
    with zipfile.ZipFile(FIXTURES / "gtfs" / "mock_gtfs_dc.zip") as zf:
        zf.extractall(tmp_path)
    dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
    return dirs[0]


def _extract_dc_roads(tmp_path: Path) -> Path:
    road_dir = tmp_path / "roads"
    road_dir.mkdir(exist_ok=True)
    with zipfile.ZipFile(FIXTURES / "local_gis" / "output_road_shps_dc.zip") as zf:
        zf.extractall(road_dir)
    return road_dir / "dc_road_centerlines.shp"


def _make_roads_gdf(names: list[str], crs: str = TARGET_CRS) -> gpd.GeoDataFrame:
    """Build a minimal roads GeoDataFrame with FULLNAME and related columns."""
    lines = [LineString([(0, i * 100), (1000, i * 100)]) for i in range(len(names))]
    return gpd.GeoDataFrame(
        {
            "FULLNAME": names,
            "RW_PREFIX": [""] * len(names),
            "RW_TYPE_US": ["St"] * len(names),
            "RW_SUFFIX": [""] * len(names),
            "RW_SUFFIX_": [""] * len(names),
        },
        geometry=lines,
        crs=crs,
    )


# ---------------------------------------------------------------------------
# get_crs_unit
# ---------------------------------------------------------------------------


def test_get_crs_unit_returns_metre_for_utm() -> None:
    unit = target.get_crs_unit("EPSG:32618")
    assert unit is not None
    assert "metre" in unit.lower() or "meter" in unit.lower()


def test_get_crs_unit_returns_string_for_geographic_crs() -> None:
    unit = target.get_crs_unit("EPSG:4326")
    assert unit is not None
    assert isinstance(unit, str)


# ---------------------------------------------------------------------------
# convert_buffer_distance
# ---------------------------------------------------------------------------


def test_convert_feet_to_utm_metres() -> None:
    # PyProj reports UTM units as "metre"; the conversion must still work.
    result = target.convert_buffer_distance(1.0, "feet", "EPSG:32618")
    assert result == pytest.approx(0.3048, rel=1e-9)


def test_convert_meters_to_utm_metres_is_identity() -> None:
    result = target.convert_buffer_distance(15.0, "meters", "EPSG:32618")
    assert result == pytest.approx(15.0, rel=1e-12)


def test_convert_meters_to_us_survey_feet() -> None:
    # EPSG:2248 (NAD83 / Maryland (ftUS)) uses US survey feet.
    result = target.convert_buffer_distance(1.0, "meters", "EPSG:2248")
    assert result == pytest.approx(3937 / 1200, rel=1e-9)


def test_convert_feet_to_us_survey_feet_is_near_identity() -> None:
    result = target.convert_buffer_distance(100.0, "feet", "EPSG:2248")
    assert result == pytest.approx(100.0, rel=1e-5)


def test_convert_unsupported_unit_raises() -> None:
    with pytest.raises(ValueError, match="not supported"):
        target.convert_buffer_distance(1.0, "miles", "EPSG:32618")


def test_convert_geographic_crs_raises() -> None:
    with pytest.raises(ValueError, match="not a projected CRS"):
        target.convert_buffer_distance(1.0, "meters", "EPSG:4326")


# ---------------------------------------------------------------------------
# load_stops
# ---------------------------------------------------------------------------


def test_load_stops_returns_geodataframe() -> None:
    df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main St", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    gdf = target.load_stops(df)
    assert isinstance(gdf, gpd.GeoDataFrame)


def test_load_stops_geometry_is_point() -> None:
    df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main St", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    gdf = target.load_stops(df)
    assert all(isinstance(g, Point) for g in gdf.geometry)


def test_load_stops_raises_on_missing_stop_id() -> None:
    df = _make_stops_df([{"stop_name": "Main", "stop_lat": "38.9", "stop_lon": "-77.0"}])
    with pytest.raises(ValueError, match="stop_id"):
        target.load_stops(df)


def test_load_stops_raises_on_missing_stop_name() -> None:
    df = _make_stops_df([{"stop_id": "S1", "stop_lat": "38.9", "stop_lon": "-77.0"}])
    with pytest.raises(ValueError, match="stop_name"):
        target.load_stops(df)


def test_load_stops_raises_on_missing_lat_lon() -> None:
    df = _make_stops_df([{"stop_id": "S1", "stop_name": "Main"}])
    with pytest.raises(ValueError, match="stop_lat"):
        target.load_stops(df)


def test_load_stops_drops_blank_coordinates() -> None:
    df = _make_stops_df(
        [
            {"stop_id": "S1", "stop_name": "Main", "stop_lat": "38.9", "stop_lon": "-77.0"},
            {"stop_id": "P1", "stop_name": "Station", "stop_lat": "", "stop_lon": ""},
        ]
    )
    gdf = target.load_stops(df)
    assert list(gdf["stop_id"]) == ["S1"]


def test_load_stops_raises_on_non_numeric_coordinates() -> None:
    df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main", "stop_lat": "abc", "stop_lon": "-77.0"}]
    )
    with pytest.raises(ValueError):
        target.load_stops(df)


def test_load_stops_sets_correct_crs() -> None:
    df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main St", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    gdf = target.load_stops(df, crs="EPSG:4326")
    assert gdf.crs.to_epsg() == 4326


# ---------------------------------------------------------------------------
# normalize_street_name
# ---------------------------------------------------------------------------


def test_normalize_street_name_lowercases() -> None:
    result = target.normalize_street_name("Main Street", set())
    assert result == "main street"


def test_normalize_street_name_removes_modifiers() -> None:
    result = target.normalize_street_name("Main St", {"st"})
    assert "st" not in result


def test_normalize_street_name_handles_nan() -> None:
    result = target.normalize_street_name(float("nan"), set())
    assert result == ""


def test_normalize_street_name_strips_punctuation() -> None:
    result = target.normalize_street_name("Main St.", set())
    assert "." not in result


def test_normalize_street_name_collapses_spaces() -> None:
    result = target.normalize_street_name("Main   Street", set())
    assert "  " not in result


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
def test_normalize_street_name_strips_only_last_non_leading_modifier(
    name: str, expected: str
) -> None:
    assert target.normalize_street_name(name, {"st", "rd"}) == expected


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
def test_normalize_street_name_drops_apostrophes_and_periods_spaces_hyphens(
    name: str, expected: str
) -> None:
    assert target.normalize_street_name(name, {"dr", "pkwy", "hwy"}) == expected


def test_normalize_street_name_ignores_empty_modifier() -> None:
    # "" in the pattern matched at the end of every name, so nothing was removed.
    assert target.normalize_street_name("Johns Rd", {"st", "rd", ""}) == "johns"
    assert target.normalize_street_name("St Johns Rd", {"st", "rd", ""}) == "st johns"


# ---------------------------------------------------------------------------
# extract_modifiers
# ---------------------------------------------------------------------------


def test_extract_modifiers_returns_lowercase_set() -> None:
    roads = _make_roads_gdf(["Main St"])
    mapping = {"RW_TYPE_US": "RW_TYPE_US"}
    modifiers = target.extract_modifiers(roads, mapping)
    assert "st" in modifiers


def test_extract_modifiers_skips_missing_column() -> None:
    roads = _make_roads_gdf(["Main St"])
    # Map to a column that doesn't exist
    mapping: dict[str, str] = {}
    modifiers = target.extract_modifiers(roads, mapping)
    assert isinstance(modifiers, set)


# ---------------------------------------------------------------------------
# apply_roadway_column_mapping
# ---------------------------------------------------------------------------


def test_apply_roadway_column_mapping_exposes_expected_names() -> None:
    roads = gpd.GeoDataFrame(
        {"STREET_NAME": ["Main St"], "ST_TYPE": ["St"]},
        geometry=[LineString([(0, 0), (1, 0)])],
        crs=TARGET_CRS,
    )
    mapping = {"FULLNAME": "STREET_NAME", "RW_TYPE_US": "ST_TYPE"}  # expected -> actual
    mapped = target.apply_roadway_column_mapping(roads, mapping)
    assert list(mapped["FULLNAME"]) == ["Main St"]
    modifiers = target.extract_modifiers(mapped, {col: col for col in mapping})
    assert modifiers == {"st"}


# ---------------------------------------------------------------------------
# extract_street_names
# ---------------------------------------------------------------------------


def test_extract_street_names_splits_on_at() -> None:
    names = target.extract_street_names("Main St @ Oak Ave", set())
    assert len(names) == 2


def test_extract_street_names_splits_on_ampersand() -> None:
    names = target.extract_street_names("Main St & Oak Ave", set())
    assert len(names) == 2


@pytest.mark.parametrize(
    "stop_name", ["Mainn St&Elm St", "Mainn St@Elm St", "Mainn St + Elm St", "Mainn St/Elm St"]
)
def test_extract_street_names_splits_symbols_without_spaces(stop_name: str) -> None:
    assert target.extract_street_names(stop_name, {"st"}) == ["mainn", "elm"]


@pytest.mark.parametrize(
    "stop_name",
    [
        "Richmond Hwy at Lockhed Blvd",
        "RICHMOND HWY AT LOCKHED BLVD",
        "Intersection of Richmond Hwy and Lockhed Blvd",
        "Intersection of Richmond Hwy & Lockhed Blvd",
    ],
)
def test_extract_street_names_splits_at_and_leading_intersection_of(stop_name: str) -> None:
    assert target.extract_street_names(stop_name, {"hwy", "blvd"}) == ["richmond", "lockhed"]


def test_extract_street_names_keeps_at_inside_words() -> None:
    assert target.extract_street_names("Battery Ln", {"ln"}) == ["battery"]


@pytest.mark.parametrize(
    ("stop_name", "road"), [("St Johns Rd", "Johns Rd"), ("Johns Rd", "St Johns Rd")]
)
def test_compare_stop_to_roads_flags_saint_dropped_or_added(stop_name: str, road: str) -> None:
    # Stripping every "St" made both names "johns", so the exact-match skip hid them.
    mods = {"st", "rd"}
    streets = target.extract_street_names(stop_name, mods)
    roads = {target.normalize_street_name(road, mods): {road}}
    typos = target.compare_stop_to_roads("1", stop_name, streets, roads, 80)
    assert [t["similar_road_name_original"] for t in typos] == [road]


def test_compare_stop_to_roads_flags_typo_after_at() -> None:
    # Unsplit, "richmond at lockhed" scored 100 against "richmond" (token subset)
    # and 51.9 against "lockheed", so the typo was missed and Richmond misreported.
    streets = target.extract_street_names("Richmond Hwy at Lockhed Blvd", {"hwy", "blvd"})
    roads = {"richmond": {"Richmond Hwy"}, "lockheed": {"Lockheed Blvd"}}
    typos = target.compare_stop_to_roads("1", "Richmond Hwy at Lockhed Blvd", streets, roads, 80)
    assert [(t["street_in_stop_name"], t["similar_road_name_original"]) for t in typos] == [
        ("lockhed", "Lockheed Blvd")
    ]


def test_extract_street_names_single_name() -> None:
    names = target.extract_street_names("Main Street", set())
    assert len(names) == 1


def test_extract_street_names_handles_nan() -> None:
    names = target.extract_street_names(float("nan"), set())
    assert names == []


def test_extract_street_names_normalizes_parts() -> None:
    names = target.extract_street_names("Main St @ Oak Ave", {"st", "ave"})
    # Each part should have modifiers stripped
    assert all(isinstance(n, str) for n in names)


# ---------------------------------------------------------------------------
# create_buffered_stops
# ---------------------------------------------------------------------------


def test_create_buffered_stops_adds_buffered_geometry() -> None:
    df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main St", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    gdf = target.load_stops(df).to_crs(TARGET_CRS)
    buffered = target.create_buffered_stops(gdf, buffer_distance=15.0)
    assert "buffered_geometry" in buffered.columns


def test_create_buffered_stops_buffer_larger_than_point() -> None:
    df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main St", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    gdf = target.load_stops(df).to_crs(TARGET_CRS)
    buffered = target.create_buffered_stops(gdf, buffer_distance=15.0)
    # Area should be > 0 (polygon, not a point)
    assert buffered.geometry.iloc[0].area > 0


# ---------------------------------------------------------------------------
# compare_stop_to_roads
# ---------------------------------------------------------------------------


def test_compare_stop_to_roads_detects_typo() -> None:
    road_names = {"washington": {"Washington Blvd"}}
    results = target.compare_stop_to_roads(
        "S1",
        "Washingtn Blvd @ Oak",
        ["washingtn"],
        road_names,
        threshold=80,
    )
    assert [r["similar_road_name_original"] for r in results] == ["Washington Blvd"]


def test_compare_stop_to_roads_exact_match_skipped() -> None:
    road_names = {"main street": {"Main Street"}}
    results = target.compare_stop_to_roads(
        "S1",
        "Main Street @ Oak",
        ["main street"],
        road_names,
        threshold=80,
    )
    # Exact matches should be skipped (no typo)
    assert results == []


def test_compare_stop_to_roads_flags_unequal_names_scoring_100() -> None:
    # token_set_ratio scores a subset as 100; the names still differ.
    road_names = {"old mill": {"Old Mill Rd"}}
    results = target.compare_stop_to_roads("S1", "Mill @ Oak", ["mill"], road_names, 80)
    assert len(results) == 1
    assert results[0]["similarity_score"] == 100


def test_compare_stop_to_roads_returns_list() -> None:
    results = target.compare_stop_to_roads(
        "S1", "Oak Ave", ["oak ave"], {"main street": {"Main Street"}}, 80
    )
    assert isinstance(results, list)


# ---------------------------------------------------------------------------
# process_typos
# ---------------------------------------------------------------------------


def test_process_typos_returns_dataframe() -> None:
    stops_df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main @ Oak", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    stops_gdf = target.load_stops(stops_df).to_crs(TARGET_CRS)
    roads = _make_roads_gdf(["Main Street", "Oak Avenue"])
    roads["FULLNAME_clean"] = roads["FULLNAME"].apply(
        lambda x: target.normalize_street_name(x, set())
    )
    # Both roads fall inside this stop's buffer.
    join_gdf = pd.DataFrame(
        {
            "stop_id": ["S1", "S1"],
            "FULLNAME": list(roads["FULLNAME"]),
            "FULLNAME_clean": list(roads["FULLNAME_clean"]),
        }
    )
    result = target.process_typos(stops_gdf, set(), join_gdf, 80)
    assert isinstance(result, pd.DataFrame)


def test_process_typos_empty_when_no_nearby_roads() -> None:
    stops_df = _make_stops_df(
        [{"stop_id": "S1", "stop_name": "Main @ Oak", "stop_lat": "38.9", "stop_lon": "-77.0"}]
    )
    stops_gdf = target.load_stops(stops_df).to_crs(TARGET_CRS)
    roads = _make_roads_gdf(["Main Street"])
    roads["FULLNAME_clean"] = "main street"

    # Pass an empty join DataFrame so that each stop gets no local roads
    # process_typos only calls dropna/groupby on join_gdf, no geometry ops needed
    empty_join = pd.DataFrame(columns=["stop_id", "FULLNAME", "FULLNAME_clean"])
    result = target.process_typos(stops_gdf, set(), empty_join, 80)
    assert result.empty


def test_process_typos_logs_stops_not_assessed(caplog: pytest.LogCaptureFixture) -> None:
    stops_df = _make_stops_df(
        [
            {"stop_id": sid, "stop_name": "Mainn St", "stop_lat": "38.9", "stop_lon": "-77.0"}
            for sid in ("S1", "S2", "S3")
        ]
    )
    stops_gdf = target.load_stops(stops_df).to_crs(TARGET_CRS)
    # S1 has a named road; S2 matched nothing (left-join row with no road);
    # S3's only road has a blank name, which cannot match any street.
    join_gdf = pd.DataFrame(
        {
            "stop_id": ["S1", "S2", "S3"],
            "FULLNAME": ["Main St", None, ""],
            "FULLNAME_clean": ["main", None, ""],
        }
    )
    caplog.set_level(logging.INFO)
    result = target.process_typos(stops_gdf, {"st"}, join_gdf, 80)
    assert result["stop_id"].tolist() == ["S1"]
    assert "2 of 3 stop(s) had no named road within the buffer and were not assessed." in (
        caplog.text
    )


def test_process_typos_respects_buffer_scoping() -> None:
    """A stop is only matched against roads inside its own buffer.

    Regression guard: the fuzzy match must run against the per-stop spatial-join
    set, not the global roster of road names. Previously a stop could be flagged
    as a typo of a similarly-named road on the far side of the region because
    the buffer was used only for logging, not for the matching itself.
    """
    # Two roads ~10 km apart. Both normalize to something fuzzy-similar to the
    # stop's street token, so name similarity alone cannot distinguish them --
    # only the spatial buffer can.
    roads = gpd.GeoDataFrame(
        {
            "FULLNAME": ["Washington Blvd", "Washingten Blvd"],
            "RW_TYPE_US": ["Blvd", "Blvd"],
        },
        geometry=[
            LineString([(0, 0), (100, 0)]),  # near the stop
            LineString([(10_000, 0), (10_100, 0)]),  # far away
        ],
        crs=TARGET_CRS,
    )
    roads["FULLNAME_clean"] = roads["FULLNAME"].apply(
        lambda x: target.normalize_street_name(x, {"blvd"})
    )

    # Stop sits on the near road; its street token is a typo of both road names.
    stops = gpd.GeoDataFrame(
        {"stop_id": ["S1"], "stop_name": ["Washingtn Blvd @ Oak"]},
        geometry=[Point(50, 0)],
        crs=TARGET_CRS,
    )

    buffered = target.create_buffered_stops(stops, buffer_distance=100.0)
    join_gdf = target.spatial_join_stops_roadways(buffered, roads)
    result = target.process_typos(stops, {"blvd"}, join_gdf, threshold=80)

    matched = set(result["similar_road_name_original"])
    assert "Washington Blvd" in matched  # near road IS a candidate
    assert "Washingten Blvd" not in matched  # far road is OUT of the buffer


def test_process_typos_reports_only_originals_inside_buffer() -> None:
    """Distant roads sharing a normalized name must not appear as suggestions."""
    roads = gpd.GeoDataFrame(
        {"FULLNAME": ["Main Rd", "Main St"], "RW_TYPE_US": ["Rd", "St"]},
        geometry=[
            LineString([(0, 0), (100, 0)]),  # near the stop
            LineString([(10_000, 0), (10_100, 0)]),  # 10 km away
        ],
        crs=TARGET_CRS,
    )
    modifiers = {"rd", "st"}
    roads["FULLNAME_clean"] = roads["FULLNAME"].apply(
        lambda x: target.normalize_street_name(x, modifiers)
    )
    stops = gpd.GeoDataFrame(
        {"stop_id": ["S1"], "stop_name": ["Mainn Rd"]},
        geometry=[Point(50, 0)],
        crs=TARGET_CRS,
    )
    buffered = target.create_buffered_stops(stops, buffer_distance=100.0)
    join_gdf = target.spatial_join_stops_roadways(buffered, roads)
    result = target.process_typos(stops, modifiers, join_gdf, threshold=80)
    assert list(result["similar_road_name_original"]) == ["Main Rd"]


# ---------------------------------------------------------------------------
# load_gtfs_data
# ---------------------------------------------------------------------------


def test_load_gtfs_data_loads_stops_txt(tmp_path: Path) -> None:
    (tmp_path / "stops.txt").write_text(
        "stop_id,stop_name,stop_lat,stop_lon\nS1,Main,38.9,-77.0\n",
        encoding="utf-8",
    )
    data = target.load_gtfs_data(str(tmp_path), files=["stops.txt"])
    assert "stops" in data
    assert len(data["stops"]) == 1


def test_load_gtfs_data_raises_on_missing_directory() -> None:
    with pytest.raises(OSError, match="does not exist"):
        target.load_gtfs_data("/nonexistent/path")


def test_load_gtfs_data_raises_on_missing_file(tmp_path: Path) -> None:
    with pytest.raises(OSError, match="Missing"):
        target.load_gtfs_data(str(tmp_path), files=["stops.txt"])


def test_load_gtfs_data_raises_on_empty_file(tmp_path: Path) -> None:
    (tmp_path / "stops.txt").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        target.load_gtfs_data(str(tmp_path), files=["stops.txt"])


# ---------------------------------------------------------------------------
# Integration: DC fixtures
# ---------------------------------------------------------------------------


def test_integration_dc_load_and_process(tmp_path: Path) -> None:
    gtfs_dir = _extract_dc_gtfs(tmp_path / "gtfs")
    road_shp = _extract_dc_roads(tmp_path)

    gtfs_data = target.load_gtfs_data(str(gtfs_dir), files=["stops.txt"])
    stops_gdf = target.load_stops(gtfs_data["stops"])
    roads_gdf = target.load_roadways(str(road_shp))

    stops_gdf = stops_gdf.to_crs(TARGET_CRS)
    roads_gdf = roads_gdf.to_crs(TARGET_CRS)

    column_mapping = {c: c for c in target.REQUIRED_COLUMNS_ROADWAY if c in roads_gdf.columns}
    assert "FULLNAME" in column_mapping, "FULLNAME expected in DC roads fixture"

    modifiers = target.extract_modifiers(roads_gdf, column_mapping)
    roads_gdf["FULLNAME_clean"] = roads_gdf["FULLNAME"].apply(
        lambda x: target.normalize_street_name(x, modifiers)
    )

    buffered = target.create_buffered_stops(stops_gdf, buffer_distance=50.0)
    join_gdf = target.spatial_join_stops_roadways(buffered, roads_gdf)
    result = target.process_typos(stops_gdf, modifiers, join_gdf, threshold=80)
    assert isinstance(result, pd.DataFrame)


# ---------------------------------------------------------------------------
# main (end to end)
# ---------------------------------------------------------------------------


def _run_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop_name: str,
    stop_y: float = 4_300_000,
    expected_code: int = 0,
) -> pd.DataFrame:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir(exist_ok=True)
    # By default the stop sits on the road below, ~50 m north of the UTM 18N
    # origin line; a larger stop_y moves it away from the road.
    stops = gpd.GeoDataFrame(
        {"stop_id": ["NA"], "stop_name": [stop_name]},
        geometry=[Point(500_000, stop_y)],
        crs=TARGET_CRS,
    ).to_crs("EPSG:4326")
    pd.DataFrame(
        {
            "stop_id": stops["stop_id"],
            "stop_name": stops["stop_name"],
            "stop_lat": stops.geometry.y,
            "stop_lon": stops.geometry.x,
        }
    ).to_csv(gtfs / "stops.txt", index=False)

    roads = gpd.GeoDataFrame(
        {"STREET_NAME": ["Main Rd"], "ST_TYPE": ["Rd"]},
        geometry=[LineString([(499_900, 4_300_000), (500_100, 4_300_000)])],
        crs=TARGET_CRS,
    )
    roads_path = tmp_path / "roads.gpkg"
    roads.to_file(roads_path, driver="GPKG")

    answers = {"FULLNAME": "STREET_NAME", "RW_TYPE_US": "ST_TYPE"}

    def fake_input(prompt: str) -> str:
        return next((v for k, v in answers.items() if f"'{k}'" in prompt), "")

    out_dir = tmp_path / "out"
    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(target, "GTFS_PATH", str(gtfs))
    monkeypatch.setattr(target, "ROADWAYS_PATH", str(roads_path))
    monkeypatch.setattr(target, "OUTPUT_DIR", str(out_dir))
    monkeypatch.setattr(target, "TARGET_CRS", TARGET_CRS)
    monkeypatch.setattr(target, "BUFFER_DISTANCE_VALUE", 50)
    monkeypatch.setattr(target, "BUFFER_DISTANCE_UNIT", "feet")
    assert target.main() == expected_code
    return pd.read_csv(out_dir / target.OUTPUT_CSV_NAME, dtype=str, keep_default_na=False)


def test_main_custom_mapping_utm_na_id_and_clean_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Custom column mapping, a "metre" CRS, and a literal "NA" stop_id.
    first = _run_main(tmp_path, monkeypatch, "Mainn Rd")
    assert list(first["stop_id"]) == ["NA"]
    assert list(first["similar_road_name_original"]) == ["Main Rd"]

    # Fixing the name and rerunning must replace the stale finding.
    second = _run_main(tmp_path, monkeypatch, "Main Rd")
    assert second.empty
    assert "stop_id" in second.columns


def test_main_logs_join_counts_for_stop_on_road(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    _run_main(tmp_path, monkeypatch, "Mainn Rd")
    assert "Spatial join found 1 stop-road intersection(s) across 1 of 1 stop(s)." in caplog.text
    assert "not assessed" not in caplog.text


def test_main_logs_join_counts_when_no_stop_is_near_a_road(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The left join keeps the unmatched stop as one row; it used to be logged
    # as "1 candidate matches".
    caplog.set_level(logging.INFO)
    out = _run_main(tmp_path, monkeypatch, "Mainn Rd", stop_y=4_310_000)
    assert out.empty
    assert "Spatial join found 0 stop-road intersection(s) across 0 of 1 stop(s)." in caplog.text
    assert "1 of 1 stop(s) had no named road within the buffer and were not assessed." in (
        caplog.text
    )


# ---------------------------------------------------------------------------
# load_gtfs_data: literal NA identifiers
# ---------------------------------------------------------------------------


def test_load_gtfs_data_keeps_literal_na(tmp_path: Path) -> None:
    (tmp_path / "stops.txt").write_text(
        "stop_id,stop_name,stop_lat,stop_lon\nNA,Main,38.9,-77.0\n",
        encoding="utf-8",
    )
    data = target.load_gtfs_data(str(tmp_path), files=["stops.txt"])
    assert data["stops"]["stop_id"].tolist() == ["NA"]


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
def test_parse_street_type(name: str, expected: tuple[str, str]) -> None:
    assert target.parse_street_type(name) == expected


def test_parse_street_type_non_string_is_empty() -> None:
    assert target.parse_street_type(None) == ("", "")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# process_street_type_mismatches
# ---------------------------------------------------------------------------


def _type_check(
    stop_name: str,
    roads: list[tuple[str, float]],
    candidate: float = 100.0,
    ambiguity: float = 200.0,
) -> pd.DataFrame:
    """Check one stop at the origin; each road is a line ``offset`` metres north."""
    stops = gpd.GeoDataFrame(
        {"stop_id": ["1"], "stop_name": [stop_name]}, geometry=[Point(0, 0)], crs=TARGET_CRS
    )
    roads_gdf = gpd.GeoDataFrame(
        {"FULLNAME": [name for name, _ in roads]},
        geometry=[LineString([(-1000, offset), (1000, offset)]) for _, offset in roads],
        crs=TARGET_CRS,
    )
    return target.process_street_type_mismatches(stops, roads_gdf, candidate, ambiguity)


def test_street_type_flags_mismatch_within_candidate_radius() -> None:
    out = _type_check("Wolftrap Dr", [("Wolftrap Rd", 30)])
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
            "distance_unit": "metre",
            "candidate_radius": 100.0,
            "ambiguity_radius": 200.0,
        }
    ]


def test_street_type_candidate_radius_is_inclusive() -> None:
    assert len(_type_check("Wolftrap Dr", [("Wolftrap Rd", 100)])) == 1


def test_street_type_skips_road_beyond_candidate_radius() -> None:
    # Inside the ambiguity radius, but too far to be proposed.
    assert _type_check("Wolftrap Dr", [("Wolftrap Rd", 150)]).empty


def test_street_type_competing_type_within_ambiguity_radius_suppresses() -> None:
    assert _type_check("Larne Dr", [("Larne Ct", 30), ("Larne Rd", 150)]).empty


def test_street_type_competing_type_beyond_ambiguity_radius_is_ignored() -> None:
    out = _type_check("Larne Dr", [("Larne Ct", 30), ("Larne Rd", 250)])
    assert out["road_street_type"].tolist() == ["CT"]


def test_street_type_same_base_road_without_type_suppresses() -> None:
    assert _type_check("Elm Ave", [("Elm St", 30), ("Elm", 150)]).empty


def test_street_type_equivalent_spelling_is_not_a_mismatch() -> None:
    assert _type_check("Main St", [("Main Street", 30)]).empty


def test_street_type_reports_closest_of_equivalent_variants() -> None:
    out = _type_check("Main Ave", [("Main Street", 60), ("Main St", 30), ("Main St", 80)])
    assert out["candidate_road_name"].tolist() == ["Main St"]
    assert out["candidate_distance"].tolist() == [30.0]


def test_street_type_checks_each_street_in_intersection_name() -> None:
    out = _type_check("Oak Ave & Elm Rd", [("Oak St", 30), ("Elm Rd", 40)])
    assert out["street_in_stop_name"].tolist() == ["oak ave"]


def test_street_type_keeps_trailing_direction_in_base() -> None:
    assert len(_type_check("Park St SE", [("Park Ave SE", 30)])) == 1
    assert _type_check("Park St SE", [("Park Ave NE", 30)]).empty


@pytest.mark.parametrize(
    ("stop_name", "road"),
    [("Broadway", "Broadway St"), ("Elm Cutoff", "Elm Rd")],
)
def test_street_type_skips_stop_without_recognized_type(stop_name: str, road: str) -> None:
    assert _type_check(stop_name, [(road, 30)]).empty


def test_street_type_empty_result_keeps_columns() -> None:
    out = _type_check("Main St", [])
    assert out.empty
    assert "candidate_road_name" in out.columns


@pytest.mark.parametrize(
    ("candidate", "ambiguity"),
    [(0.0, 200.0), (300.0, 200.0), (float("nan"), 200.0), (100.0, float("inf"))],
)
def test_street_type_rejects_invalid_radii(candidate: float, ambiguity: float) -> None:
    with pytest.raises(ValueError, match="candidate_distance <= ambiguity_distance"):
        _type_check("Main St", [("Main Rd", 30)], candidate, ambiguity)


def test_street_type_rejects_mismatched_crs() -> None:
    stops = gpd.GeoDataFrame(
        {"stop_id": ["1"], "stop_name": ["Main St"]}, geometry=[Point(0, 0)], crs=TARGET_CRS
    )
    roads = _make_roads_gdf(["Main Rd"]).to_crs("EPSG:4326")
    with pytest.raises(ValueError, match="matching projected CRSs"):
        target.process_street_type_mismatches(stops, roads, 100.0, 200.0)


def test_street_type_rejects_buffered_stops() -> None:
    stops = gpd.GeoDataFrame(
        {"stop_id": ["1"], "stop_name": ["Main St"]}, geometry=[Point(0, 0)], crs=TARGET_CRS
    )
    buffered = target.create_buffered_stops(stops, 10.0)
    with pytest.raises(ValueError, match="point geometries"):
        target.process_street_type_mismatches(buffered, _make_roads_gdf(["Main Rd"]), 100.0, 200.0)


def test_main_writes_street_type_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stop sits on "Main Rd".
    _run_main(tmp_path, monkeypatch, "Main St")
    out = pd.read_csv(tmp_path / "out" / target.STREET_TYPE_OUTPUT_CSV_NAME, dtype=str)
    assert out["candidate_road_name"].tolist() == ["Main Rd"]
    assert out["stop_street_type"].tolist() == ["ST"]


def test_main_street_type_radius_is_separate_from_fuzzy_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 20 m (~66 ft) from the road: outside the 50 ft fuzzy buffer, inside 100 ft.
    monkeypatch.setattr(target, "STREET_TYPE_CANDIDATE_DISTANCE_VALUE", 100)
    _run_main(tmp_path, monkeypatch, "Main St", stop_y=4_300_020)
    out = pd.read_csv(tmp_path / "out" / target.STREET_TYPE_OUTPUT_CSV_NAME, dtype=str)
    assert out["candidate_road_name"].tolist() == ["Main Rd"]


def test_main_skips_street_type_check_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "CHECK_STREET_TYPES", False)
    _run_main(tmp_path, monkeypatch, "Main St")
    assert not (tmp_path / "out" / target.STREET_TYPE_OUTPUT_CSV_NAME).exists()


# ---------------------------------------------------------------------------
# run log
# ---------------------------------------------------------------------------


def test_main_writes_run_log_next_to_each_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_main(tmp_path, monkeypatch, "Main St")
    out_dir = tmp_path / "out"
    for name, log_name in [
        (target.OUTPUT_CSV_NAME, "potential_typos_runlog.txt"),
        (target.STREET_TYPE_OUTPUT_CSV_NAME, "street_type_mismatches_runlog.txt"),
    ]:
        log = (out_dir / log_name).read_text(encoding="utf-8")
        assert f"Output file:   {out_dir / name}" in log
        assert "FULLNAME -> STREET_NAME" in log  # answered at the prompt
        assert "Street-type mismatches: 1" in log
        assert "STREET_TYPE_CANDIDATE_DISTANCE_VALUE" in log  # verbatim CONFIGURATION
        assert "=== BEGIN CONFIG ===" not in log


def test_main_run_log_when_street_type_check_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(target, "CHECK_STREET_TYPES", False)
    _run_main(tmp_path, monkeypatch, "Main St")
    out_dir = tmp_path / "out"
    log = (out_dir / "potential_typos_runlog.txt").read_text(encoding="utf-8")
    assert "Street-type check: disabled" in log
    assert not (out_dir / "street_type_mismatches_runlog.txt").exists()


@pytest.mark.parametrize(("require", "expected_code"), [(True, 1), (False, 0)])
def test_main_run_log_failure_respects_require_run_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, require: bool, expected_code: int
) -> None:
    def _no_markers(_source_file: object) -> str:
        raise ValueError("Config markers not found")

    monkeypatch.setattr(target, "extract_config_block", _no_markers)
    monkeypatch.setattr(target, "REQUIRE_RUN_LOG", require)
    out = _run_main(tmp_path, monkeypatch, "Mainn Rd", expected_code=expected_code)
    assert out["similar_road_name_original"].tolist() == ["Main Rd"]  # CSV comes first
    assert not list((tmp_path / "out").glob("*_runlog.txt"))


def test_write_run_log_without_source_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A notebook has no __file__; the log is still written, without the block.
    monkeypatch.delattr(target, "__file__")
    assert target.resolve_source_file() is None
    assert target.write_run_log(tmp_path / "potential_typos.csv", ["Stops loaded: 1"])
    log = (tmp_path / "potential_typos_runlog.txt").read_text(encoding="utf-8")
    assert "Source script: <interactive>" in log
    assert "Stops loaded: 1" in log


def test_extract_config_block_reads_this_scripts_configuration() -> None:
    block = target.extract_config_block(target.resolve_source_file())
    assert "GTFS_PATH" in block
    assert "REQUIRE_RUN_LOG" in block


# ---------------------------------------------------------------------------
# build_street_type_lookup (USPS Publication 28, Appendix C1)
# ---------------------------------------------------------------------------


def test_build_street_type_lookup_uses_usps_list() -> None:
    lookup = target.build_street_type_lookup({})
    assert len(target.USPS_STREET_SUFFIXES) == 202  # 206 primary names, 4 share a standard
    assert lookup["pike"] == lookup["pikes"] == "PIKE"
    assert lookup["parks"] == "PARK"
    assert lookup["place"] == "PL"  # primary name, though not listed as a spelling
    assert lookup["mdw"] == "MDW"  # MEADOW's standard, also listed under MEADOWS
    assert lookup["meadows"] == "MDWS"
    assert lookup["tpke"] == "TPKE"  # standards map to themselves
    assert "la" not in lookup  # not in Publication 28


def test_build_street_type_lookup_local_aliases_take_precedence() -> None:
    lookup = target.build_street_type_lookup({"LA": "ln", "lake": ""})
    assert lookup["la"] == "LN"
    assert target.parse_street_type("Burke Lake", lookup) == ("burke lake", "")


def test_street_type_flags_pike() -> None:
    out = _type_check("Columbia Rd", [("Columbia Pike", 30)])
    assert out["road_street_type"].tolist() == ["PIKE"]
