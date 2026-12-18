from __future__ import annotations

import math
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, MultiLineString, Point, Polygon

script_dir = Path("scripts/ridership_tools").resolve()
if str(script_dir) not in sys.path:
    sys.path.append(str(script_dir))

import stops_ridership_joiner_gpd as target  # noqa: E402

# ---------------------------------------------------------------------------
# is_gtfs_txt
# ---------------------------------------------------------------------------


def test_is_gtfs_txt_true_for_txt_suffix() -> None:
    assert target.is_gtfs_txt(Path("stops.txt")) is True


def test_is_gtfs_txt_false_for_shp_suffix() -> None:
    assert target.is_gtfs_txt(Path("stops.shp")) is False


def test_is_gtfs_txt_false_for_gpkg_suffix() -> None:
    assert target.is_gtfs_txt(Path("stops.gpkg")) is False


def test_is_gtfs_txt_case_insensitive() -> None:
    assert target.is_gtfs_txt(Path("STOPS.TXT")) is True


# ---------------------------------------------------------------------------
# _safe_to_str
# ---------------------------------------------------------------------------


def test_safe_to_str_converts_int_to_string() -> None:
    s = pd.Series([1001, 2002])
    result = target._safe_to_str(s)
    assert result.iloc[0] == "1001"
    assert result.iloc[1] == "2002"


def test_safe_to_str_preserves_nan() -> None:
    s = pd.Series([1001, None])
    result = target._safe_to_str(s)
    assert pd.isna(result.iloc[1])


# ---------------------------------------------------------------------------
# _require_columns
# ---------------------------------------------------------------------------


def test_require_columns_all_present_does_not_raise() -> None:
    df = pd.DataFrame({"A": [1], "B": [2]})
    target._require_columns(df, ["A", "B"], context="test")  # no exception


def test_require_columns_missing_field_raises_value_error() -> None:
    df = pd.DataFrame({"A": [1]})
    with pytest.raises(ValueError, match="Missing required columns"):
        target._require_columns(df, ["A", "MISSING"], context="test")


def test_require_columns_error_message_names_the_missing_field() -> None:
    df = pd.DataFrame({"A": [1]})
    with pytest.raises(ValueError, match="MISSING"):
        target._require_columns(df, ["MISSING"], context="test")


# ---------------------------------------------------------------------------
# _to_common_crs
# ---------------------------------------------------------------------------


def _points(crs: str) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame({"id": [1]}, geometry=[Point(0, 0)], crs=crs)


def _polygons(crs: str) -> gpd.GeoDataFrame:
    ring = [(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)]
    return gpd.GeoDataFrame({"id": [1]}, geometry=[Polygon(ring)], crs=crs)


def test_to_common_crs_same_crs_leaves_points_unchanged() -> None:
    pts, polys = target._to_common_crs(_points("EPSG:4326"), _polygons("EPSG:4326"))
    assert pts.crs == polys.crs


def test_to_common_crs_reprojects_points_to_polygon_crs() -> None:
    pts_out, polys_out = target._to_common_crs(_points("EPSG:4326"), _polygons("EPSG:3857"))
    assert pts_out.crs == polys_out.crs


def test_to_common_crs_no_points_crs_raises() -> None:
    pts = gpd.GeoDataFrame({"id": [1]}, geometry=[Point(0, 0)])  # no CRS
    with pytest.raises(ValueError, match="Stop layer has no CRS"):
        target._to_common_crs(pts, _polygons("EPSG:4326"))


def test_to_common_crs_no_polygon_crs_raises() -> None:
    polys = gpd.GeoDataFrame({"id": [1]}, geometry=[Point(0, 0)])  # no CRS
    with pytest.raises(ValueError, match="Polygon layer has no CRS"):
        target._to_common_crs(_points("EPSG:4326"), polys)


# ---------------------------------------------------------------------------
# output_path
# ---------------------------------------------------------------------------


def test_output_path_gpkg_without_route(tmp_path: Path) -> None:
    with patch("stops_ridership_joiner_gpd.OUT_FORMAT", "gpkg"):
        result = target.output_path(tmp_path, "bus_stops")
    assert result == tmp_path / "vector" / "bus_stops.gpkg"


def test_output_path_shp_without_route(tmp_path: Path) -> None:
    with patch("stops_ridership_joiner_gpd.OUT_FORMAT", "shp"):
        result = target.output_path(tmp_path, "bus_stops")
    assert result == tmp_path / "vector" / "bus_stops.shp"


def test_output_path_gpkg_with_route(tmp_path: Path) -> None:
    with patch("stops_ridership_joiner_gpd.OUT_FORMAT", "gpkg"):
        result = target.output_path(tmp_path, "bus_stops", route="10A")
    assert result == tmp_path / "vector" / "bus_stops_10A.gpkg"


# ---------------------------------------------------------------------------
# write_vector
# ---------------------------------------------------------------------------


def _simple_gdf() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame({"id": [1]}, geometry=[Point(0, 0)], crs="EPSG:4326")


def test_write_vector_gpkg_creates_file(tmp_path: Path) -> None:
    path = tmp_path / "out.gpkg"
    target.write_vector(_simple_gdf(), path)
    assert path.exists()


def test_write_vector_shp_creates_file(tmp_path: Path) -> None:
    path = tmp_path / "out.shp"
    target.write_vector(_simple_gdf(), path)
    assert path.exists()


def test_write_vector_unsupported_extension_raises() -> None:
    path = Path("/tmp/out.csv")
    with pytest.raises(ValueError, match="Unsupported output format"):
        target.write_vector(_simple_gdf(), path)


# ---------------------------------------------------------------------------
# aggregate_excel_per_stop
# ---------------------------------------------------------------------------


def _excel_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "STOP_ID": ["1001", "1001", "2002"],
            "ROUTE_NAME": ["10A", "10B", "20"],
            "XBOARDINGS": [12.0, 18.0, 5.0],
            "XALIGHTINGS": [3.0, 7.0, 2.0],
            "TOTAL": [15.0, 25.0, 7.0],
        }
    )


def test_aggregate_excel_per_stop_sums_boardings() -> None:
    result = target.aggregate_excel_per_stop(_excel_df())
    row = result[result["STOP_ID"] == "1001"].iloc[0]
    assert row["XBOARDINGS"] == pytest.approx(30.0)


def test_aggregate_excel_per_stop_sums_alightings() -> None:
    result = target.aggregate_excel_per_stop(_excel_df())
    row = result[result["STOP_ID"] == "1001"].iloc[0]
    assert row["XALIGHTINGS"] == pytest.approx(10.0)


def test_aggregate_excel_per_stop_sums_total() -> None:
    result = target.aggregate_excel_per_stop(_excel_df())
    row = result[result["STOP_ID"] == "1001"].iloc[0]
    assert row["TOTAL"] == pytest.approx(40.0)


def test_aggregate_excel_per_stop_one_row_per_stop() -> None:
    result = target.aggregate_excel_per_stop(_excel_df())
    assert result["STOP_ID"].nunique() == len(result)


# ---------------------------------------------------------------------------
# merge_ridership
# ---------------------------------------------------------------------------


def _stops_gdf() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "stop_code": ["1001", "2002", "3003"],
            "stop_name": ["Oak St", "Elm Ave", "Pine Rd"],
        },
        geometry=[Point(-77.1, 38.9), Point(-77.2, 38.8), Point(-77.3, 38.7)],
        crs="EPSG:4326",
    )


def _agg_excel_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "STOP_ID": ["1001", "2002"],
            "XBOARDINGS": [30.0, 5.0],
            "XALIGHTINGS": [10.0, 2.0],
            "TOTAL": [40.0, 7.0],
        }
    )


def test_merge_ridership_returns_geodataframe() -> None:
    result = target.merge_ridership(_stops_gdf(), _agg_excel_df(), "stop_code")
    assert isinstance(result, gpd.GeoDataFrame)


def test_merge_ridership_inner_join_excludes_unmatched_stops() -> None:
    # stop 3003 has no ridership row → excluded
    result = target.merge_ridership(_stops_gdf(), _agg_excel_df(), "stop_code")
    assert len(result) == 2


def test_merge_ridership_preserves_stops_crs() -> None:
    result = target.merge_ridership(_stops_gdf(), _agg_excel_df(), "stop_code")
    assert result.crs == _stops_gdf().crs


def test_merge_ridership_missing_key_field_raises() -> None:
    with pytest.raises(ValueError, match="not found in stops layer"):
        target.merge_ridership(_stops_gdf(), _agg_excel_df(), "nonexistent_key")


# ---------------------------------------------------------------------------
# add_output_ridership_fields
# ---------------------------------------------------------------------------


def _matched_gdf() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "stop_code": ["1001", "2002"],
            "XBOARDINGS": [30.0, 5.0],
            "XALIGHTINGS": [10.0, 2.0],
            "TOTAL": [40.0, 7.0],
        },
        geometry=[Point(-77.1, 38.9), Point(-77.2, 38.8)],
        crs="EPSG:4326",
    )


def test_add_output_ridership_fields_creates_xboard_column() -> None:
    result = target.add_output_ridership_fields(_matched_gdf())
    assert "XBOARD" in result.columns


def test_add_output_ridership_fields_creates_xalight_column() -> None:
    result = target.add_output_ridership_fields(_matched_gdf())
    assert "XALIGHT" in result.columns


def test_add_output_ridership_fields_creates_xtotal_column() -> None:
    result = target.add_output_ridership_fields(_matched_gdf())
    assert "XTOTAL" in result.columns


def test_add_output_ridership_fields_values_are_float() -> None:
    result = target.add_output_ridership_fields(_matched_gdf())
    assert result["XBOARD"].dtype == float
    assert result["XALIGHT"].dtype == float
    assert result["XTOTAL"].dtype == float


def test_add_output_ridership_fields_correct_values() -> None:
    result = target.add_output_ridership_fields(_matched_gdf())
    assert result["XBOARD"].iloc[0] == pytest.approx(30.0)
    assert result["XALIGHT"].iloc[0] == pytest.approx(10.0)
    assert result["XTOTAL"].iloc[0] == pytest.approx(40.0)


# ---------------------------------------------------------------------------
# aggregate_by_polygon
# ---------------------------------------------------------------------------


def _matched_with_geoid() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "stop_code": ["1001", "2002", "3003"],
            "GEOID": ["P1", "P1", "P2"],
            "XBOARDINGS": [10.0, 20.0, 5.0],
            "XALIGHTINGS": [3.0, 7.0, 2.0],
            "TOTAL": [13.0, 27.0, 7.0],
        },
        geometry=[Point(0, 0), Point(1, 0), Point(2, 0)],
        crs="EPSG:4326",
    )


def _polygon_layer() -> gpd.GeoDataFrame:
    p1 = Polygon([(0, 0), (2, 0), (2, 1), (0, 1)])
    p2 = Polygon([(2, 0), (4, 0), (4, 1), (2, 1)])
    return gpd.GeoDataFrame({"GEOID": ["P1", "P2"]}, geometry=[p1, p2], crs="EPSG:4326")


def test_aggregate_by_polygon_returns_geodataframe() -> None:
    result = target.aggregate_by_polygon(_matched_with_geoid(), _polygon_layer())
    assert isinstance(result, gpd.GeoDataFrame)


def test_aggregate_by_polygon_sums_boardings_per_polygon() -> None:
    result = target.aggregate_by_polygon(_matched_with_geoid(), _polygon_layer())
    p1 = result[result["GEOID"] == "P1"].iloc[0]
    assert p1["XBOARD_SUM"] == pytest.approx(30.0)  # 10 + 20


def test_aggregate_by_polygon_unmatched_polygon_gets_zero() -> None:
    p3 = Polygon([(4, 0), (6, 0), (6, 1), (4, 1)])
    extra_row = gpd.GeoDataFrame({"GEOID": ["P3"]}, geometry=[p3], crs="EPSG:4326")
    extended = gpd.GeoDataFrame(
        pd.concat([_polygon_layer(), extra_row], ignore_index=True), crs="EPSG:4326"
    )
    result = target.aggregate_by_polygon(_matched_with_geoid(), extended)
    p3_row = result[result["GEOID"] == "P3"].iloc[0]
    assert p3_row["XBOARD_SUM"] == pytest.approx(0.0)


def test_aggregate_by_polygon_missing_geoid_in_stops_raises() -> None:
    matched_no_geoid = _matched_with_geoid().drop(columns=["GEOID"])
    with pytest.raises(ValueError, match="polygon join field"):
        target.aggregate_by_polygon(matched_no_geoid, _polygon_layer())


# ---------------------------------------------------------------------------
# extract_config_block
# ---------------------------------------------------------------------------


def test_extract_config_block_returns_inner_content(tmp_path: Path) -> None:
    src = tmp_path / "script.py"
    src.write_text(
        "# preamble\n"
        "# === BEGIN CONFIG ===\n"
        "KEY = 1\n"
        "OTHER = 2\n"
        "# === END CONFIG ===\n"
        "# epilogue\n",
        encoding="utf-8",
    )
    block = target.extract_config_block(src)
    assert "KEY = 1" in block
    assert "OTHER = 2" in block


def test_extract_config_block_excludes_markers_and_surrounding_text(tmp_path: Path) -> None:
    src = tmp_path / "script.py"
    src.write_text(
        "# preamble\n# === BEGIN CONFIG ===\nKEY = 1\n# === END CONFIG ===\n# epilogue\n",
        encoding="utf-8",
    )
    block = target.extract_config_block(src)
    assert "preamble" not in block
    assert "epilogue" not in block
    assert "BEGIN CONFIG" not in block
    assert "END CONFIG" not in block


def test_extract_config_block_missing_markers_raises(tmp_path: Path) -> None:
    src = tmp_path / "script.py"
    src.write_text("KEY = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Config markers not found"):
        target.extract_config_block(src)


# ---------------------------------------------------------------------------
# write_run_log
# ---------------------------------------------------------------------------


def test_write_run_log_creates_runlog_file(tmp_path: Path) -> None:
    result = target.write_run_log(tmp_path)
    assert result is True
    assert (tmp_path / "stops_ridership_joiner_gpd_runlog.txt").exists()


def test_write_run_log_file_contains_config_values(tmp_path: Path) -> None:
    target.write_run_log(tmp_path)
    content = (tmp_path / "stops_ridership_joiner_gpd_runlog.txt").read_text(encoding="utf-8")
    # The config block from the real script must appear in the log
    assert "BEGIN CONFIG" not in content  # markers stripped
    assert "CONFIGURATION" in content


def test_write_run_log_returns_false_on_write_error(tmp_path: Path) -> None:
    fake_source = "# === BEGIN CONFIG ===\nKEY = 1\n# === END CONFIG ===\n"
    with (
        patch.object(Path, "read_text", return_value=fake_source),
        patch("pathlib.Path.write_text", side_effect=OSError("disk full")),
    ):
        result = target.write_run_log(tmp_path)
    assert result is False


def test_write_run_log_live_snapshot_when_no_source(tmp_path: Path) -> None:
    # No SOURCE_FILE_OVERRIDE and no SELF_PATH → falls back to a live snapshot,
    # which must still produce a log naming a config global rather than failing.
    with (
        patch("stops_ridership_joiner_gpd.SOURCE_FILE_OVERRIDE", ""),
        patch("stops_ridership_joiner_gpd.SELF_PATH", None),
    ):
        result = target.write_run_log(tmp_path)
    assert result is True
    content = (tmp_path / "stops_ridership_joiner_gpd_runlog.txt").read_text(encoding="utf-8")
    assert "live snapshot" in content
    assert "OUT_FORMAT" in content  # a config global captured by the snapshot


# ---------------------------------------------------------------------------
# is_gtfs_input / resolve_gtfs_dir / resolve_stops_table
# ---------------------------------------------------------------------------


def test_is_gtfs_input_true_for_directory(tmp_path: Path) -> None:
    assert target.is_gtfs_input(tmp_path) is True


def test_is_gtfs_input_true_for_txt() -> None:
    assert target.is_gtfs_input(Path("stops.txt")) is True


def test_is_gtfs_input_false_for_shapefile() -> None:
    assert target.is_gtfs_input(Path("stops.shp")) is False


def test_resolve_gtfs_dir_returns_directory_as_is(tmp_path: Path) -> None:
    assert target.resolve_gtfs_dir(tmp_path) == tmp_path


def test_resolve_gtfs_dir_returns_parent_for_stops_txt() -> None:
    assert target.resolve_gtfs_dir(Path("/feed/stops.txt")) == Path("/feed")


def test_resolve_gtfs_dir_none_for_vector_file() -> None:
    assert target.resolve_gtfs_dir(Path("stops.shp")) is None


def test_resolve_stops_table_appends_stops_txt_for_dir(tmp_path: Path) -> None:
    assert target.resolve_stops_table(tmp_path) == tmp_path / "stops.txt"


def test_resolve_stops_table_returns_file_unchanged() -> None:
    p = Path("/feed/stops.txt")
    assert target.resolve_stops_table(p) == p


def _zip_dir(folder: Path, zip_path: Path, wrapper: str = "feed") -> Path:
    with zipfile.ZipFile(zip_path, "w") as zf:
        for path in folder.iterdir():
            zf.write(path, f"{wrapper}/{path.name}")
    return zip_path


def test_gtfs_zip_is_gtfs_input_and_its_own_feed(tmp_path: Path) -> None:
    _write_min_gtfs(tmp_path / "gtfs")
    zipped = _zip_dir(tmp_path / "gtfs", tmp_path / "gtfs.zip")
    assert target.is_gtfs_zip(zipped) is True
    assert target.is_gtfs_input(zipped) is True
    assert target.resolve_gtfs_dir(zipped) == zipped


def test_zip_without_stops_txt_is_not_gtfs(tmp_path: Path) -> None:
    zipped = tmp_path / "stops_layer.zip"
    with zipfile.ZipFile(zipped, "w") as zf:
        zf.writestr("stops_layer.shp", b"")
    assert target.is_gtfs_zip(zipped) is False
    assert target.is_gtfs_input(zipped) is False
    assert target.resolve_gtfs_dir(zipped) is None


def test_gtfs_lookups_read_zipped_feed_like_folder(tmp_path: Path) -> None:
    folder = tmp_path / "gtfs"
    _write_min_gtfs(folder)
    zipped = _zip_dir(folder, tmp_path / "gtfs.zip")
    pd.testing.assert_frame_equal(target.load_stop_coords(zipped), target.load_stop_coords(folder))
    shapes_zip, colors_zip = target.build_route_shape_lookup(zipped)
    shapes_dir, colors_dir = target.build_route_shape_lookup(folder)
    assert colors_zip == colors_dir
    assert shapes_zip.keys() == shapes_dir.keys()


# ---------------------------------------------------------------------------
# write_vector creates parent directories
# ---------------------------------------------------------------------------


def test_write_vector_creates_missing_parent_dirs(tmp_path: Path) -> None:
    nested = tmp_path / "vector" / "sub"
    path = nested / "out.gpkg"
    target.write_vector(_simple_gdf(), path)
    assert path.exists()


def test_write_vector_drops_case_insensitive_duplicate_field(tmp_path: Path) -> None:
    # GTFS 'stop_id' + Excel 'STOP_ID' collide case-insensitively in OGR; the
    # write must succeed and keep only one of them in the file.
    gdf = gpd.GeoDataFrame(
        {"stop_id": ["a"], "STOP_ID": ["a"]},
        geometry=[Point(0, 0)],
        crs="EPSG:4326",
    )
    path = tmp_path / "out.gpkg"
    target.write_vector(gdf, path)  # must not raise
    written = gpd.read_file(path)
    assert [c.lower() for c in written.columns].count("stop_id") == 1


def test_drop_case_insensitive_duplicate_fields_keeps_first() -> None:
    gdf = gpd.GeoDataFrame(
        {"stop_id": ["a"], "STOP_ID": ["b"]},
        geometry=[Point(0, 0)],
        crs="EPSG:4326",
    )
    result = target._drop_case_insensitive_duplicate_fields(gdf)
    assert "stop_id" in result.columns
    assert "STOP_ID" not in result.columns


# ---------------------------------------------------------------------------
# normalize_route_name
# ---------------------------------------------------------------------------


def test_normalize_route_name_uppercases_and_strips() -> None:
    assert target.normalize_route_name("  10a ") == "10A"


def test_normalize_route_name_none_returns_empty() -> None:
    assert target.normalize_route_name(None) == ""


def test_normalize_route_name_nan_returns_empty() -> None:
    assert target.normalize_route_name(float("nan")) == ""


# ---------------------------------------------------------------------------
# _polyline_length
# ---------------------------------------------------------------------------


def test_polyline_length_of_two_unit_steps() -> None:
    pl = pd.DataFrame({"lon": [0.0, 3.0, 3.0], "lat": [0.0, 0.0, 4.0]})
    assert target._polyline_length(pl) == pytest.approx(7.0)  # 3 + 4


# ---------------------------------------------------------------------------
# color_for_value
# ---------------------------------------------------------------------------


def test_color_for_value_low_bin() -> None:
    assert target.color_for_value(0.0) == "green"


def test_color_for_value_mid_bin() -> None:
    assert target.color_for_value(10.0) == "yellow"


def test_color_for_value_top_open_bin() -> None:
    assert target.color_for_value(9999.0) == "red"


def test_color_for_value_bin_boundary_is_lower_inclusive() -> None:
    # 5.0 is the lower edge of the middle bin (half-open [5, 25))
    assert target.color_for_value(5.0) == "yellow"


# ---------------------------------------------------------------------------
# _normalize_hex_color
# ---------------------------------------------------------------------------


def test_normalize_hex_color_bare_six_digits() -> None:
    assert target._normalize_hex_color("FF8800") == "#FF8800"


def test_normalize_hex_color_strips_leading_hash() -> None:
    assert target._normalize_hex_color("#00ff00") == "#00ff00"


def test_normalize_hex_color_wrong_length_returns_none() -> None:
    assert target._normalize_hex_color("FFF") is None


def test_normalize_hex_color_non_hex_returns_none() -> None:
    assert target._normalize_hex_color("ZZZZZZ") is None


def test_normalize_hex_color_none_returns_none() -> None:
    assert target._normalize_hex_color(None) is None


# ---------------------------------------------------------------------------
# _roads_in_extent
# ---------------------------------------------------------------------------


def _roads_index() -> list:
    inside = pd.DataFrame({"lon": [0.0, 1.0], "lat": [0.0, 1.0]})
    outside = pd.DataFrame({"lon": [10.0, 11.0], "lat": [10.0, 11.0]})
    return [
        (0.0, 1.0, 0.0, 1.0, inside),
        (10.0, 11.0, 10.0, 11.0, outside),
    ]


def test_roads_in_extent_returns_only_overlapping() -> None:
    result = target._roads_in_extent(_roads_index(), -1.0, 2.0, -1.0, 2.0)
    assert len(result) == 1


def test_roads_in_extent_excludes_disjoint() -> None:
    result = target._roads_in_extent(_roads_index(), 100.0, 200.0, 100.0, 200.0)
    assert result == []


# ---------------------------------------------------------------------------
# GTFS shape/stop lookups (build_route_shape_lookup, load_stop_coords)
# ---------------------------------------------------------------------------


def _write_min_gtfs(gtfs_dir: Path) -> None:
    """Write a tiny but valid GTFS feed (routes/trips/shapes/stops) into gtfs_dir."""
    gtfs_dir.mkdir(parents=True, exist_ok=True)
    (gtfs_dir / "routes.txt").write_text(
        "route_id,route_short_name,route_color\nR1,10A,FF0000\nR2,20,\n",
        encoding="utf-8",
    )
    (gtfs_dir / "trips.txt").write_text(
        "route_id,shape_id\nR1,S1\nR1,S1\nR1,S2\nR2,S3\n",
        encoding="utf-8",
    )
    (gtfs_dir / "shapes.txt").write_text(
        "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
        "S1,38.90,-77.10,1\nS1,38.95,-77.05,2\nS1,39.00,-77.00,3\n"
        "S2,38.80,-77.20,1\nS2,38.85,-77.15,2\n"
        "S3,38.70,-77.05,1\nS3,38.72,-77.00,2\n",
        encoding="utf-8",
    )
    (gtfs_dir / "stops.txt").write_text(
        "stop_code,stop_id,stop_name,stop_lat,stop_lon\n"
        "1001,A,Oak St,38.90,-77.10\n2002,B,Elm Ave,38.80,-77.20\n",
        encoding="utf-8",
    )


def test_build_route_shape_lookup_all_shapes(tmp_path: Path) -> None:
    _write_min_gtfs(tmp_path)
    with patch("stops_ridership_joiner_gpd.PLOT_ALL_SHAPES_PER_ROUTE", True):
        polylines, colors = target.build_route_shape_lookup(tmp_path)
    # Route 10A has two distinct shapes (S1 deduped + S2)
    assert len(polylines["10A"]) == 2
    assert len(polylines["20"]) == 1
    assert colors["10A"] == "#FF0000"


def test_build_route_shape_lookup_single_longest(tmp_path: Path) -> None:
    _write_min_gtfs(tmp_path)
    with patch("stops_ridership_joiner_gpd.PLOT_ALL_SHAPES_PER_ROUTE", False):
        polylines, _colors = target.build_route_shape_lookup(tmp_path)
    # Only the longest shape (S1, three points) is kept for 10A
    assert len(polylines["10A"]) == 1
    assert len(polylines["10A"][0]) == 3


def test_load_stop_coords_reads_stops(tmp_path: Path) -> None:
    _write_min_gtfs(tmp_path)
    coords = target.load_stop_coords(tmp_path)
    assert set(coords.columns) == {"stop_code", "stop_lon", "stop_lat"}
    assert len(coords) == 2
    row = coords[coords["stop_code"] == "1001"].iloc[0]
    assert row["stop_lon"] == pytest.approx(-77.10)


# ---------------------------------------------------------------------------
# load_road_polylines
# ---------------------------------------------------------------------------


def test_load_road_polylines_reads_line_segments(tmp_path: Path) -> None:
    roads = gpd.GeoDataFrame(
        {"id": [1, 2]},
        geometry=[
            LineString([(-77.1, 38.9), (-77.0, 38.95)]),
            LineString([(-77.2, 38.8), (-77.1, 38.85)]),
        ],
        crs="EPSG:4326",
    )
    path = tmp_path / "roads.gpkg"
    roads.to_file(path, driver="GPKG")
    indexed = target.load_road_polylines(path)
    assert len(indexed) == 2
    xmin, xmax, ymin, ymax, df = indexed[0]
    assert xmin <= xmax and ymin <= ymax
    assert set(df.columns) == {"lon", "lat"}


def test_load_road_polylines_reprojects_to_wgs84(tmp_path: Path) -> None:
    # A line defined in Web Mercator must come back in lon/lat degrees.
    roads = gpd.GeoDataFrame(
        {"id": [1]},
        geometry=[LineString([(-8000000, 4700000), (-8000100, 4700100)])],
        crs="EPSG:3857",
    )
    path = tmp_path / "roads_3857.gpkg"
    roads.to_file(path, driver="GPKG")
    indexed = target.load_road_polylines(path)
    _xmin, xmax, _ymin, ymax, _df = indexed[0]
    assert -180.0 <= xmax <= 180.0
    assert -90.0 <= ymax <= 90.0


def test_load_road_polylines_handles_multilinestring(tmp_path: Path) -> None:
    roads = gpd.GeoDataFrame(
        {"id": [1]},
        geometry=[
            MultiLineString(
                [
                    [(-77.1, 38.9), (-77.0, 38.95)],
                    [(-77.2, 38.8), (-77.1, 38.85)],
                ]
            )
        ],
        crs="EPSG:4326",
    )
    path = tmp_path / "roads_multi.gpkg"
    roads.to_file(path, driver="GPKG")
    indexed = target.load_road_polylines(path)
    assert len(indexed) == 2  # one segment per part


# ---------------------------------------------------------------------------
# generate_route_plots (end-to-end, headless)
# ---------------------------------------------------------------------------


def test_generate_route_plots_writes_pngs(tmp_path: Path) -> None:
    gtfs_dir = tmp_path / "gtfs"
    _write_min_gtfs(gtfs_dir)
    run_dir = tmp_path / "run"

    ridership = pd.DataFrame(
        {
            "ROUTE_NAME": ["10A", "10A", "20"],
            "STOP_ID": ["1001", "2002", "1001"],
            "XBOARDINGS": [10.0, 30.0, 5.0],
            "XALIGHTINGS": [3.0, 7.0, 2.0],
        }
    )

    with (
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", gtfs_dir),
        patch("stops_ridership_joiner_gpd.ROADS_SHAPEFILE", None),
        patch(
            "stops_ridership_joiner_gpd.read_and_filter_excel",
            return_value=(ridership, pd.DataFrame()),
        ),
    ):
        target.generate_route_plots(run_dir)

    expected = [
        "route_10A_boardings.png",
        "route_10A_alightings.png",
        "route_20_boardings.png",
        "route_20_alightings.png",
    ]
    for name in expected:
        assert (run_dir / "plots" / name).exists(), f"missing {name}"


def test_generate_route_plots_exits_for_non_gtfs_input(tmp_path: Path) -> None:
    shp_input = tmp_path / "stops.shp"  # not a folder or stops.txt
    with (
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", shp_input),
        pytest.raises(SystemExit),
    ):
        target.generate_route_plots(tmp_path)


# ---------------------------------------------------------------------------
# ID / route normalization
# ---------------------------------------------------------------------------


def _write_excel(path: Path, rows: dict) -> Path:
    pd.DataFrame(rows).to_excel(path, index=False)
    return path


def test_safe_to_str_drops_float_suffix_and_strips() -> None:
    result = target._safe_to_str(pd.Series([123.0, " 00123 ", "", None], dtype=object))
    assert result.iloc[0] == "123"
    assert result.iloc[1] == "00123"
    assert pd.isna(result.iloc[2])
    assert pd.isna(result.iloc[3])


def test_gtfs_blank_stop_code_does_not_break_matching(tmp_path: Path) -> None:
    (tmp_path / "stops.txt").write_text(
        "stop_code,stop_id,stop_name,stop_lat,stop_lon\n"
        "123,a,A,38.9,-77.0\n,b,B,38.9,-77.0\n00456,c,C,38.8,-77.0\n",
        encoding="utf-8",
    )
    excel = _write_excel(
        tmp_path / "r.xlsx",
        {
            "STOP_ID": [123, "00456"],
            "ROUTE_NAME": ["1", "1"],
            "XBOARDINGS": [5.0, 6.0],
            "XALIGHTINGS": [1.0, 1.0],
        },
    )
    with (
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", tmp_path),
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel),
    ):
        stops, key = target.load_bus_stops()
        per_stop = target.aggregate_excel_per_stop(target.read_and_filter_excel()[0])
        matched = target.merge_ridership(stops, per_stop, key)
        coords = target.load_stop_coords(tmp_path)
    assert sorted(matched["stop_code"]) == ["00456", "123"]
    # The plotting lookup uses the same keys as the vector pipeline.
    assert set(matched["stop_code"]) <= set(coords["stop_code"])


def test_numeric_route_names_filter_and_sort(tmp_path: Path) -> None:
    excel = _write_excel(
        tmp_path / "r.xlsx",
        {
            "STOP_ID": ["1", "2", "3"],
            "ROUTE_NAME": [798, "RIBS4", 10],
            "XBOARDINGS": [1.0, 2.0, 3.0],
            "XALIGHTINGS": [0.0, 0.0, 0.0],
        },
    )
    with patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel):
        all_rows, _ = target.read_and_filter_excel()
        with patch("stops_ridership_joiner_gpd.ROUTE_FILTER_LIST", ["798"]):
            filtered, _ = target.read_and_filter_excel()
    assert sorted(pd.unique(all_rows["ROUTE_NAME"].dropna())) == ["10", "798", "RIBS4"]
    assert filtered["STOP_ID"].tolist() == ["1"]


def test_missing_alightings_count_as_zero_in_total(tmp_path: Path) -> None:
    excel = _write_excel(
        tmp_path / "r.xlsx",
        {
            "STOP_ID": ["1", "1"],
            "ROUTE_NAME": ["1", "1"],
            "XBOARDINGS": [10.0, 20.0],
            "XALIGHTINGS": [5.0, None],
        },
    )
    with patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel):
        row = target.aggregate_excel_per_stop(target.read_and_filter_excel()[0]).iloc[0]
    assert row["XBOARDINGS"] == pytest.approx(30.0)
    assert row["XALIGHTINGS"] == pytest.approx(5.0)
    assert row["TOTAL"] == pytest.approx(35.0)


# ---------------------------------------------------------------------------
# Duplicate stop keys / polygon IDs
# ---------------------------------------------------------------------------


def _dup_stops_gdf() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"stop_code": ["1001", "2002", "2002", "9999", "9999"]},
        geometry=[Point(0, 0), Point(1, 0), Point(2, 0), Point(3, 0), Point(4, 0)],
        crs="EPSG:4326",
    )


def test_merge_ignores_duplicate_keys_without_ridership() -> None:
    result = target.merge_ridership(_dup_stops_gdf(), _agg_excel_df().iloc[[0]], "stop_code")
    assert result["stop_code"].tolist() == ["1001"]


def test_merge_duplicate_key_with_ridership_errors_by_default() -> None:
    with pytest.raises(ValueError, match="2002"):
        target.merge_ridership(_dup_stops_gdf(), _agg_excel_df(), "stop_code")


def test_merge_split_policy_preserves_totals() -> None:
    with patch("stops_ridership_joiner_gpd.DUPLICATE_STOP_POLICY", "split"):
        result = target.merge_ridership(_dup_stops_gdf(), _agg_excel_df(), "stop_code")
    rows_2002 = result[result["stop_code"] == "2002"]
    assert rows_2002["XBOARDINGS"].tolist() == pytest.approx([2.5, 2.5])
    assert result["XBOARDINGS"].sum() == pytest.approx(35.0)


def test_aggregate_by_polygon_rejects_repeated_ids() -> None:
    repeated = gpd.GeoDataFrame(
        {"GEOID": ["P1", "P1"]},
        geometry=[Polygon([(0, 0), (1, 0), (1, 1)]), Polygon([(5, 0), (6, 0), (6, 1)])],
        crs="EPSG:4326",
    )
    with pytest.raises(ValueError, match="repeats"):
        target.aggregate_by_polygon(_matched_with_geoid(), repeated)


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def test_build_reconciliation_accounts_for_every_boarding() -> None:
    df_excel = pd.DataFrame(
        {
            "STOP_ID": ["1001", None, "5555"],
            "ROUTE_NAME": ["1", "1", "1"],
            "XBOARDINGS": [10.0, 70.0, 20.0],
            "XALIGHTINGS": [0.0, 0.0, 0.0],
            "TOTAL": [10.0, 70.0, 20.0],
        }
    )
    matched = target.merge_ridership(
        _stops_gdf(), target.aggregate_excel_per_stop(df_excel), "stop_code"
    )
    recon, unmatched = target.build_reconciliation(df_excel, matched, "stop_code", False)
    totals = recon.set_index("category")["XBOARDINGS"]
    assert totals["matched_to_stops"] == pytest.approx(10.0)
    assert totals["no_stop_match"] == pytest.approx(20.0)
    assert totals["blank_stop_id"] == pytest.approx(70.0)
    assert totals["grand_total"] == pytest.approx(100.0)
    assert sorted(unmatched["reason"]) == ["blank_stop_id", "no_stop_match"]


def test_build_reconciliation_reports_boundary_stop_separately() -> None:
    stops = gpd.GeoDataFrame(
        {"stop_code": ["1001", "2002"]},
        geometry=[Point(0.5, 0.5), Point(2.0, 0.5)],  # 2002 sits on P1's east edge
        crs="EPSG:4326",
    )
    polygons = gpd.GeoDataFrame(
        {"GEOID": ["P1"]}, geometry=[Polygon([(0, 0), (2, 0), (2, 1), (0, 1)])], crs="EPSG:4326"
    )
    df_excel = _agg_excel_df().assign(ROUTE_NAME="1")
    with patch("stops_ridership_joiner_gpd.POLYGON_LAYER", Path("polys.shp")):
        with patch("geopandas.read_file", return_value=polygons):
            joined, polys = target.spatial_join_to_polygons(stops)
    matched = target.merge_ridership(joined, df_excel, "stop_code")
    recon, _ = target.build_reconciliation(df_excel, matched, "stop_code", True)
    totals = recon.set_index("category")["XBOARDINGS"]
    assert totals["matched_in_polygon"] == pytest.approx(30.0)
    assert totals["matched_on_polygon_boundary"] == pytest.approx(5.0)
    assert totals["matched_outside_polygons"] == pytest.approx(0.0)
    assert joined.set_index("stop_code")["POLY_EDGE"].to_dict() == {"1001": 0, "2002": 1}
    poly_out = target.aggregate_by_polygon(matched, polys)
    assert poly_out["XBOARD_SUM"].sum() == pytest.approx(totals["matched_in_polygon"])


# ---------------------------------------------------------------------------
# Map colors
# ---------------------------------------------------------------------------


def test_color_for_value_missing_and_negative_get_separate_colors() -> None:
    assert target.color_for_value(float("nan")) == target.PLOT_NO_DATA_COLOR
    assert target.color_for_value(-1.0) == target.PLOT_NEGATIVE_COLOR
    assert target.PLOT_NO_DATA_COLOR != target.PLOT_NEGATIVE_COLOR


def test_color_for_value_below_lowest_bin_takes_lowest_bin() -> None:
    bins = [(1.0, 5.0, "green", "1-4.9"), (5.0, math.inf, "red", "5+")]
    with patch("stops_ridership_joiner_gpd.RIDERSHIP_BINS", bins):
        assert target.color_for_value(0.5) == "green"


# ---------------------------------------------------------------------------
# main(): end to end
# ---------------------------------------------------------------------------


def _main_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    gtfs_dir = tmp_path / "gtfs"
    _write_min_gtfs(gtfs_dir)
    excel = _write_excel(
        tmp_path / "r.xlsx",
        {
            "STOP_ID": ["1001", "2002", None, "7777"],
            "ROUTE_NAME": ["10A", "20", "20", "20"],
            "XBOARDINGS": [10.0, 30.0, 50.0, 10.0],
            "XALIGHTINGS": [3.0, 7.0, 0.0, 1.0],
        },
    )
    return gtfs_dir, excel, tmp_path / "out"


def _patch_main(gtfs_dir: Path, excel: Path, out: Path, split: bool) -> list:
    return [
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", gtfs_dir),
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel),
        patch("stops_ridership_joiner_gpd.POLYGON_LAYER", None),
        patch("stops_ridership_joiner_gpd.OUTPUT_FOLDER", out),
        patch("stops_ridership_joiner_gpd.SPLIT_BY_ROUTE", split),
        patch("stops_ridership_joiner_gpd.DRAW_PLOTS", False),
    ]


def test_main_reads_stops_from_zipped_gtfs(tmp_path: Path) -> None:
    gtfs_dir, excel, out = _main_inputs(tmp_path)
    zipped = _zip_dir(gtfs_dir, tmp_path / "gtfs.zip")
    patches = _patch_main(zipped, excel, out, False)
    for p in patches:
        p.start()
    try:
        assert target.main() == 0
    finally:
        for p in patches:
            p.stop()
    (run_dir,) = out.glob("stops_ridership_*")
    recon = pd.read_csv(run_dir / "ridership_reconciliation.csv").set_index("category")
    assert recon.loc["matched_to_stops", "XBOARDINGS"] == pytest.approx(40.0)


@pytest.mark.parametrize("split", [False, True])
def test_main_writes_reconciliation(tmp_path: Path, split: bool) -> None:
    gtfs_dir, excel, out = _main_inputs(tmp_path)
    patches = _patch_main(gtfs_dir, excel, out, split)
    for p in patches:
        p.start()
    try:
        assert target.main() == 0
    finally:
        for p in patches:
            p.stop()
    (run_dir,) = out.glob("stops_ridership_*")
    assert (run_dir / "stops_ridership_joiner_gpd_runlog.txt").exists()
    assert (run_dir / "ridership_value_issues.csv").exists()
    recon = pd.read_csv(run_dir / "ridership_reconciliation.csv").set_index("category")
    assert recon.loc["matched_to_stops", "XBOARDINGS"] == pytest.approx(40.0)
    assert recon.loc["blank_stop_id", "XBOARDINGS"] == pytest.approx(50.0)
    assert recon.loc["no_stop_match", "XBOARDINGS"] == pytest.approx(10.0)
    assert recon.loc["grand_total", "XBOARDINGS"] == pytest.approx(100.0)
    assert len(pd.read_csv(run_dir / "unmatched_ridership.csv")) == 2


def test_main_exports_nothing_when_run_log_fails(tmp_path: Path) -> None:
    gtfs_dir, excel, out = _main_inputs(tmp_path)
    out.mkdir()
    earlier = out / "agg_ridership_per_stop.csv"
    earlier.write_text("earlier run\n", encoding="utf-8")
    patches = [
        *_patch_main(gtfs_dir, excel, out, False),
        patch("stops_ridership_joiner_gpd.write_run_log", return_value=False),
        patch("stops_ridership_joiner_gpd.run_single", side_effect=AssertionError("ran")),
    ]
    for p in patches:
        p.start()
    try:
        assert target.main() == 1
    finally:
        for p in patches:
            p.stop()
    # The run folder is gone and the earlier output is untouched.
    assert sorted(out.iterdir()) == [earlier]
    assert earlier.read_text(encoding="utf-8") == "earlier run\n"


def test_main_never_overwrites_earlier_outputs(tmp_path: Path) -> None:
    gtfs_dir, excel, out = _main_inputs(tmp_path)
    out.mkdir()
    earlier = out / "ridership_reconciliation.csv"
    earlier.write_text("earlier run\n", encoding="utf-8")
    patches = _patch_main(gtfs_dir, excel, out, False)
    for p in patches:
        p.start()
    try:
        assert target.main() == 0
    finally:
        for p in patches:
            p.stop()
    assert earlier.read_text(encoding="utf-8") == "earlier run\n"
    assert len(list(out.glob("stops_ridership_*/ridership_reconciliation.csv"))) == 1


# ---------------------------------------------------------------------------
# Ridership value policies
# ---------------------------------------------------------------------------


def _values_excel(tmp_path: Path, boardings: list, alightings: list) -> Path:
    n = len(boardings)
    return _write_excel(
        tmp_path / "values.xlsx",
        {
            "STOP_ID": [str(1001 + i) for i in range(n)],
            "ROUTE_NAME": ["1"] * n,
            "XBOARDINGS": boardings,
            "XALIGHTINGS": alightings,
        },
    )


def test_malformed_value_errors_by_default(tmp_path: Path) -> None:
    excel = _values_excel(tmp_path, [10.0, "12 boards"], [1.0, 2.0])
    with (
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel),
        pytest.raises(ValueError, match="12 boards"),
    ):
        target.read_and_filter_excel()


def test_malformed_value_zero_policy_reports_original(tmp_path: Path) -> None:
    excel = _values_excel(tmp_path, [10.0, "12 boards"], [1.0, 2.0])
    with (
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel),
        patch("stops_ridership_joiner_gpd.MALFORMED_VALUE_POLICY", "zero"),
    ):
        rows, issues = target.read_and_filter_excel()
    assert rows["XBOARDINGS"].tolist() == [10.0, 0.0]
    record = issues.iloc[0]
    assert (record["excel_row"], record["field"], record["issue"]) == (3, "XBOARDINGS", "malformed")
    assert record["original_value"] == "12 boards"
    assert record["value_used"] == 0.0


def test_blank_value_policy_is_separate(tmp_path: Path) -> None:
    excel = _values_excel(tmp_path, [10.0, None], [1.0, 2.0])
    with patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel):
        rows, issues = target.read_and_filter_excel()  # default: blank counts as 0
        with (
            patch("stops_ridership_joiner_gpd.BLANK_VALUE_POLICY", "error"),
            pytest.raises(ValueError, match="blank"),
        ):
            target.read_and_filter_excel()
    assert rows["XBOARDINGS"].tolist() == [10.0, 0.0]
    assert issues["issue"].tolist() == ["blank"]


def test_negative_values_are_kept_and_reported(tmp_path: Path) -> None:
    excel = _values_excel(tmp_path, [10.0, -4.0], [1.0, -1.0])
    with patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel):
        rows, issues = target.read_and_filter_excel()
    assert rows["TOTAL"].tolist() == [11.0, -5.0]
    assert issues["issue"].tolist() == ["negative", "negative"]
    assert issues["value_used"].sum() == pytest.approx(-5.0)
    matched = target.merge_ridership(
        _stops_gdf(), target.aggregate_excel_per_stop(rows), "stop_code"
    )
    recon, _ = target.build_reconciliation(rows, matched, "stop_code", False)
    negative = recon.set_index("category").loc["of_which_negative_values"]
    assert (negative["XBOARDINGS"], negative["XALIGHTINGS"], negative["TOTAL"]) == (
        -4.0,
        -1.0,
        -5.0,
    )
    assert recon.set_index("category").loc["grand_total", "TOTAL"] == pytest.approx(6.0)


# ---------------------------------------------------------------------------
# Multi-period comparison
# ---------------------------------------------------------------------------

_TWO_PERIODS = [("sep", Path("a"), Path("a")), ("oct", Path("b"), Path("b"))]


def _period_counts(rows: dict[str, tuple[float, float]]) -> pd.DataFrame:
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["boardings", "alightings"])
    df.index.name = "stop_key"
    return df.assign(total=df["boardings"] + df["alightings"])


def _period_inventory(keys: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {"stop_name": keys, "longitude": -77.0, "latitude": 38.9},
        index=pd.Index(keys, name="stop_key"),
    )


def test_comparison_table_percent_change() -> None:
    counts = [
        _period_counts({"1": (20.0, 0.0), "2": (8.0, 2.0), "3": (5.0, 5.0), "4": (-2.0, 1.0)}),
        _period_counts({"1": (15.0, 10.0), "2": (8.0, 2.0), "4": (3.0, 1.0)}),
    ]
    inventories = [_period_inventory(["1", "2", "3", "4"]), _period_inventory(["1", "2", "4"])]
    with patch("stops_ridership_joiner_gpd.PERIOD_INPUTS", _TWO_PERIODS):
        table = target.comparison_table(counts, inventories, by_route=False).set_index("stop_key")
    assert table.loc["1", "boardings_pct_change"] == pytest.approx(-25.0)
    assert table.loc["1", "total_pct_change"] == pytest.approx(25.0)
    assert table.loc["2", "boardings_pct_change"] == pytest.approx(0.0)
    # A zero or negative base keeps its change but has no percent change.
    assert table.loc["1", "alightings_change"] == pytest.approx(10.0)
    assert pd.isna(table.loc["1", "alightings_pct_change"])
    assert table.loc["4", "boardings_change"] == pytest.approx(5.0)
    assert pd.isna(table.loc["4", "boardings_pct_change"])
    # Missing from the last period: neither change nor percent change.
    assert pd.isna(table.loc["3", "boardings_change"])
    assert pd.isna(table.loc["3", "boardings_pct_change"])


@pytest.mark.parametrize("label", ["change", "PCT_CHANGE"])
def test_validate_periods_rejects_reserved_labels(tmp_path: Path, label: str) -> None:
    periods = [(label, tmp_path, tmp_path), ("oct", tmp_path, tmp_path)]
    with (
        patch("stops_ridership_joiner_gpd.PERIOD_INPUTS", periods),
        pytest.raises(ValueError, match="period label"),
    ):
        target.validate_periods()


@pytest.mark.parametrize("split", [False, True])
def test_main_period_comparison_writes_changes(tmp_path: Path, split: bool) -> None:
    gtfs_dir = tmp_path / "gtfs"
    _write_min_gtfs(gtfs_dir)
    columns = ["STOP_ID", "ROUTE_NAME", "XBOARDINGS", "XALIGHTINGS"]
    sep, oct_ = tmp_path / "sep.xlsx", tmp_path / "oct.xlsx"
    pd.DataFrame([["1001", "10A", 20.0, 4.0], ["2002", "20", 10.0, 0.0]], columns=columns).to_excel(
        sep, index=False
    )
    pd.DataFrame([["1001", "10A", 30.0, 6.0], ["2002", "20", 5.0, 0.0]], columns=columns).to_excel(
        oct_, index=False
    )
    out = tmp_path / "out"
    with (
        patch(
            "stops_ridership_joiner_gpd.PERIOD_INPUTS",
            [("sep", gtfs_dir, sep), ("oct", gtfs_dir, oct_)],
        ),
        patch("stops_ridership_joiner_gpd.OUTPUT_FOLDER", out),
        patch("stops_ridership_joiner_gpd.SPLIT_BY_ROUTE", split),
    ):
        assert target.main() == 0
    (run_dir,) = out.glob("stops_ridership_*")
    for label in ("sep", "oct"):
        assert (run_dir / "periods" / label / "ridership_reconciliation.csv").exists()
    stems = ["stop_ridership_by_period"] + (["route_stop_ridership_by_period"] if split else [])
    for stem in stems:
        assert (run_dir / f"{stem}.gpkg").exists()
        table = pd.read_csv(run_dir / f"{stem}.csv", dtype={"stop_key": str})
        table = table.set_index("stop_key")
        assert table.loc["1001", "boardings_pct_change"] == pytest.approx(50.0)
        assert table.loc["2002", "boardings_pct_change"] == pytest.approx(-50.0)
        assert pd.isna(table.loc["2002", "alightings_pct_change"])


# ---------------------------------------------------------------------------
# Ridership sources (RIDERSHIP_SOURCE)
# ---------------------------------------------------------------------------

FIXTURES = Path(__file__).parent / "fixtures"


def test_route_and_stop_export_renamed_to_output_fields(tmp_path: Path) -> None:
    excel = _write_excel(
        tmp_path / "RIDERSHIP_BY_ROUTE_AND_STOP.xlsx",
        {
            "TIME_PERIOD": ["AM PEAK", "MIDDAY", "AM PEAK"],
            "ROUTE_NAME": [101, 101, 101],
            "STOP": ["Oak", "Oak", "Elm"],
            "STOP_ID": [1001, 1001, 1002],
            "BOARD_ALL": [2.5, 1.5, None],
            "ALIGHT_ALL": [1.0, 0.5, 2.0],
        },
    )
    with (
        patch("stops_ridership_joiner_gpd.RIDERSHIP_SOURCE", "ridership_by_route_and_stop"),
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel),
    ):
        rows, issues = target.read_and_filter_ridership()
    per_stop = target.aggregate_excel_per_stop(rows).set_index("STOP_ID")

    assert per_stop.loc["1001", "XBOARDINGS"] == pytest.approx(4.0)
    assert per_stop.loc["1001", "TOTAL"] == pytest.approx(5.5)
    # The blank cell is reported under its workbook column name.
    assert issues[["field", "issue"]].to_numpy().tolist() == [["BOARD_ALL", "blank"]]


def test_wrong_excel_layout_names_the_right_source(tmp_path: Path) -> None:
    excel = _write_excel(
        tmp_path / "r.xlsx",
        {"ROUTE_NAME": ["1"], "STOP_ID": ["1001"], "BOARD_ALL": [1.0], "ALIGHT_ALL": [1.0]},
    )
    with (
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", excel),
        pytest.raises(ValueError, match="RIDERSHIP_SOURCE = 'ridership_by_route_and_stop'"),
    ):
        target.read_and_filter_excel()


def test_load_bus_stops_keys_on_stop_id_for_tides(tmp_path: Path) -> None:
    _write_min_gtfs(tmp_path)
    with (
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", tmp_path),
        patch("stops_ridership_joiner_gpd.RIDERSHIP_SOURCE", "tides"),
    ):
        _stops, key = target.load_bus_stops()
        coords = target.load_stop_coords(tmp_path)
    assert key == "stop_id"
    assert list(coords["stop_id"]) == ["A", "B"]


def _patch_tides_main(out: Path, split: bool) -> list:
    return [
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", FIXTURES / "mock_gtfs_dc.zip"),
        patch("stops_ridership_joiner_gpd.RIDERSHIP_SOURCE", "tides"),
        patch("stops_ridership_joiner_gpd.TIDES_STOP_VISITS_PATH", FIXTURES / "stop_visits.csv"),
        patch(
            "stops_ridership_joiner_gpd.TIDES_TRIPS_PERFORMED_PATH",
            FIXTURES / "trips_performed.csv",
        ),
        patch("stops_ridership_joiner_gpd.POLYGON_LAYER", None),
        patch("stops_ridership_joiner_gpd.OUTPUT_FOLDER", out),
        patch("stops_ridership_joiner_gpd.SPLIT_BY_ROUTE", split),
        patch("stops_ridership_joiner_gpd.DRAW_PLOTS", False),
    ]


@pytest.mark.parametrize("split", [False, True])
def test_main_runs_on_tides(tmp_path: Path, split: bool) -> None:
    out = tmp_path / "out"
    patches = _patch_tides_main(out, split)
    for p in patches:
        p.start()
    try:
        assert target.main() == 0
    finally:
        for p in patches:
            p.stop()
    (run_dir,) = out.glob("stops_ridership_*")
    recon = pd.read_csv(run_dir / "ridership_reconciliation.csv").set_index("category")
    assert recon.loc["matched_to_stops", "XBOARDINGS"] > 0
    assert recon.loc["matched_to_stops", "XBOARDINGS"] == pytest.approx(
        recon.loc["grand_total", "XBOARDINGS"]
    )
    assert not (run_dir / "ridership_value_issues.csv").exists()
    if split:
        assert (run_dir / "vector" / "bus_stops_matched_DC_R10.shp").exists()


def test_main_rejects_tides_with_period_inputs(tmp_path: Path) -> None:
    with (
        patch("stops_ridership_joiner_gpd.RIDERSHIP_SOURCE", "tides"),
        patch("stops_ridership_joiner_gpd.PERIOD_INPUTS", [("a", tmp_path, tmp_path)]),
        pytest.raises(ValueError, match="PERIOD_INPUTS"),
    ):
        target.main()


def test_main_returns_2_on_tides_placeholders(tmp_path: Path) -> None:
    with (
        patch("stops_ridership_joiner_gpd.RIDERSHIP_SOURCE", "tides"),
        patch("stops_ridership_joiner_gpd.BUS_STOPS_INPUT", tmp_path),
        patch("stops_ridership_joiner_gpd.EXCEL_FILE", tmp_path / "r.xlsx"),
        patch("stops_ridership_joiner_gpd.OUTPUT_FOLDER", tmp_path / "out"),
    ):
        assert target.main() == 2
    assert not (tmp_path / "out").exists()
