from __future__ import annotations

import hashlib
import logging
import math
import re
import zipfile
from pathlib import Path

import geopandas as gpd
import matplotlib
import networkx as nx
import pandas as pd
import pytest
from pyproj import CRS
from shapely.geometry import LineString, Point, Polygon, box

matplotlib.use("Agg")  # headless backend; the module imports matplotlib.pyplot

from shapely.ops import unary_union

from scripts.service_coverage.gtfs_service_demographics_gpd import (
    CRS_EPSG_CODE,
    METERS_PER_MILE,
    ORIGINAL_AREA_FIELD,
    SYNTHETIC_FIELDS,
    AllocationInputError,
    ServiceAreaGeometryError,
    ServiceSelectionError,
    _catchment_area_share,
    _present_synthetic_cols,
    _stops_to_points_gdf,
    apply_fips_filter,
    available_synthetic_fields,
    build_pedestrian_time_network,
    build_route_shapes_gdf,
    build_service_area_polygon,
    build_walk_isochrone,
    check_buffers_cover_sources,
    check_dissolve_preserves_coverage,
    clip_and_calculate_synthetic_fields,
    crs_acres_per_square_unit,
    export_summary_to_excel,
    express_route_totals,
    flag_express_origin_candidates,
    get_included_routes,
    get_included_stops,
    load_express_route_ids,
    load_gtfs_data,
    load_id_set,
    main,
    parse_args,
    pick_buffer_distance,
    prepare_source_areas,
    quantize_node,
    run,
    suggest_express_origin_stops,
    validate_projected_crs,
    validated_fractions,
    warn_if_distorted_crs,
)

FIXTURES = Path(__file__).parent / "fixtures"

# Synthetic geometry below is laid out in metres. Offsets placed in the default
# CRS (US survey feet by default) are scaled by this factor so each test keeps its
# physical layout whatever CRS_EPSG_CODE is set to.
_UNITS_PER_M = 1.0 / CRS.from_epsg(CRS_EPSG_CODE).axis_info[0].unit_conversion_factor
# Express accounting tests build their own layers directly in a metric CRS.
_METRIC_CRS = "EPSG:32618"  # WGS 84 / UTM zone 18N

# GTFS text files this script relies on (plus shapes.txt for route geometry).
_REQUIRED_GTFS = ["trips.txt", "stop_times.txt", "routes.txt", "stops.txt", "calendar.txt"]

# The mock feed's Monday–Friday service_id. run() defaults to "4", which the
# fixture does not use, so every run() call names this one.
_FIXTURE_SERVICE_IDS = ["weekday"]


def _extract_zip(zip_path: Path, dest: Path) -> Path:
    """Extract *zip_path* into *dest* and return its single top-level folder."""
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest)
    extracted = [p for p in dest.iterdir() if p.is_dir()]
    assert len(extracted) == 1, f"Expected one top-level dir, got: {extracted}"
    return extracted[0]


@pytest.fixture(scope="module")
def dc_gtfs_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Path to the extracted mock DC GTFS feed (shared across the module)."""
    dest = tmp_path_factory.mktemp("mock_gtfs_dc")
    return _extract_zip(FIXTURES / "gtfs" / "mock_gtfs_dc.zip", dest)


@pytest.fixture(scope="module")
def dc_gtfs(dc_gtfs_dir: Path) -> dict[str, pd.DataFrame]:
    """The DC feed's required tables loaded once (all columns as strings)."""
    return load_gtfs_data(str(dc_gtfs_dir), files=_REQUIRED_GTFS)


@pytest.fixture(scope="module")
def dc_shapes(dc_gtfs_dir: Path) -> pd.DataFrame:
    """The DC feed's shapes.txt table (route geometry)."""
    return pd.read_csv(dc_gtfs_dir / "shapes.txt", dtype=str, low_memory=False)


# ---------------------------------------------------------------------------
# _present_synthetic_cols
# ---------------------------------------------------------------------------


def test_present_synthetic_cols_filters_to_existing() -> None:
    clipped = gpd.GeoDataFrame(
        {"synthetic_total_pop": [1.0], "synthetic_minority": [2.0], "geometry": [Point(0, 0)]}
    )
    cols = _present_synthetic_cols(clipped, ["total_pop", "minority", "tot_empl", "youth"])
    assert cols == ["synthetic_total_pop", "synthetic_minority"]


def test_present_synthetic_cols_empty_when_none_present() -> None:
    clipped = gpd.GeoDataFrame({"geometry": [Point(0, 0)]})
    assert _present_synthetic_cols(clipped, ["total_pop", "minority"]) == []


# ---------------------------------------------------------------------------
# get_included_stops
# ---------------------------------------------------------------------------


def _stops_df() -> pd.DataFrame:
    return pd.DataFrame({"stop_id": ["S1", "S2", "S3"], "stop_name": ["a", "b", "c"]})


def test_get_included_stops_no_filters_keeps_all() -> None:
    result = get_included_stops(_stops_df(), [], [])
    assert list(result["stop_id"]) == ["S1", "S2", "S3"]


def test_get_included_stops_include_only() -> None:
    result = get_included_stops(_stops_df(), ["S1", "S3"], [])
    assert set(result["stop_id"]) == {"S1", "S3"}


def test_get_included_stops_exclude() -> None:
    result = get_included_stops(_stops_df(), [], ["S2"])
    assert set(result["stop_id"]) == {"S1", "S3"}


def test_get_included_stops_coerces_int_ids_to_str() -> None:
    # Filter values are ints but stop_id column is str; should still match.
    result = get_included_stops(_stops_df(), [1], [])
    assert list(result["stop_id"]) == []  # "1" != "S1"
    df = pd.DataFrame({"stop_id": [1, 2, 3]})
    result = get_included_stops(df, [1, 3], [])
    assert set(result["stop_id"]) == {"1", "3"}


# ---------------------------------------------------------------------------
# get_included_routes
# ---------------------------------------------------------------------------


def _routes_df() -> pd.DataFrame:
    return pd.DataFrame({"route_id": ["R1", "R2", "R3"], "route_short_name": ["101", "202", "303"]})


def test_get_included_routes_no_filters_keeps_all() -> None:
    result = get_included_routes(_routes_df(), [], [])
    assert len(result) == 3


def test_get_included_routes_include_and_exclude() -> None:
    result = get_included_routes(_routes_df(), ["101", "202"], ["202"])
    assert list(result["route_short_name"]) == ["101"]


def test_get_included_routes_missing_column_raises() -> None:
    with pytest.raises(KeyError):
        get_included_routes(pd.DataFrame({"route_id": ["R1"]}), [], [])


# ---------------------------------------------------------------------------
# pick_buffer_distance
# ---------------------------------------------------------------------------


def test_pick_buffer_distance_normal() -> None:
    assert pick_buffer_distance("S1", 0.25, 2.0, []) == 0.25


def test_pick_buffer_distance_large() -> None:
    assert pick_buffer_distance("S1", 0.25, 2.0, ["S1"]) == 2.0


def test_pick_buffer_distance_coerces_types() -> None:
    # stop_id is int, large-buffer list holds strings.
    assert pick_buffer_distance(5, 0.25, 2.0, ["5"]) == 2.0


# ---------------------------------------------------------------------------
# quantize_node
# ---------------------------------------------------------------------------


def test_quantize_node_snaps_to_grid() -> None:
    assert quantize_node(12.3, 47.8, step=5.0) == (10.0, 50.0)


def test_quantize_node_exact_multiple_unchanged() -> None:
    assert quantize_node(100.0, 200.0, step=5.0) == (100.0, 200.0)


# ---------------------------------------------------------------------------
# build_pedestrian_time_network
# ---------------------------------------------------------------------------


def _centerlines(geoms: list[LineString], crs: str = "EPSG:3395") -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(geometry=geoms, crs=crs)


def test_build_pedestrian_time_network_basic() -> None:
    # Two connected segments sharing the (100, 0) node.
    lines = [LineString([(0, 0), (100, 0)]), LineString([(100, 0), (100, 100)])]
    graph, edge_endpoints = build_pedestrian_time_network(
        _centerlines(lines), walk_speed=10.0, node_grid=5.0
    )
    assert graph.number_of_nodes() == 3
    assert graph.number_of_edges() == 2
    assert len(edge_endpoints) == 2
    # First edge is 100 units at 10 units/s → 10 s.
    times = sorted(d["time_s"] for _, _, d in graph.edges(data=True))
    assert times == pytest.approx([10.0, 10.0])


def test_build_pedestrian_time_network_skips_zero_and_degenerate() -> None:
    # A zero-length point-line and a loop that collapses after snapping.
    lines = [LineString([(0, 0), (1, 0)])]  # 1 unit, both endpoints snap to (0,0)
    graph, _ = build_pedestrian_time_network(_centerlines(lines), walk_speed=10.0, node_grid=5.0)
    assert graph.number_of_edges() == 0


def test_build_pedestrian_time_network_requires_crs() -> None:
    gdf = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (1, 1)])])
    with pytest.raises(ValueError, match="no CRS"):
        build_pedestrian_time_network(gdf)


def test_build_pedestrian_time_network_requires_positive_speed() -> None:
    with pytest.raises(ValueError, match="walk_speed"):
        build_pedestrian_time_network(_centerlines([LineString([(0, 0), (1, 1)])]), walk_speed=0.0)


# ---------------------------------------------------------------------------
# build_route_shapes_gdf
# ---------------------------------------------------------------------------


def test_build_route_shapes_gdf_builds_one_line_per_route(
    dc_gtfs: dict[str, pd.DataFrame], dc_shapes: pd.DataFrame
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    result = build_route_shapes_gdf(dc_shapes, dc_gtfs["trips"], final_routes, CRS_EPSG_CODE)
    assert set(result.columns) == {"route_short_name", "geometry"}
    # One dissolved (multi)line per route_short_name in the DC feed.
    assert set(result["route_short_name"]) == {"10", "20", "30", "40", "50H"}
    assert result.crs.to_epsg() == CRS_EPSG_CODE
    assert (result.geometry.length > 0).all()


def test_build_route_shapes_gdf_respects_route_filter(
    dc_gtfs: dict[str, pd.DataFrame], dc_shapes: pd.DataFrame
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], ["10", "20"], [])
    result = build_route_shapes_gdf(dc_shapes, dc_gtfs["trips"], final_routes, CRS_EPSG_CODE)
    assert set(result["route_short_name"]) == {"10", "20"}


def test_build_route_shapes_gdf_none_shapes_returns_empty(dc_gtfs: dict[str, pd.DataFrame]) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    result = build_route_shapes_gdf(None, dc_gtfs["trips"], final_routes, CRS_EPSG_CODE)
    assert result.empty
    assert "route_short_name" in result.columns


def test_build_route_shapes_gdf_missing_columns_returns_empty(
    dc_gtfs: dict[str, pd.DataFrame],
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    bad = pd.DataFrame({"shape_id": ["SH1"]})  # lacks lat/lon/sequence columns
    result = build_route_shapes_gdf(bad, dc_gtfs["trips"], final_routes, CRS_EPSG_CODE)
    assert result.empty


# ---------------------------------------------------------------------------
# build_walk_isochrone
# ---------------------------------------------------------------------------


def _ped_graph() -> nx.MultiGraph:
    lines = [
        LineString([(0, 0), (100, 0)]),
        LineString([(100, 0), (200, 0)]),
        LineString([(100, 0), (100, 100)]),
    ]
    graph, _ = build_pedestrian_time_network(_centerlines(lines), walk_speed=10.0, node_grid=5.0)
    return graph


def test_build_walk_isochrone_returns_polygon() -> None:
    stops = gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:3395")
    iso = build_walk_isochrone(stops, _ped_graph(), walk_time_min=1.0, walk_speed_units_per_s=10.0)
    assert iso is not None
    assert len(iso) == 1
    assert iso.geometry.iloc[0].area > 0
    assert iso.crs == stops.crs


def test_build_walk_isochrone_empty_graph_returns_none() -> None:
    stops = gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:3395")
    iso = build_walk_isochrone(
        stops, nx.MultiGraph(), walk_time_min=10.0, walk_speed_units_per_s=10.0
    )
    assert iso is None


# US survey feet (EPSG:2248): 10 minutes at 1 ft/s gives a 600 ft network budget.
_ISO_CRS = "EPSG:2248"
_ISO_KW = dict(walk_time_min=10.0, walk_speed_units_per_s=1.0, edge_buffer_ft=50.0)


def _iso_graph(lines: list[LineString]) -> nx.MultiGraph:
    graph, _ = build_pedestrian_time_network(
        _centerlines(lines, crs=_ISO_CRS), walk_speed=1.0, node_grid=1.0
    )
    return graph


def _iso_stop(x: float, y: float) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(geometry=[Point(x, y)], crs=_ISO_CRS)


def test_build_walk_isochrone_does_not_cross_to_disconnected_street() -> None:
    # Two parallel streets 200 m apart with no connection. A straight-line circle
    # around the start would take in the far street; the network walkshed cannot.
    graph = _iso_graph([LineString([(0, 0), (1000, 0)]), LineString([(0, 200), (1000, 200)])])
    iso = build_walk_isochrone(_iso_stop(500, 0), graph, **_ISO_KW)
    assert iso is not None
    shape = iso.geometry.iloc[0]
    assert shape.contains(Point(500, 40))  # beside the stop's own street
    assert not shape.contains(Point(500, 200))  # the disconnected street
    assert not shape.intersects(LineString([(0, 200), (1000, 200)]))


def test_build_walk_isochrone_cuts_edges_at_the_remaining_budget() -> None:
    # One long edge: the walkshed reaches 600 m along it from the stop, plus the
    # 50 m edge buffer at each end — never the whole edge.
    graph = _iso_graph([LineString([(-5000, 0), (5000, 0)])])
    iso = build_walk_isochrone(_iso_stop(0, 0), graph, **_ISO_KW)
    assert iso is not None
    minx, _, maxx, _ = iso.total_bounds
    assert minx == pytest.approx(-650.0, abs=1.0)
    assert maxx == pytest.approx(650.0, abs=1.0)


def test_build_walk_isochrone_charges_the_access_walk() -> None:
    # A stop 60 m off the network has 540 m left once it reaches the street.
    graph = _iso_graph([LineString([(-5000, 0), (5000, 0)])])
    iso = build_walk_isochrone(_iso_stop(0, 60), graph, **_ISO_KW)
    assert iso is not None
    minx, _, maxx, maxy = iso.total_bounds
    assert maxx == pytest.approx(590.0, abs=1.0)
    assert minx == pytest.approx(-590.0, abs=1.0)
    assert maxy == pytest.approx(110.0, abs=1.0)  # the access walk itself is covered


def test_build_walk_isochrone_follows_the_network_around_corners() -> None:
    # An L-shaped path: 400 m east, then north. Only 200 m of budget remains at the
    # corner, so the walkshed goes 200 m up the side street, not 600 m.
    graph = _iso_graph([LineString([(0, 0), (400, 0)]), LineString([(400, 0), (400, 1000)])])
    iso = build_walk_isochrone(_iso_stop(0, 0), graph, **_ISO_KW)
    assert iso is not None
    assert iso.total_bounds[3] == pytest.approx(250.0, abs=1.0)


def test_build_walk_isochrone_skips_stops_beyond_snap_distance(
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = _iso_graph([LineString([(0, 0), (1000, 0)])])
    with caplog.at_level(logging.WARNING):
        iso = build_walk_isochrone(_iso_stop(500, 500), graph, max_snap_ft=100.0, **_ISO_KW)
    assert iso is None
    assert "from the pedestrian network" in caplog.text


# ---------------------------------------------------------------------------
# build_service_area_polygon
# ---------------------------------------------------------------------------


def _stop_points(stop_ids: list[str], coords: list[tuple[float, float]]) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {"stop_id": stop_ids},
        geometry=[Point(x, y) for x, y in coords],
        crs="EPSG:3395",
    )


def test_build_service_area_polygon_stop_buffer_area() -> None:
    pts = _stop_points(["S1"], [(0.0, 0.0)])
    result = build_service_area_polygon(
        pts,
        method="stop_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
    )
    assert result is not None
    radius_m = 0.25 * METERS_PER_MILE
    expected = math.pi * radius_m**2
    # shapely's faceted buffer slightly underestimates the true circle area.
    assert result.geometry.iloc[0].area == pytest.approx(expected, rel=0.02)


def test_build_service_area_polygon_large_buffer_applied() -> None:
    pts = _stop_points(["S1"], [(0.0, 0.0)])
    normal = build_service_area_polygon(
        pts,
        method="stop_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
    )
    large = build_service_area_polygon(
        pts,
        method="stop_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=["S1"],
    )
    ratio = large.geometry.iloc[0].area / normal.geometry.iloc[0].area
    assert ratio == pytest.approx((2.0 / 0.25) ** 2, rel=0.01)


def test_build_service_area_polygon_empty_stops_returns_none() -> None:
    empty = gpd.GeoDataFrame(
        {"stop_id": pd.Series(dtype=str)}, geometry=gpd.GeoSeries([], crs="EPSG:3395")
    )
    result = build_service_area_polygon(
        empty,
        method="stop_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
    )
    assert result is None


def test_build_service_area_polygon_route_buffer() -> None:
    pts = _stop_points(["S1"], [(0.0, 0.0)])
    route_shapes = gpd.GeoDataFrame(
        {"route_short_name": ["101"]},
        geometry=[LineString([(0, 0), (1000, 0)])],
        crs="EPSG:3395",
    )
    result = build_service_area_polygon(
        pts,
        method="route_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
        route_shapes_gdf=route_shapes,
    )
    assert result is not None
    # Area should exceed the buffered straight-line capsule's rectangle portion.
    radius_m = 0.25 * METERS_PER_MILE
    assert result.geometry.iloc[0].area > 1000 * 2 * radius_m * 0.9


def test_build_service_area_polygon_route_buffer_falls_back_to_stops() -> None:
    pts = _stop_points(["S1"], [(0.0, 0.0)])
    result = build_service_area_polygon(
        pts,
        method="route_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
        route_shapes_gdf=None,
    )
    # No route geometry → fall back to a per-stop buffer.
    assert result is not None
    radius_m = 0.25 * METERS_PER_MILE
    assert result.geometry.iloc[0].area == pytest.approx(math.pi * radius_m**2, rel=0.02)


def test_build_service_area_polygon_isochrone_falls_back_without_graph() -> None:
    pts = _stop_points(["S1"], [(0.0, 0.0)])
    result = build_service_area_polygon(
        pts,
        method="isochrone",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
        ped_graph=None,
    )
    assert result is not None  # falls back to stop buffers


# ---------------------------------------------------------------------------
# clip_and_calculate_synthetic_fields
# ---------------------------------------------------------------------------


def _demographics() -> gpd.GeoDataFrame:
    # A single 1000 x 1000 m square holding 100 people.
    square = Polygon([(0, 0), (1000, 0), (1000, 1000), (0, 1000)])
    return gpd.GeoDataFrame({"total_pop": [100]}, geometry=[square], crs="EPSG:3395")


def _half_buffer() -> gpd.GeoDataFrame:
    # Covers the left half of the demographics square.
    half = Polygon([(0, 0), (500, 0), (500, 1000), (0, 1000)])
    return gpd.GeoDataFrame(geometry=[half], crs="EPSG:3395")


def test_clip_and_calculate_synthetic_fields_half_overlap() -> None:
    result = clip_and_calculate_synthetic_fields(_demographics(), _half_buffer(), ["total_pop"])
    assert len(result) == 1
    row = result.iloc[0]
    assert row["area_perc"] == pytest.approx(0.5, rel=1e-6)
    assert row["synthetic_total_pop"] == pytest.approx(50.0, rel=1e-6)
    assert "area_ac_og" in result.columns
    assert "area_ac_cl" in result.columns


def _commute_demographics() -> gpd.GeoDataFrame:
    # The 1000x1000 m square with disaggregated commute worker counts.
    square = Polygon([(0, 0), (1000, 0), (1000, 1000), (0, 1000)])
    return gpd.GeoDataFrame(
        {"cmt_wrkrs": [800], "cmt_trnst": [200]},
        geometry=[square],
        crs="EPSG:3395",
    )


def test_commute_count_fields_are_synthetic_fields() -> None:
    # The disaggregated S0801 worker counts must be apportioned like every other count.
    fields = (
        "cmt_wrkrs",
        "cmt_trnst",
        "cmt_drove",
        "cmt_carpl",
        "cmt_wfh",
        "cmt_pmin",
        "cmt_timed",
    )
    for field in fields:
        assert field in SYNTHETIC_FIELDS


def test_unk_wage_propagates_from_supplemental_jobs_patch() -> None:
    # uscensus_tiger_join_gpd's supplemental-jobs patch writes unk_wage; it must be
    # apportioned to routes like the other job counts (and treated as employment in
    # the express directional accounting), or the patch is invisible route-level.
    from scripts.service_coverage.gtfs_service_demographics_gpd import EXPRESS_EMPLOYMENT_FIELDS

    assert "unk_wage" in SYNTHETIC_FIELDS
    assert "unk_wage" in EXPRESS_EMPLOYMENT_FIELDS


def test_clip_and_calculate_commute_counts_area_weight_and_recover_share() -> None:
    result = clip_and_calculate_synthetic_fields(
        _commute_demographics(), _half_buffer(), ["cmt_wrkrs", "cmt_trnst"]
    )
    row = result.iloc[0]
    # Half the square -> half the workers and transit commuters.
    assert row["synthetic_cmt_wrkrs"] == pytest.approx(400.0, rel=1e-6)
    assert row["synthetic_cmt_trnst"] == pytest.approx(100.0, rel=1e-6)
    # Catchment transit share is recoverable from the apportioned counts.
    assert row["synthetic_cmt_trnst"] / row["synthetic_cmt_wrkrs"] == pytest.approx(0.25, rel=1e-6)


def test_clip_and_calculate_synthetic_fields_missing_field_skipped() -> None:
    result = clip_and_calculate_synthetic_fields(
        _demographics(), _half_buffer(), ["total_pop", "does_not_exist"]
    )
    assert "synthetic_total_pop" in result.columns
    assert "synthetic_does_not_exist" not in result.columns


def _square_acres(side_m: float = 1000.0) -> float:
    return side_m**2 * crs_acres_per_square_unit("EPSG:3395")


def _quarter_buffer() -> gpd.GeoDataFrame:
    # The left quarter of the demographics square: inside the half buffer.
    return gpd.GeoDataFrame(geometry=[box(0, 0, 250, 1000)], crs="EPSG:3395")


def test_unprepared_input_area_is_replaced_not_trusted(caplog: pytest.LogCaptureFixture) -> None:
    # An arbitrary area_ac_og on a layer that was never prepared is not a verified
    # denominator: the layer is treated as the unclipped source and re-measured.
    demo = _demographics()
    demo["area_ac_og"] = 999.0
    with caplog.at_level(logging.WARNING):
        result = clip_and_calculate_synthetic_fields(demo, _half_buffer(), ["total_pop"])
    assert result["area_ac_og"].iloc[0] == pytest.approx(_square_acres())
    assert result["synthetic_total_pop"].iloc[0] == pytest.approx(50.0)
    assert "replaced 1 of 1" in caplog.text
    assert demo["area_ac_og"].iloc[0] == 999.0  # the caller's layer is not modified


def test_prepare_source_areas_replaces_stale_and_blank_values() -> None:
    # What an earlier ArcPy run leaves in its source: areas for some rows only,
    # measured on other geometry or in another CRS, blank elsewhere.
    blocks = gpd.GeoDataFrame(
        {"total_pop": [10, 20, 30], ORIGINAL_AREA_FIELD: [123.0, float("nan"), 0.0]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 300, 100), box(300, 0, 600, 100)],
        crs="EPSG:3395",
    )
    prepared = prepare_source_areas(blocks)
    expected = blocks.geometry.area * crs_acres_per_square_unit("EPSG:3395")
    assert prepared[ORIGINAL_AREA_FIELD].tolist() == pytest.approx(expected.tolist())
    assert blocks[ORIGINAL_AREA_FIELD].iloc[0] == 123.0  # input left untouched


def test_prepared_original_areas_survive_successive_clips() -> None:
    prepared = prepare_source_areas(_demographics())
    half = clip_and_calculate_synthetic_fields(prepared, _half_buffer(), ["total_pop"])
    quarter = clip_and_calculate_synthetic_fields(half, _quarter_buffer(), ["total_pop"])
    # The second clip divides by the FULL block's area carried through the first,
    # not by the half-block piece it was handed.
    assert quarter["area_ac_og"].iloc[0] == pytest.approx(_square_acres())
    assert quarter["area_perc"].iloc[0] == pytest.approx(0.25)
    assert quarter["synthetic_total_pop"].iloc[0] == pytest.approx(25.0)


def test_catchment_area_share_divides_by_the_carried_original_area() -> None:
    half = clip_and_calculate_synthetic_fields(
        prepare_source_areas(_demographics()), _half_buffer(), ["total_pop"]
    )
    share = _catchment_area_share(half, _quarter_buffer())
    assert share.iloc[0] == pytest.approx(0.25)


@pytest.mark.parametrize("bad_area", [0.0, -1.0, float("nan"), float("inf")])
def test_unusable_original_area_is_rejected_downstream(bad_area: float) -> None:
    half = clip_and_calculate_synthetic_fields(
        prepare_source_areas(_demographics()), _half_buffer(), ["total_pop"]
    )
    half[ORIGINAL_AREA_FIELD] = bad_area
    with pytest.raises(AllocationInputError, match="original area"):
        clip_and_calculate_synthetic_fields(half, _quarter_buffer(), ["total_pop"])
    with pytest.raises(AllocationInputError, match="original area"):
        _catchment_area_share(half, _quarter_buffer())


def test_undersized_original_area_is_rejected_not_inflated() -> None:
    # Half the true area once doubled the population (200 from 100) silently.
    prepared = prepare_source_areas(_demographics())
    prepared[ORIGINAL_AREA_FIELD] = _square_acres() / 2
    full = gpd.GeoDataFrame(geometry=[box(-10, -10, 1010, 1010)], crs="EPSG:3395")
    with pytest.raises(AllocationInputError, match=r"outside \[0, 1\]"):
        clip_and_calculate_synthetic_fields(prepared, full, ["total_pop"])


def test_areas_prepared_before_reprojection_are_rejected() -> None:
    reprojected = prepare_source_areas(_demographics()).to_crs("EPSG:32618")
    with pytest.raises(AllocationInputError, match="different CRS"):
        clip_and_calculate_synthetic_fields(
            reprojected, _half_buffer().to_crs("EPSG:32618"), ["total_pop"]
        )


def test_validated_fractions_clamps_noise_and_rejects_real_excursions() -> None:
    noisy = pd.Series([1.0 + 1e-9, -1e-9, 0.5])
    assert validated_fractions(noisy, what="t").tolist() == [1.0, 0.0, 0.5]
    for bad in (1.01, -0.01, float("nan")):
        with pytest.raises(AllocationInputError, match=r"outside \[0, 1\]"):
            validated_fractions(pd.Series([0.5, bad]), what="t")


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("bad", "non-numeric"),
        (None, "missing"),
        ("", "missing"),
        (float("inf"), "non-finite"),
        (-5, "negative"),
    ],
)
def test_unusable_counts_are_rejected_not_zeroed(value: object, kind: str) -> None:
    demo = _demographics()
    demo["total_pop"] = pd.Series([value], dtype=object)
    with pytest.raises(AllocationInputError, match=kind):
        clip_and_calculate_synthetic_fields(demo, _half_buffer(), ["total_pop"])


def test_unusable_count_rejected_in_express_catchment_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The separate population/employment re-weighting validates counts itself
    # rather than trusting the earlier clip to have done so.
    import scripts.service_coverage.gtfs_service_demographics_gpd as mod

    real_clip = mod.clip_and_calculate_synthetic_fields

    def clip_then_corrupt(*args: object, **kwargs: object) -> gpd.GeoDataFrame:
        clipped = real_clip(*args, **kwargs)  # type: ignore[arg-type]
        clipped["total_pop"] = clipped["total_pop"].astype(object)
        clipped.loc[clipped.index[0], "total_pop"] = "bad"
        return clipped

    monkeypatch.setattr(mod, "clip_and_calculate_synthetic_fields", clip_then_corrupt)
    with pytest.raises(AllocationInputError, match="non-numeric"):
        express_route_totals(
            _express_stops(), _express_demographics(), _EXP_FIELDS, **_express_kwargs()
        )


def test_available_synthetic_fields_reports_absent_fields_as_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        present = available_synthetic_fields(_demographics(), ["total_pop", "lep"])
    assert present == ["total_pop"]
    assert "unavailable" in caplog.text and "lep" in caplog.text
    with pytest.raises(AllocationInputError, match="none of the requested"):
        available_synthetic_fields(_demographics(), ["lep"])


def test_no_intersecting_demographics_is_reported_not_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    far = gpd.GeoDataFrame(geometry=[box(50_000, 0, 51_000, 1000)], crs="EPSG:3395")
    with caplog.at_level(logging.WARNING):
        result = clip_and_calculate_synthetic_fields(
            _demographics(), far, ["total_pop"], label="Route 99"
        )
    assert result.empty
    assert float(result["synthetic_total_pop"].sum()) == 0.0
    assert "Route 99: no demographic polygons intersect it" in caplog.text


def test_prepare_source_areas_rejects_invalid_polygons() -> None:
    bowtie = Polygon([(0, 0), (10, 10), (10, 0), (0, 10)])
    demo = gpd.GeoDataFrame({"total_pop": [1]}, geometry=[bowtie], crs="EPSG:3395")
    with pytest.raises(AllocationInputError, match="invalid"):
        prepare_source_areas(demo)


# ---------------------------------------------------------------------------
# Generated-geometry checks
# ---------------------------------------------------------------------------


def test_check_buffers_cover_sources_rejects_misplaced_and_invalid_buffers() -> None:
    stops = [Point(0, 0), Point(100, 0)]
    good = [p.buffer(10) for p in stops]
    check_buffers_cover_sources(good, stops, what="t")
    misplaced = [good[0], Point(500, 0).buffer(10)]
    with pytest.raises(ServiceAreaGeometryError, match="do not contain"):
        check_buffers_cover_sources(misplaced, stops, what="t", labels=["A", "B"])
    bowtie = Polygon([(-5, -5), (5, 5), (5, -5), (-5, 5)])
    with pytest.raises(ServiceAreaGeometryError, match="invalid"):
        check_buffers_cover_sources([bowtie, good[1]], stops, what="t")


def test_check_dissolve_preserves_coverage_rejects_lost_parts() -> None:
    parts = [Point(0, 0).buffer(10), Point(100, 0).buffer(10)]
    check_dissolve_preserves_coverage(parts, unary_union(parts), what="t")
    with pytest.raises(ServiceAreaGeometryError, match="lost coverage"):
        check_dissolve_preserves_coverage(parts, parts[0], what="t")
    clipped_away = unary_union(parts).difference(box(95, -20, 120, 20))
    with pytest.raises(ServiceAreaGeometryError, match="lost coverage"):
        check_dissolve_preserves_coverage(parts, clipped_away, what="t")


def test_build_service_area_polygon_rejects_empty_buffers() -> None:
    stops = _stop_points(["A"], [(0.0, 0.0)])
    with pytest.raises(ServiceAreaGeometryError, match="missing or empty"):
        build_service_area_polygon(
            stops,
            method="stop_buffer",
            buffer_distance_mi=0.0,
            large_buffer_distance_mi=0.0,
            stop_ids_large_buffer=[],
        )


# ---------------------------------------------------------------------------
# export_summary_to_excel
# ---------------------------------------------------------------------------


def test_export_summary_to_excel_roundtrip(tmp_path: Path) -> None:
    out = tmp_path / "nested" / "summary.xlsx"
    export_summary_to_excel({"synthetic_total_pop": 50, "synthetic_total_hh": 20}, str(out))
    assert out.is_file()
    df = pd.read_excel(out)
    assert len(df) == 1
    assert df["synthetic_total_pop"].iloc[0] == 50
    assert df["synthetic_total_hh"].iloc[0] == 20


# ---------------------------------------------------------------------------
# apply_fips_filter
# ---------------------------------------------------------------------------


def test_apply_fips_filter_empty_returns_unchanged() -> None:
    gdf = gpd.GeoDataFrame({"FIPS": ["11001", "51059"]}, geometry=[Point(0, 0), Point(1, 1)])
    result = apply_fips_filter(gdf, [])
    assert len(result) == 2


def test_apply_fips_filter_by_fips_column() -> None:
    gdf = gpd.GeoDataFrame({"FIPS": ["11001", "51059"]}, geometry=[Point(0, 0), Point(1, 1)])
    result = apply_fips_filter(gdf, ["11001"])
    assert list(result["FIPS"]) == ["11001"]


def test_apply_fips_filter_derives_from_geoid() -> None:
    gdf = gpd.GeoDataFrame(
        {"GEOID20": ["110010001001", "510590001001"]},
        geometry=[Point(0, 0), Point(1, 1)],
    )
    result = apply_fips_filter(gdf, ["11001"])
    assert len(result) == 1
    assert result["FIPS"].iloc[0] == "11001"


def test_apply_fips_filter_no_column_skips() -> None:
    gdf = gpd.GeoDataFrame({"other": ["a", "b"]}, geometry=[Point(0, 0), Point(1, 1)])
    result = apply_fips_filter(gdf, ["11001"])
    assert len(result) == 2  # filter skipped, nothing dropped


# ---------------------------------------------------------------------------
# load_gtfs_data
# ---------------------------------------------------------------------------


def test_load_gtfs_data_loads_required_files(dc_gtfs: dict[str, pd.DataFrame]) -> None:
    assert set(dc_gtfs) == {"trips", "stop_times", "routes", "stops", "calendar"}
    assert set(dc_gtfs["routes"]["route_short_name"]) == {"10", "20", "30", "40", "50H"}
    # dtype=str by default → IDs are read as strings rather than coerced numbers.
    assert all(isinstance(v, str) for v in dc_gtfs["stops"]["stop_id"])


def test_load_gtfs_data_missing_folder_raises() -> None:
    with pytest.raises(OSError, match="does not exist"):
        load_gtfs_data("/no/such/folder", files=["stops.txt"])


def test_load_gtfs_data_missing_file_raises(dc_gtfs_dir: Path) -> None:
    with pytest.raises(OSError, match="Missing GTFS files"):
        load_gtfs_data(str(dc_gtfs_dir), files=["nonexistent.txt"])


def test_run_raises_on_missing_demographics(tmp_path: Path, dc_gtfs_dir: Path) -> None:
    # run() used to catch every error and return, so a missing demographics
    # input exited 0 and looked identical to "produced nothing" to a calling
    # script. It must now surface the failure instead.
    with pytest.raises(FileNotFoundError, match="Demographics shapefile not found"):
        run(
            analysis_mode="route",
            service_area_method="stop_buffer",
            gtfs_data_path=str(dc_gtfs_dir),
            service_ids_to_include=_FIXTURE_SERVICE_IDS,
            demographics_shp_path=str(tmp_path / "does_not_exist.shp"),
            output_directory=str(tmp_path / "out"),
        )


def test_run_route_buffer_reads_shapes_from_zip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # shapes.txt used to be looked up with os.path.join(gtfs_data_path, ...),
    # which never exists for a .zip feed, so route_buffer always fell back to
    # stop buffers. The archive nests it one folder deep (dc/shapes.txt).
    with (
        caplog.at_level(logging.INFO),
        pytest.raises(FileNotFoundError, match="Demographics shapefile not found"),
    ):
        run(
            analysis_mode="network",
            service_area_method="route_buffer",
            gtfs_data_path=str(FIXTURES / "gtfs" / "mock_gtfs_dc.zip"),
            service_ids_to_include=_FIXTURE_SERVICE_IDS,
            demographics_shp_path=str(tmp_path / "does_not_exist.shp"),
            output_directory=str(tmp_path / "out"),
        )
    assert "Loaded shapes.txt" in caplog.text
    assert "fall back to stop buffers" not in caplog.text


def test_run_route_buffer_warns_when_zip_has_no_shapes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    no_shapes_zip = tmp_path / "no_shapes.zip"
    with (
        zipfile.ZipFile(FIXTURES / "gtfs" / "mock_gtfs_dc.zip") as src,
        zipfile.ZipFile(no_shapes_zip, "w") as dst,
    ):
        for name in src.namelist():
            if not name.endswith("shapes.txt"):
                dst.writestr(name, src.read(name))

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(FileNotFoundError, match="Demographics shapefile not found"),
    ):
        run(
            analysis_mode="network",
            service_area_method="route_buffer",
            gtfs_data_path=str(no_shapes_zip),
            service_ids_to_include=_FIXTURE_SERVICE_IDS,
            demographics_shp_path=str(tmp_path / "does_not_exist.shp"),
            output_directory=str(tmp_path / "out"),
        )
    assert "fall back to stop buffers" in caplog.text


def test_run_stops_when_service_id_not_in_feed(
    tmp_path: Path, dc_gtfs_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The default "4" is not a service_id in the mock feed. The run logs
    # calendar.txt, flags the unchanged default, and stops with the feed's
    # service_ids before reading the demographics, without a traceback.
    with (
        caplog.at_level(logging.INFO),
        pytest.raises(ServiceSelectionError, match=r"weekday \(203 trips\)"),
    ):
        run(
            analysis_mode="route",
            service_area_method="stop_buffer",
            gtfs_data_path=str(dc_gtfs_dir),
            demographics_shp_path=str(tmp_path / "does_not_exist.shp"),
            output_directory=str(tmp_path / "out"),
        )
    assert "calendar.txt (4 service_id row(s))" in caplog.text
    assert "still the default ['4']" in caplog.text
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert all(r.exc_info is None for r in errors)


def test_main_exit_code_for_service_id(tmp_path: Path, dc_gtfs_dir: Path) -> None:
    argv = [
        "--gtfs-path",
        str(dc_gtfs_dir),
        "--demographics-shp",
        str(tmp_path / "does_not_exist.shp"),
        "--output-dir",
        str(tmp_path / "out"),
    ]
    # A service_id the feed lacks is a configuration error (2); a present one gets
    # past the check and fails later on the missing demographics input (1).
    assert main(argv) == 2
    assert main([*argv, "--service-ids", "saturday"]) == 1


def test_parse_args_service_ids() -> None:
    assert parse_args([]).service_ids == ["4"]
    assert parse_args(["--service-ids", "4", "5"]).service_ids == ["4", "5"]
    assert parse_args(["--service-ids"]).service_ids == []  # every trip


# ---------------------------------------------------------------------------
# _stops_to_points_gdf
# ---------------------------------------------------------------------------


def test_stops_to_points_gdf_builds_points(dc_gtfs: dict[str, pd.DataFrame]) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    result = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert result is not None
    assert "stop_id" in result.columns
    assert "route_short_name" in result.columns
    assert result.crs.to_epsg() == CRS_EPSG_CODE
    assert (result.geometry.geom_type == "Point").all()


def test_stops_to_points_gdf_respects_route_filter(dc_gtfs: dict[str, pd.DataFrame]) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], ["10"], [])
    result = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert result is not None
    assert set(result["route_short_name"]) == {"10"}


def test_stops_to_points_gdf_uses_requested_crs(dc_gtfs: dict[str, pd.DataFrame]) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], ["10"], [])
    result = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], [], crs=32618
    )
    assert result is not None
    assert result.crs.to_epsg() == 32618


@pytest.mark.parametrize("code", [2248, 26985])
def test_validate_projected_crs_accepts_feet_and_metres(code: int) -> None:
    assert validate_projected_crs(code).is_projected


def test_default_crs_is_projected_in_feet() -> None:
    assert "foot" in validate_projected_crs(CRS_EPSG_CODE).axis_info[0].unit_name


def test_crs_acres_per_square_unit_follows_the_crs_unit() -> None:
    assert crs_acres_per_square_unit("EPSG:3395") == pytest.approx(1 / 4046.86)
    assert crs_acres_per_square_unit("EPSG:2248") == pytest.approx(1 / 43_560, rel=1e-4)


def test_build_service_area_polygon_buffers_in_feet() -> None:
    # A quarter mile is 1,320 ft: the buffer must use the CRS's feet, not metres.
    pts = gpd.GeoDataFrame({"stop_id": ["S1"]}, geometry=[Point(0.0, 0.0)], crs="EPSG:2248")
    result = build_service_area_polygon(
        pts,
        method="stop_buffer",
        buffer_distance_mi=0.25,
        large_buffer_distance_mi=2.0,
        stop_ids_large_buffer=[],
    )
    assert result is not None
    assert result.geometry.iloc[0].area == pytest.approx(math.pi * 1_320.0**2, rel=0.02)


def test_clip_and_calculate_synthetic_fields_acres_in_feet() -> None:
    side = 43_560**0.5  # one acre, in feet
    block = gpd.GeoDataFrame({"total_pop": [10]}, geometry=[box(0, 0, side, side)], crs="EPSG:2248")
    half = gpd.GeoDataFrame(geometry=[box(0, 0, side / 2, side)], crs="EPSG:2248")
    result = clip_and_calculate_synthetic_fields(block, half, ["total_pop"])
    assert result["area_ac_og"].iloc[0] == pytest.approx(1.0, rel=1e-4)
    assert result["area_ac_cl"].iloc[0] == pytest.approx(0.5, rel=1e-4)
    assert result["synthetic_total_pop"].iloc[0] == pytest.approx(5.0, rel=1e-4)


def test_validate_projected_crs_rejects_geographic() -> None:
    with pytest.raises(ValueError, match="not a projected"):
        validate_projected_crs(4326)


def test_warn_if_distorted_crs_flags_world_mercator(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        mercator = warn_if_distorted_crs(validate_projected_crs(3395), -77.03, 38.9)
    assert mercator == pytest.approx(0.283, abs=0.01)  # sec(38.9°) - 1
    assert "distorts distances" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        local = warn_if_distorted_crs(validate_projected_crs(26985), -77.03, 38.9)
    assert local < 0.001
    assert "distorts distances" not in caplog.text


def test_run_crs_override_keeps_stops_and_demographics_aligned(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    # Stops used to be projected with the module default while the demographics
    # followed the override, so the two never overlapped and every route read 0.
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_utm = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], [], crs=32618
    )
    assert stops_utm is not None
    minx, miny, maxx, maxy = stops_utm.total_bounds
    demo = gpd.GeoDataFrame(
        {"total_pop": [1_000]},
        geometry=[box(minx - 5_000, miny - 5_000, maxx + 5_000, maxy + 5_000)],
        crs="EPSG:32618",
    )
    demo_path = tmp_path / "demo_utm.shp"
    demo.to_file(demo_path)

    out_dir = tmp_path / "out"
    run(
        analysis_mode="route",
        service_area_method="stop_buffer",
        gtfs_data_path=str(dc_gtfs_dir),
        service_ids_to_include=_FIXTURE_SERVICE_IDS,
        demographics_shp_path=str(demo_path),
        output_directory=str(out_dir),
        crs_epsg_code=32618,
    )
    summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
    assert (summary["total_pop"] > 0).all()


def test_stops_to_points_gdf_no_matching_stops_returns_none(
    dc_gtfs: dict[str, pd.DataFrame],
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    result = _stops_to_points_gdf(
        dc_gtfs["trips"],
        dc_gtfs["stop_times"],
        dc_gtfs["stops"],
        final_routes,
        ["DOES_NOT_EXIST"],
        [],
    )
    assert result is None


# ---------------------------------------------------------------------------
# load_express_route_ids
# ---------------------------------------------------------------------------


def test_load_express_route_ids_inline_only() -> None:
    assert load_express_route_ids(["101", "303"], None) == {"101", "303"}


def test_load_express_route_ids_none_returns_empty() -> None:
    assert load_express_route_ids(None, None) == set()


def test_load_express_route_ids_trims_dedups_and_coerces() -> None:
    # Whitespace trimmed, duplicates collapsed, non-str ids coerced to str.
    assert load_express_route_ids([" 101 ", "101", 303], None) == {"101", "303"}


def test_load_express_route_ids_unions_inline_and_file(tmp_path: Path) -> None:
    f = tmp_path / "express.txt"
    f.write_text("101\n# whole-line comment\n202  # inline comment\n\n303\n", encoding="utf-8")
    assert load_express_route_ids(["404"], str(f)) == {"101", "202", "303", "404"}


def test_load_express_route_ids_missing_file_warns_and_keeps_inline(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        result = load_express_route_ids(["101"], str(tmp_path / "nope.txt"))
    assert result == {"101"}
    assert "not found" in caplog.text


def test_load_express_route_ids_reads_repo_fixture() -> None:
    # The shipped example fixture demonstrates the on-disk format.
    result = load_express_route_ids(
        None, str(FIXTURES / "planning_settings" / "express_routes.txt")
    )
    assert result == {"101", "303"}


# ---------------------------------------------------------------------------
# run() route mode — service_type labeling (Phase 1)
# ---------------------------------------------------------------------------


def _covering_demographics(stops_gdf: gpd.GeoDataFrame, tmp_path: Path) -> Path:
    """Write a demographics shapefile whose single square covers every stop."""
    minx, miny, maxx, maxy = stops_gdf.total_bounds
    pad = 5_000.0 * _UNITS_PER_M  # 5 km, comfortably larger than the 0.25-mile stop buffer
    demo = gpd.GeoDataFrame(
        {"total_pop": [1_000]},
        geometry=[box(minx - pad, miny - pad, maxx + pad, maxy + pad)],
        crs=f"EPSG:{CRS_EPSG_CODE}",
    )
    path = tmp_path / "demo.shp"
    demo.to_file(path)
    return path


def test_run_route_mode_labels_express_routes(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None
    demo_path = _covering_demographics(stops_gdf, tmp_path)

    express_id = str(dc_gtfs["routes"]["route_id"].iloc[0])
    out_dir = tmp_path / "out"
    run(
        analysis_mode="route",
        service_area_method="stop_buffer",
        gtfs_data_path=str(dc_gtfs_dir),
        service_ids_to_include=_FIXTURE_SERVICE_IDS,
        demographics_shp_path=str(demo_path),
        output_directory=str(out_dir),
        express_route_ids=[express_id],
    )

    summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
    assert "service_type" in summary.columns
    assert set(summary["service_type"]) <= {"express", "local"}

    route_ids = summary["route_id"].astype(str)
    assert (summary.loc[route_ids == express_id, "service_type"] == "express").all()
    assert (summary.loc[route_ids != express_id, "service_type"] == "local").all()
    # Exactly the one named route is flagged express.
    assert (summary["service_type"] == "express").sum() == 1


def test_run_route_mode_all_local_without_express_list(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None
    demo_path = _covering_demographics(stops_gdf, tmp_path)

    out_dir = tmp_path / "out"
    run(
        analysis_mode="route",
        service_area_method="stop_buffer",
        gtfs_data_path=str(dc_gtfs_dir),
        service_ids_to_include=_FIXTURE_SERVICE_IDS,
        demographics_shp_path=str(demo_path),
        output_directory=str(out_dir),
        express_route_ids=[],
    )

    summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
    assert (summary["service_type"] == "local").all()


def _block_grid(stops_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """A 3 x 3 grid of populated blocks covering every stop, in the default CRS."""
    minx, miny, maxx, maxy = stops_gdf.total_bounds
    pad = 5_000.0 * _UNITS_PER_M
    xs = [minx - pad + i * (maxx - minx + 2 * pad) / 3 for i in range(4)]
    ys = [miny - pad + j * (maxy - miny + 2 * pad) / 3 for j in range(4)]
    cells = [box(xs[i], ys[j], xs[i + 1], ys[j + 1]) for i in range(3) for j in range(3)]
    return gpd.GeoDataFrame(
        {"total_pop": [1_000 * (k + 1) for k in range(9)]},
        geometry=cells,
        crs=f"EPSG:{CRS_EPSG_CODE}",
    )


def test_run_ignores_partial_area_ac_og_left_by_an_earlier_arcpy_run(
    tmp_path: Path,
    dc_gtfs_dir: Path,
    dc_gtfs: dict[str, pd.DataFrame],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # gtfs_service_demographics_arcpy used to write area_ac_og into its source layer:
    # only for blocks near that run's buffer, measured in that layer's CRS, blank
    # elsewhere. Read back by this script, the blanks became zero population and the
    # foreign-CRS areas skewed every covered fraction. Results must now match a
    # clean input exactly.
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None
    clean = _block_grid(stops_gdf)
    contaminated = clean.copy()
    foreign_ac = clean.to_crs("EPSG:3857").area / 4046.86  # Web Mercator acres
    contaminated[ORIGINAL_AREA_FIELD] = foreign_ac.where(clean.index < 4)  # rest blank

    totals = {}
    for name, layer in (("clean", clean), ("contaminated", contaminated)):
        layer.to_file(tmp_path / f"{name}.shp")
        out_dir = tmp_path / f"out_{name}"
        with caplog.at_level(logging.WARNING):
            run(
                analysis_mode="route",
                service_area_method="stop_buffer",
                gtfs_data_path=str(dc_gtfs_dir),
                service_ids_to_include=_FIXTURE_SERVICE_IDS,
                demographics_shp_path=str(tmp_path / f"{name}.shp"),
                output_directory=str(out_dir),
            )
        totals[name] = pd.read_csv(out_dir / "service_demographics_by_route.csv")

    assert "replaced 9 of 9 value(s) (5 blank)" in caplog.text
    assert (totals["clean"]["total_pop"] > 0).all()
    pd.testing.assert_frame_equal(totals["clean"], totals["contaminated"])


def test_run_stops_on_an_unusable_count_without_a_traceback(
    tmp_path: Path,
    dc_gtfs_dir: Path,
    dc_gtfs: dict[str, pd.DataFrame],
    caplog: pytest.LogCaptureFixture,
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None
    blocks = _block_grid(stops_gdf)
    blocks["total_pop"] = blocks["total_pop"].astype(float)
    blocks.loc[:, "total_pop"] = float("nan")  # written to the shapefile as null
    path = tmp_path / "blocks.shp"
    blocks.to_file(path)

    argv = [
        "--gtfs-path",
        str(dc_gtfs_dir),
        "--demographics-shp",
        str(path),
        "--output-dir",
        str(tmp_path / "out"),
        "--analysis-mode",
        "route",
        "--service-ids",
        *_FIXTURE_SERVICE_IDS,
    ]
    with caplog.at_level(logging.ERROR):
        assert main(argv) == 1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "demographic count 'total_pop' has" in errors[0].getMessage()
    assert errors[0].exc_info is None


# ---------------------------------------------------------------------------
# Run log
# ---------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _route_mode_argv(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> list[str]:
    """CLI args for a route-mode run on the mock feed and a 3 x 3 block grid."""
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None
    _block_grid(stops_gdf).to_file(tmp_path / "blocks.shp")
    return [
        "--gtfs-path",
        str(dc_gtfs_dir),
        "--demographics-shp",
        str(tmp_path / "blocks.shp"),
        "--output-dir",
        str(tmp_path / "out"),
        "--analysis-mode",
        "route",
        "--service-ids",
        *_FIXTURE_SERVICE_IDS,
    ]


def test_main_writes_runlog_with_config_settings_and_fingerprints(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    express_file = tmp_path / "express.txt"
    express_file.write_text("# no express routes in this feed\n", encoding="utf-8")
    argv = _route_mode_argv(tmp_path, dc_gtfs_dir, dc_gtfs)
    assert main([*argv, "--express-routes-file", str(express_file)]) == 0

    runlog = (tmp_path / "out" / "gtfs_service_demographics_runlog.txt").read_text(encoding="utf-8")
    # The config block is verbatim from source; the settings are as resolved,
    # so the CLI's route mode wins over the block's "network".
    assert "CONFIGURATION (verbatim from source)" in runlog
    assert 'ANALYSIS_MODE = "network"' in runlog
    assert re.search(r"^Analysis mode:\s+route$", runlog, re.M)
    assert re.search(r"^Service IDs:\s+weekday$", runlog, re.M)
    assert re.search(r"^Demographic features:\s+9 ", runlog, re.M)
    # The layer carries only total_pop; the other configured fields are named as
    # unavailable rather than left out silently.
    assert re.search(r"^Fields allocated:\s+total_pop$", runlog, re.M)
    assert re.search(r"^Fields unavailable:\s+total_hh, tot_empl, ", runlog, re.M)
    shp = tmp_path / "blocks.shp"
    assert f"Demographics .shp: {shp}\n  sha256: {_sha256(shp.read_bytes())}" in runlog
    assert f"Demographics .prj: {shp.with_suffix('.prj')}" in runlog
    assert f"GTFS stops.txt: {dc_gtfs_dir / 'stops.txt'}" in runlog
    assert f"Express routes file: {express_file}" in runlog
    assert "unreadable" not in runlog


@pytest.mark.parametrize(("required", "exit_code"), [(True, 1), (False, 0)])
def test_unwritable_runlog_fails_the_run_only_when_required(
    tmp_path: Path,
    dc_gtfs_dir: Path,
    dc_gtfs: dict[str, pd.DataFrame],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    required: bool,
    exit_code: int,
) -> None:
    import scripts.service_coverage.gtfs_service_demographics_gpd as mod

    monkeypatch.setattr(mod, "REQUIRE_RUN_LOG", required)
    argv = _route_mode_argv(tmp_path, dc_gtfs_dir, dc_gtfs)
    # A directory where the log file should go makes the write itself fail.
    (tmp_path / "out" / mod.RUN_LOG_FILENAME).mkdir(parents=True)
    with caplog.at_level(logging.ERROR):
        assert main(argv) == exit_code
    assert "Error writing run log" in caplog.text
    assert ("no configuration record" in caplog.text) is required


def test_write_run_log_falls_back_to_a_live_snapshot_without_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.service_coverage.gtfs_service_demographics_gpd as mod

    monkeypatch.setattr(mod, "SELF_PATH", None)  # as in a Jupyter kernel
    monkeypatch.setattr(mod, "SOURCE_FILE_OVERRIDE", "")
    assert mod.write_run_log(tmp_path / "new", ["Analysis mode: route"], ["GTFS input: x"])
    runlog = (tmp_path / "new" / mod.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert "CONFIGURATION (live snapshot — source file unavailable)" in runlog
    assert "ANALYSIS_MODE = 'network'" in runlog
    assert "Analysis mode: route" in runlog

    # Pointing SOURCE_FILE_OVERRIDE at the script restores verbatim capture.
    monkeypatch.setattr(mod, "SOURCE_FILE_OVERRIDE", mod.__file__)
    assert mod.write_run_log(tmp_path / "new", [], [])
    runlog = (tmp_path / "new" / mod.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert "CONFIGURATION (verbatim from source)" in runlog


def test_input_fingerprints_cover_feeds_layers_and_id_files(tmp_path: Path) -> None:
    import scripts.service_coverage.gtfs_service_demographics_gpd as mod

    feed = tmp_path / "feed"
    feed.mkdir()
    for name in _REQUIRED_GTFS:
        (feed / name).write_bytes(name.encode())
    blocks = tmp_path / "blocks.shp"
    blocks.write_bytes(b"shp")
    blocks.with_suffix(".dbf").write_bytes(b"dbf")  # no .prj beside it
    network = tmp_path / "centerlines.zip"
    network.write_bytes(b"zip")
    ids = tmp_path / "origins.txt"
    ids.write_bytes(b"S1\n")

    lines = mod.input_fingerprints(
        str(feed),
        str(blocks),
        str(network),
        id_files=[("Express origin stops file", ids), ("Express routes file", None)],
    )
    expected = [(f"GTFS {n}", feed / n, n.encode()) for n in _REQUIRED_GTFS]  # no shapes.txt
    expected += [
        ("Demographics .shp", blocks, b"shp"),
        ("Demographics .dbf", blocks.with_suffix(".dbf"), b"dbf"),
        ("Pedestrian network", network, b"zip"),
        ("Express origin stops file", ids, b"S1\n"),
    ]
    assert lines == [
        line
        for label, path, data in expected
        for line in (f"{label}: {path}", f"  sha256: {_sha256(data)}")
    ]

    zipped = mod.input_fingerprints(str(tmp_path / "missing.zip"), str(network))
    assert zipped[:2] == [f"GTFS input: {tmp_path / 'missing.zip'}", "  sha256: unreadable"]


# ---------------------------------------------------------------------------
# load_id_set (generic override loader)
# ---------------------------------------------------------------------------


def test_load_id_set_inline_only() -> None:
    assert load_id_set(["S1", "S2"], None) == {"S1", "S2"}


def test_load_id_set_none_returns_empty() -> None:
    assert load_id_set(None, None) == set()


def test_load_id_set_trims_dedups_and_coerces() -> None:
    assert load_id_set([" S1 ", "S1", 7], None) == {"S1", "7"}


def test_load_id_set_unions_inline_and_file(tmp_path: Path) -> None:
    f = tmp_path / "ids.txt"
    f.write_text("1001\n# comment\n2005  # inline\n\n3009\n", encoding="utf-8")
    assert load_id_set(["4000"], str(f), kind="express origin stop") == {
        "1001",
        "2005",
        "3009",
        "4000",
    }


def test_load_id_set_missing_file_warns_and_keeps_inline(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        result = load_id_set(["S1"], str(tmp_path / "nope.txt"), kind="express origin stop")
    assert result == {"S1"}
    assert "not found" in caplog.text


def test_load_id_set_reads_origin_stops_fixture() -> None:
    result = load_id_set(None, str(FIXTURES / "express_origin_stops.txt"))
    assert result == {"1001", "2005"}


def test_load_express_route_ids_delegates_to_load_id_set() -> None:
    # The Phase 1 wrapper is now a thin alias over the generic loader.
    assert load_express_route_ids(["101", "303"], None) == {"101", "303"}


# ---------------------------------------------------------------------------
# run() route mode — express origin drive-access buffer (Phase 2)
# ---------------------------------------------------------------------------


def test_run_route_mode_express_origin_widens_catchment(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    # A demographics layer with two parts (World Mercator metres):
    #   - a background square covering every stop (so each route always has a
    #     non-empty clip), and
    #   - a small "far block" placed 1 km east of the easternmost stop — beyond
    #     every stop's 0.25-mi (~402 m) walk buffer, but inside a 2.0-mi
    #     (~3219 m) drive buffer. Only that stop's route can reach it, and only
    #     when the stop is treated as an express origin.
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None

    minx, miny, maxx, maxy = stops_gdf.total_bounds
    origin_idx = stops_gdf.geometry.x.idxmax()
    origin_stop_id = str(stops_gdf.loc[origin_idx, "stop_id"])
    origin_route = str(stops_gdf.loc[origin_idx, "route_short_name"])
    oy = stops_gdf.loc[origin_idx].geometry.y

    m = _UNITS_PER_M
    background = box(minx - 450 * m, miny - 450 * m, maxx + 450 * m, maxy + 450 * m)
    far_cx = maxx + 1_000.0 * m  # ≥ 1 km from every stop (all stops have x ≤ maxx)
    far_block = box(far_cx - 100 * m, oy - 100 * m, far_cx + 100 * m, oy + 100 * m)
    demo = gpd.GeoDataFrame(
        {"total_pop": [5_000, 1_000]},
        geometry=[background, far_block],
        crs=f"EPSG:{CRS_EPSG_CODE}",
    )
    demo_path = tmp_path / "demo.shp"
    demo.to_file(demo_path)

    def _route_pop(out_dir: Path, express_origins: list[str]) -> float:
        run(
            analysis_mode="route",
            service_area_method="stop_buffer",
            gtfs_data_path=str(dc_gtfs_dir),
            service_ids_to_include=_FIXTURE_SERVICE_IDS,
            demographics_shp_path=str(demo_path),
            output_directory=str(out_dir),
            express_origin_buffer_distance=2.0,
            express_origin_stop_ids=express_origins,
        )
        summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
        match = summary["route_short_name"].astype(str) == origin_route
        return summary.loc[match, "total_pop"].sum()

    walk_pop = _route_pop(tmp_path / "walk", [])
    drive_pop = _route_pop(tmp_path / "drive", [origin_stop_id])

    # The walk buffer never reaches the far block; the drive buffer does, so the
    # express-origin run captures strictly more population on that route.
    assert drive_pop > walk_pop


# ---------------------------------------------------------------------------
# flag_express_origin_candidates (Phase 3 advisory ranking)
# ---------------------------------------------------------------------------


def test_flag_express_origin_candidates_flags_low_jobs() -> None:
    df = pd.DataFrame(
        {
            "route_short_name": ["X", "X", "X", "X"],
            "stop_id": ["A", "B", "C", "D"],
            "nearby_jobs": [100.0, 50.0, 10.0, 0.0],
        }
    )
    out = flag_express_origin_candidates(df, threshold=0.2)
    flags = dict(zip(out["stop_id"], out["likely_origin"]))
    # max is 100; threshold 0.2 -> cutoff 20. C (10) and D (0) are flagged.
    assert flags == {"A": False, "B": False, "C": True, "D": True}
    # jobs_share is the within-route share (sum = 160).
    share = dict(zip(out["stop_id"], out["jobs_share"]))
    assert share["A"] == pytest.approx(100.0 / 160.0)


def test_flag_express_origin_candidates_independent_per_route() -> None:
    df = pd.DataFrame(
        {
            "route_short_name": ["X", "X", "Y", "Y"],
            "stop_id": ["A", "B", "C", "D"],
            # Route Y's 10 would be flagged against X's max but not its own.
            "nearby_jobs": [100.0, 10.0, 12.0, 10.0],
        }
    )
    out = flag_express_origin_candidates(df, threshold=0.2)
    flags = dict(zip(out["stop_id"], out["likely_origin"]))
    assert bool(flags["B"])  # 10 < 0.2 * 100
    assert not bool(flags["D"])  # 10 is not < 0.2 * 12 within route Y


def test_flag_express_origin_candidates_all_zero_flags_nothing() -> None:
    df = pd.DataFrame(
        {"route_short_name": ["X", "X"], "stop_id": ["A", "B"], "nearby_jobs": [0.0, 0.0]}
    )
    out = flag_express_origin_candidates(df, threshold=0.2)
    assert not out["likely_origin"].any()


# ---------------------------------------------------------------------------
# suggest_express_origin_stops (Phase 3 advisory end-to-end)
# ---------------------------------------------------------------------------


def test_suggest_express_origin_stops_writes_candidates(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    all_stops = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert all_stops is not None

    # Target the route with the most distinct stops, and place a jobs cluster on
    # one of its stops so that stop reads as a destination and the rest as
    # job-poor likely origins.
    counts = (
        all_stops.drop_duplicates(["route_short_name", "stop_id"])
        .groupby("route_short_name")
        .size()
    )
    target_short = str(counts.idxmax())
    routes = dc_gtfs["routes"]
    route_id = str(
        routes.loc[routes["route_short_name"].astype(str) == target_short, "route_id"].iloc[0]
    )

    route_stops = all_stops[all_stops["route_short_name"].astype(str) == target_short]
    anchor = route_stops.drop_duplicates("stop_id").iloc[0]
    anchor_stop_id = str(anchor["stop_id"])
    ax, ay = anchor.geometry.x, anchor.geometry.y
    half = 200 * _UNITS_PER_M
    jobs_block = box(ax - half, ay - half, ax + half, ay + half)
    demo = gpd.GeoDataFrame(
        {"tot_empl": [1_000]}, geometry=[jobs_block], crs=f"EPSG:{CRS_EPSG_CODE}"
    )

    ranked = suggest_express_origin_stops(
        dc_gtfs["trips"],
        dc_gtfs["stop_times"],
        routes,
        dc_gtfs["stops"],
        demo,
        express_route_ids={route_id},
        buffer_distance_mi=0.25,
        jobs_field="tot_empl",
        threshold=0.2,
        output_dir=str(tmp_path),
    )

    assert ranked is not None
    assert (tmp_path / "express_origin_candidates.csv").is_file()
    assert {
        "route_short_name",
        "stop_id",
        "nearby_jobs",
        "jobs_share",
        "likely_origin",
    } <= set(ranked.columns)

    anchor_row = ranked[ranked["stop_id"].astype(str) == anchor_stop_id].iloc[0]
    assert anchor_row["nearby_jobs"] > 0  # the destination stop sees the jobs
    assert not bool(anchor_row["likely_origin"])  # and is therefore not an origin
    assert bool(ranked["likely_origin"].any())  # job-poor stops are flagged


def test_suggest_express_origin_stops_no_jobs_field_is_noop(
    tmp_path: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    # Demographics layer without the jobs field -> advisory cannot run.
    demo = gpd.GeoDataFrame(
        {"total_pop": [100]}, geometry=[box(0, 0, 1, 1)], crs=f"EPSG:{CRS_EPSG_CODE}"
    )
    route_id = str(dc_gtfs["routes"]["route_id"].iloc[0])
    result = suggest_express_origin_stops(
        dc_gtfs["trips"],
        dc_gtfs["stop_times"],
        dc_gtfs["routes"],
        dc_gtfs["stops"],
        demo,
        express_route_ids={route_id},
        buffer_distance_mi=0.25,
        jobs_field="tot_empl",
        threshold=0.2,
        output_dir=str(tmp_path),
    )
    assert result is None
    assert not (tmp_path / "express_origin_candidates.csv").exists()


# ---------------------------------------------------------------------------
# express_route_totals — access-mode accounting math (Phase 4)
# ---------------------------------------------------------------------------

# Projected metres (_METRIC_CRS). Origin and destination sit 50 km apart,
# far beyond either buffer, so the two end catchments never overlap.
_ORIGIN_XY = (0.0, 0.0)
_DEST_XY = (50_000.0, 0.0)
_EXP_FIELDS = ["total_pop", "tot_empl"]
_EXP_EMPL = ["tot_empl"]


def _express_stops() -> gpd.GeoDataFrame:
    """One origin stop and one destination stop on the same route."""
    return gpd.GeoDataFrame(
        {"stop_id": ["O", "D"], "route_short_name": ["X", "X"]},
        geometry=[Point(*_ORIGIN_XY), Point(*_DEST_XY)],
        crs=_METRIC_CRS,
    )


def _express_demographics() -> gpd.GeoDataFrame:
    """Population at the origin, employment at the destination, small cross-terms.

    Each 200 m block sits fully inside its end's buffer, so it area-weights to
    its full count: a home block and a few park-and-ride jobs at the origin, a
    job block and a little housing at the destination.
    """
    ox, oy = _ORIGIN_XY
    dx, dy = _DEST_XY
    home = box(ox - 100, oy - 100, ox + 100, oy + 100)
    job = box(dx - 100, dy - 100, dx + 100, dy + 100)
    return gpd.GeoDataFrame(
        {
            "total_pop": [1_000, 20],  # origin home block, destination housing
            "tot_empl": [5, 2_000],  # origin park-and-ride jobs, destination jobs
        },
        geometry=[home, job],
        crs=_METRIC_CRS,
    )


def _express_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = dict(
        origin_stop_ids={"O"},
        walk_buffer_mi=0.25,
        origin_buffer_mi=2.0,
        employment_fields=_EXP_EMPL,
        zero_origin_employment=True,
        zero_destination_population=True,
    )
    base.update(overrides)
    return base


def test_express_route_totals_keeps_keystones_zeroes_crossterms() -> None:
    totals, combined = express_route_totals(
        _express_stops(), _express_demographics(), _EXP_FIELDS, **_express_kwargs()
    )
    assert totals is not None and combined is not None
    # Unidirectional defaults: population from the origin drive-shed, employment
    # from the destination walk buffer; the 5 origin jobs and 20 destination
    # residents (the cross-terms) are dropped.
    assert totals["total_pop"] == 1_000
    assert totals["tot_empl"] == 2_000


@pytest.mark.parametrize("zero_crossterms", [True, False])
def test_express_route_totals_export_sums_to_totals(zero_crossterms: bool) -> None:
    # The per-route shapefile must carry the same numbers as the route CSV: with the
    # cross-terms dropped, the destination's 20 residents and the origin's 5 jobs sit
    # inside the exported catchment but must not be counted in its synthetic fields.
    totals, combined = express_route_totals(
        _express_stops(),
        _express_demographics(),
        _EXP_FIELDS,
        **_express_kwargs(
            zero_origin_employment=zero_crossterms,
            zero_destination_population=zero_crossterms,
        ),
    )
    assert totals is not None and combined is not None
    for field in _EXP_FIELDS:
        assert combined[f"synthetic_{field}"].sum() == pytest.approx(totals[field], abs=0.5)
    assert len(combined) == 2  # each block written once


def test_express_route_totals_keeps_crossterms_when_flags_false() -> None:
    # Both flags False is the bidirectional case: both ends contribute.
    totals, _ = express_route_totals(
        _express_stops(),
        _express_demographics(),
        _EXP_FIELDS,
        **_express_kwargs(zero_origin_employment=False, zero_destination_population=False),
    )
    assert totals is not None
    assert totals["total_pop"] == 1_020  # origin 1000 + destination 20
    assert totals["tot_empl"] == 2_005  # destination 2000 + origin 5 (walk-scaled)


def test_express_route_totals_zero_flags_are_independent() -> None:
    # Zero origin employment only -> destination population is retained.
    totals, _ = express_route_totals(
        _express_stops(),
        _express_demographics(),
        _EXP_FIELDS,
        **_express_kwargs(zero_origin_employment=True, zero_destination_population=False),
    )
    assert totals is not None
    assert totals["total_pop"] == 1_020  # origin 1000 + destination 20
    assert totals["tot_empl"] == 2_000  # destination only


def test_express_route_totals_employment_is_walk_scaled_at_origin() -> None:
    # Origin jobs beyond the walk buffer but within the wide drive buffer must NOT
    # be counted: employment is walk-scaled even at a park-and-ride origin, while
    # population there is drive-scaled (captured by the wide buffer).
    ox, oy = _ORIGIN_XY
    dx, dy = _DEST_XY
    home = box(ox - 100, oy - 100, ox + 100, oy + 100)  # at the origin stop
    # 1 km east of the origin: inside the 2.0-mi drive buffer, beyond the 0.25-mi
    # walk buffer (~402 m).
    origin_far = box(ox + 900, oy - 100, ox + 1_100, oy + 100)
    job = box(dx - 100, dy - 100, dx + 100, dy + 100)  # at the destination stop
    demo = gpd.GeoDataFrame(
        {
            "total_pop": [1_000, 300, 0],  # home, far origin housing, destination
            "tot_empl": [0, 500, 2_000],  # -, far origin jobs, destination jobs
        },
        geometry=[home, origin_far, job],
        crs=_METRIC_CRS,
    )
    totals, _ = express_route_totals(
        _express_stops(),
        demo,
        _EXP_FIELDS,
        **_express_kwargs(zero_origin_employment=False, zero_destination_population=False),
    )
    assert totals is not None
    # Population drive-scaled at the origin: home 1000 + far origin 300 = 1300.
    assert totals["total_pop"] == 1_300
    # Employment walk-scaled: the 500 far-origin jobs are beyond the walk buffer
    # and excluded; only the destination's 2000 (walk) count.
    assert totals["tot_empl"] == 2_000


def test_express_route_totals_no_origin_returns_none() -> None:
    # Unidirectional defaults with no origin stop -> empty drive-shed -> None.
    totals, combined = express_route_totals(
        _express_stops(),
        _express_demographics(),
        _EXP_FIELDS,
        **_express_kwargs(origin_stop_ids=set()),
    )
    assert totals is None and combined is None


def test_express_route_totals_all_origin_returns_none() -> None:
    # Unidirectional defaults with every stop an origin -> empty walk destination
    # end -> None.
    totals, combined = express_route_totals(
        _express_stops(),
        _express_demographics(),
        _EXP_FIELDS,
        **_express_kwargs(origin_stop_ids={"O", "D"}),
    )
    assert totals is None and combined is None


# ---------------------------------------------------------------------------
# run() route mode — access-mode accounting wiring (Phase 4)
# ---------------------------------------------------------------------------


def test_run_route_mode_express_direction_labels(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None
    demo_path = _covering_demographics(stops_gdf, tmp_path)

    # Pick two distinct route_short_names that have stops (so they appear in the
    # summary), and flag one unidirectional and one bidirectional by route_id.
    shorts = stops_gdf["route_short_name"].astype(str).unique().tolist()
    assert len(shorts) >= 2
    uni_short, bi_short = shorts[0], shorts[1]

    def _ids_for(short: str) -> list[str]:
        return (
            final_routes.loc[final_routes["route_short_name"].astype(str) == short, "route_id"]
            .astype(str)
            .tolist()
        )

    out_dir = tmp_path / "out"
    run(
        analysis_mode="route",
        service_area_method="stop_buffer",
        gtfs_data_path=str(dc_gtfs_dir),
        service_ids_to_include=_FIXTURE_SERVICE_IDS,
        demographics_shp_path=str(demo_path),
        output_directory=str(out_dir),
        express_unidirectional_route_ids=_ids_for(uni_short),
        express_bidirectional_route_ids=_ids_for(bi_short),
    )

    summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
    assert "express_direction" in summary.columns
    summary["route_short_name"] = summary["route_short_name"].astype(str)
    summary["express_direction"] = summary["express_direction"].fillna("")

    uni_rows = summary["route_short_name"] == uni_short
    bi_rows = summary["route_short_name"] == bi_short
    assert (summary.loc[uni_rows, "express_direction"] == "unidirectional").all()
    assert (summary.loc[bi_rows, "express_direction"] == "bidirectional").all()
    assert (summary.loc[uni_rows, "service_type"] == "express").all()
    assert (summary.loc[bi_rows, "service_type"] == "express").all()

    others = summary[~(uni_rows | bi_rows)]
    assert (others["service_type"] == "local").all()
    assert (others["express_direction"] == "").all()


def test_run_route_mode_bidirectional_employment_walk_scaled(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None

    minx, miny, maxx, maxy = stops_gdf.total_bounds
    origin_idx = stops_gdf.geometry.x.idxmax()
    origin_stop_id = str(stops_gdf.loc[origin_idx, "stop_id"])
    origin_route = str(stops_gdf.loc[origin_idx, "route_short_name"])
    oy = stops_gdf.loc[origin_idx].geometry.y
    origin_route_ids = (
        final_routes.loc[final_routes["route_short_name"].astype(str) == origin_route, "route_id"]
        .astype(str)
        .tolist()
    )

    m = _UNITS_PER_M
    background = box(minx - 450 * m, miny - 450 * m, maxx + 450 * m, maxy + 450 * m)
    # A block 1 km east of the origin stop: inside the 2.0-mi drive buffer but
    # beyond every 0.25-mi walk buffer, carrying both population and employment.
    far_cx = maxx + 1_000.0 * m
    far_block = box(far_cx - 100 * m, oy - 100 * m, far_cx + 100 * m, oy + 100 * m)

    def _row(name: str, demo: gpd.GeoDataFrame) -> pd.Series:
        demo_path = tmp_path / f"{name}_demo.shp"
        demo.to_file(demo_path)
        out_dir = tmp_path / name
        run(
            analysis_mode="route",
            service_area_method="stop_buffer",
            gtfs_data_path=str(dc_gtfs_dir),
            service_ids_to_include=_FIXTURE_SERVICE_IDS,
            demographics_shp_path=str(demo_path),
            output_directory=str(out_dir),
            express_origin_buffer_distance=2.0,
            express_origin_stop_ids=[origin_stop_id],
            express_bidirectional_route_ids=origin_route_ids,
        )
        summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
        match = summary["route_short_name"].astype(str) == origin_route
        return summary.loc[match].iloc[0]

    only_bg = gpd.GeoDataFrame(
        {"total_pop": [5_000], "tot_empl": [4_000]},
        geometry=[background],
        crs=f"EPSG:{CRS_EPSG_CODE}",
    )
    with_far = gpd.GeoDataFrame(
        {"total_pop": [5_000, 1_000], "tot_empl": [4_000, 1_000]},
        geometry=[background, far_block],
        crs=f"EPSG:{CRS_EPSG_CODE}",
    )
    base = _row("base", only_bg)
    plus = _row("plus", with_far)

    assert base["express_direction"] == "bidirectional"
    # Population is drive-scaled at the origin, so the far block (inside the 2-mi
    # drive buffer) lifts the population total.
    assert plus["total_pop"] > base["total_pop"]
    # Employment is walk-scaled everywhere, so the far block (beyond every walk
    # buffer) is not counted — employment is identical with and without it.
    assert plus["tot_empl"] == base["tot_empl"]


def test_run_route_mode_origin_employment_knob_changes_total(
    tmp_path: Path, dc_gtfs_dir: Path, dc_gtfs: dict[str, pd.DataFrame]
) -> None:
    final_routes = get_included_routes(dc_gtfs["routes"], [], [])
    stops_gdf = _stops_to_points_gdf(
        dc_gtfs["trips"], dc_gtfs["stop_times"], dc_gtfs["stops"], final_routes, [], []
    )
    assert stops_gdf is not None

    minx, miny, maxx, maxy = stops_gdf.total_bounds
    origin_idx = stops_gdf.geometry.x.idxmax()
    origin_stop_id = str(stops_gdf.loc[origin_idx, "stop_id"])
    origin_route = str(stops_gdf.loc[origin_idx, "route_short_name"])
    origin_route_ids = (
        final_routes.loc[final_routes["route_short_name"].astype(str) == origin_route, "route_id"]
        .astype(str)
        .tolist()
    )

    # Uniform employment everywhere; the origin is the easternmost stop, so its
    # walk buffer covers area no other stop's does.
    m = _UNITS_PER_M
    background = box(minx - 450 * m, miny - 450 * m, maxx + 450 * m, maxy + 450 * m)
    demo = gpd.GeoDataFrame(
        {"total_pop": [5_000], "tot_empl": [4_000]},
        geometry=[background],
        crs=f"EPSG:{CRS_EPSG_CODE}",
    )
    demo_path = tmp_path / "demo.shp"
    demo.to_file(demo_path)

    def _empl(out_dir: Path, zero_origin_empl: bool) -> float:
        run(
            analysis_mode="route",
            service_area_method="stop_buffer",
            gtfs_data_path=str(dc_gtfs_dir),
            service_ids_to_include=_FIXTURE_SERVICE_IDS,
            demographics_shp_path=str(demo_path),
            output_directory=str(out_dir),
            express_origin_buffer_distance=2.0,
            express_origin_stop_ids=[origin_stop_id],
            express_unidirectional_route_ids=origin_route_ids,
            express_zero_origin_employment=zero_origin_empl,
        )
        summary = pd.read_csv(out_dir / "service_demographics_by_route.csv")
        match = summary["route_short_name"].astype(str) == origin_route
        return float(summary.loc[match, "tot_empl"].iloc[0])

    # Employment is walk-scaled everywhere. Keeping origin employment adds the
    # origin stops' own walk-buffer jobs; dropping it counts only the non-origin
    # (destination) stops, so keeping it is strictly larger.
    keep = _empl(tmp_path / "keep", zero_origin_empl=False)
    drop = _empl(tmp_path / "drop", zero_origin_empl=True)
    assert keep > drop
