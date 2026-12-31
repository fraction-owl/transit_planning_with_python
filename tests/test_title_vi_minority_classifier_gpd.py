"""Tests for scripts/service_coverage/title_vi_minority_classifier_gpd.py.

Every test works on the same synthetic Census grid in EPSG:2248 (US feet), so each
expected share can be worked out by hand::

    y=2000 +---------+---------+---------+---------+
           | T100 BG2 (60% min.) | T200 BG2 (no residents)
    y=1000 +---------+---------+---------+---------+
           | T100 BG1 (80% min.) | T200 BG1 (20% min.)
    y=0    +---------+---------+---------+---------+
          x=0      1000      2000      3000      4000   (offset by X0, Y0)

Each block is 1000 ft square and holds 100 residents, except the no-residents pair.
Over the whole layer, 320 of 600 residents are minority (53.3%), so tract 100's block
groups are predominantly minority and tract 200 BG1 is not.
"""

from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from pyproj import CRS, Transformer
from shapely.geometry import LineString, Point, box

import scripts.national_data_tools.uscensus_tiger_join_gpd as tiger
import scripts.service_coverage.title_vi_minority_classifier_gpd as mod

CRS_FT = CRS.from_epsg(2248)
X0, Y0 = 1_300_000.0, 440_000.0  # near Washington, DC in Maryland State Plane feet

# (block GEOID, column, row, population, minority)
BLOCKS = [
    ("110010001001001", 0, 0, 100, 80),
    ("110010001001002", 1, 0, 100, 80),
    ("110010001002001", 0, 1, 100, 60),
    ("110010001002002", 1, 1, 100, 60),
    ("110010002001001", 2, 0, 100, 20),
    ("110010002001002", 3, 0, 100, 20),
    ("110010002002001", 2, 1, 0, 0),
    ("110010002002002", 3, 1, 0, 0),
]
LAYER_SHARE = 320 / 600


def _xy(x: float, y: float) -> tuple[float, float]:
    return (X0 + x, Y0 + y)


def _line(*points: tuple[float, float]) -> LineString:
    return LineString([_xy(x, y) for x, y in points])


def _blocks_frame() -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        {
            "GEOID20": [b[0] for b in BLOCKS],
            "total_pop": [float(b[3]) for b in BLOCKS],
            "minority": [float(b[4]) for b in BLOCKS],
        },
        geometry=[
            box(X0 + 1000 * col, Y0 + 1000 * row, X0 + 1000 * (col + 1), Y0 + 1000 * (row + 1))
            for _, col, row, _, _ in BLOCKS
        ],
        crs=CRS_FT,
    )


def _write_blocks(tmp_path: Path) -> Path:
    path = tmp_path / "blocks_plus_data.shp"
    _blocks_frame().to_file(path)
    return path


def _classified_blocks(level: str = "block_group") -> gpd.GeoDataFrame:
    """Blocks as load_census_blocks returns them, with categories from the layer share."""
    raw = _blocks_frame()
    geoids = mod.normalize_geoids(raw["GEOID20"])
    blocks = gpd.GeoDataFrame(
        {
            "geoid": geoids,
            "area_id": mod.assign_area_ids(geoids, level),
            "pop": raw["total_pop"],
            "minority": raw["minority"],
        },
        geometry=raw.geometry,
        crs=CRS_FT,
    )
    areas = mod.classify_areas(blocks, LAYER_SHARE)
    blocks["category"] = blocks["area_id"].map(areas.set_index("area_id")["category"])
    return blocks


# Route paths on the grid (feet, before the X0/Y0 offset).
ROUTE_PATHS = {
    # Half its length (x 100-2000) in the minority block groups -> minority.
    "A": [(100, 500), (3900, 500)],
    # 500 of 2400 ft in minority areas (20.8%) -> non-minority.
    "B": [(1500, 500), (3900, 500)],
    # Along x=2000, the boundary between minority and non-minority block groups.
    "D": [(2000, 100), (2000, 900)],
    # Runs 2000 of its 5000 ft east of the Census layer.
    "E": [(1000, 500), (6000, 500)],
}
# Route F: one trip wholly in minority areas, three wholly outside them.
F_MINORITY = [(100, 500), (1900, 500)]
F_OTHER = [(2100, 500), (3900, 500)]


def _write_gtfs(folder: Path) -> Path:
    """Write a GTFS feed for routes A, B, D, E and F, with shapes and end/mid stops."""
    folder.mkdir(parents=True, exist_ok=True)
    to_ll = Transformer.from_crs(CRS_FT, 4326, always_xy=True)
    shapes = {**{f"sh_{k}": v for k, v in ROUTE_PATHS.items()}}
    shapes["sh_F1"] = F_MINORITY
    shapes["sh_F2"] = F_OTHER
    shape_rows, stop_rows, time_rows, trip_rows = [], [], [], []
    stop_ids: dict[tuple[float, float], str] = {}

    def stop_for(x: float, y: float) -> str:
        if (x, y) not in stop_ids:
            stop_id = f"s{len(stop_ids) + 1}"
            lon, lat = to_ll.transform(*_xy(x, y))
            stop_ids[(x, y)] = stop_id
            stop_rows.append(f"{stop_id},0{len(stop_ids)},Stop {stop_id},{lat:.8f},{lon:.8f}")
        return stop_ids[(x, y)]

    for shape_id, pts in shapes.items():
        line = LineString(pts)
        dense = [line.interpolate(f, normalized=True) for f in np.linspace(0, 1, 21)]
        for seq, p in enumerate(dense, start=1):
            lon, lat = to_ll.transform(*_xy(p.x, p.y))
            shape_rows.append(f"{shape_id},{lat:.8f},{lon:.8f},{seq}")

    trips = [("A", "sh_A", 1), ("B", "sh_B", 1), ("D", "sh_D", 1), ("E", "sh_E", 1)]
    trips += [("F", "sh_F1", 1), ("F", "sh_F2", 3)]
    n = 0
    for route_id, shape_id, count in trips:
        pts = LineString(shapes[shape_id])
        stop_pts = [pts.interpolate(f, normalized=True) for f in (0.0, 0.5, 1.0)]
        for _ in range(count):
            n += 1
            trip_id = f"t{n}"
            trip_rows.append(f"{route_id},wk,{trip_id},{shape_id}")
            for seq, p in enumerate(stop_pts, start=1):
                stop_id = stop_for(round(p.x, 3), round(p.y, 3))
                clock = f"08:{seq:02d}:00"
                time_rows.append(f"{trip_id},{clock},{clock},{stop_id},{seq}")

    (folder / "routes.txt").write_text(
        "route_id,route_short_name,route_long_name,route_type\n"
        + "".join(f"{r},{r},Route {r},3\n" for r in ("A", "B", "D", "E", "F")),
        encoding="utf-8",
    )
    (folder / "trips.txt").write_text(
        "route_id,service_id,trip_id,shape_id\n" + "\n".join(trip_rows) + "\n", encoding="utf-8"
    )
    (folder / "stop_times.txt").write_text(
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n" + "\n".join(time_rows) + "\n",
        encoding="utf-8",
    )
    (folder / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_lat,stop_lon\n" + "\n".join(stop_rows) + "\n",
        encoding="utf-8",
    )
    (folder / "shapes.txt").write_text(
        "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n" + "\n".join(shape_rows) + "\n",
        encoding="utf-8",
    )
    return folder


# ---------------------------------------------------------------------------
# GEOIDs and areas
# ---------------------------------------------------------------------------


def test_normalize_geoids_drops_summary_level_prefix() -> None:
    ids = pd.Series(["1000000US110010001001001", " 110010001001002 "])
    assert mod.normalize_geoids(ids).tolist() == ["110010001001001", "110010001001002"]


@pytest.mark.parametrize(
    ("level", "expected"),
    [("block", "110010001001001"), ("block_group", "110010001001"), ("tract", "11001000100")],
)
def test_assign_area_ids_slices_geoid_by_level(level: str, expected: str) -> None:
    assert mod.assign_area_ids(pd.Series(["110010001001001"]), level).iloc[0] == expected


def test_assign_area_ids_rejects_ids_too_short_for_level() -> None:
    with pytest.raises(mod.ConfigurationError, match="at least 12 digits"):
        mod.assign_area_ids(pd.Series(["11001000100"]), "block_group")


def test_classify_areas_compares_with_service_area_share() -> None:
    areas = mod.classify_areas(_classified_blocks(), LAYER_SHARE).set_index("area_id")
    assert areas.loc["110010001001", "classification"] == mod.CLASS_MINORITY
    assert areas.loc["110010001002", "classification"] == mod.CLASS_MINORITY
    assert areas.loc["110010002001", "classification"] == mod.CLASS_NON_MINORITY
    assert areas.loc["110010002002", "classification"] == mod.CLASS_NO_RESIDENTS
    assert areas.loc["110010001001", "share_minority"] == pytest.approx(0.8)
    assert np.isnan(areas.loc["110010002002", "share_minority"])


def test_classify_areas_needs_share_to_exceed_threshold() -> None:
    # An area exactly at the service-area share is not predominantly minority.
    areas = mod.classify_areas(_classified_blocks(), 0.6).set_index("area_id")
    assert areas.loc["110010001002", "classification"] == mod.CLASS_NON_MINORITY
    assert areas.loc["110010001001", "classification"] == mod.CLASS_MINORITY


def test_tract_level_merges_block_groups() -> None:
    areas = mod.classify_areas(_classified_blocks("tract"), LAYER_SHARE).set_index("area_id")
    assert areas.loc["11001000100", "pop"] == 400
    assert areas.loc["11001000100", "share_minority"] == pytest.approx(0.7)
    assert areas.loc["11001000200", "classification"] == mod.CLASS_NON_MINORITY


def test_minority_share_varies_within_tracts() -> None:
    assert mod.minority_share_varies_within_tracts(_classified_blocks()) is True
    blocks = _classified_blocks()
    blocks["minority"] = blocks["pop"] * 0.5
    assert mod.minority_share_varies_within_tracts(blocks) is False


# ---------------------------------------------------------------------------
# Apportionment and area shares
# ---------------------------------------------------------------------------


def test_apportion_population_takes_area_share_of_each_block() -> None:
    # Covers half of block 1001 (80 of 100 minority) and half of block 1002.
    zone = mod._as_geometry_array([box(X0, Y0, X0 + 2000, Y0 + 500)])
    counts = mod.apportion_population(zone, _classified_blocks())
    assert counts.loc[0, "pop"] == pytest.approx(100)
    assert counts.loc[0, "minority"] == pytest.approx(80)


def test_category_area_shares_reports_outside_layer() -> None:
    zone = mod._as_geometry_array([box(X0 - 1000, Y0, X0 + 1000, Y0 + 1000)])
    shares = mod.category_area_shares(zone, _classified_blocks()).iloc[0]
    assert shares[mod.CAT_MINORITY] == pytest.approx(0.5)
    assert shares[mod.CAT_OUTSIDE] == pytest.approx(0.5)
    assert shares.sum() == pytest.approx(1.0)


def test_split_into_pieces_keeps_total_length() -> None:
    line = LineString([(0, 0), (1234, 0), (1234, 777)])
    pieces = mod.split_into_pieces(line, 500)
    assert len(pieces) == 5  # ceil(2011 / 500)
    assert sum(p.length for p in pieces) == pytest.approx(line.length)
    assert max(p.length for p in pieces) <= 500 + 1e-9


# ---------------------------------------------------------------------------
# Route miles
# ---------------------------------------------------------------------------


def _path_lengths(tolerance: float) -> pd.DataFrame:
    paths = gpd.GeoSeries(
        [_line(*pts) for pts in ROUTE_PATHS.values()], index=list(ROUTE_PATHS), crs=CRS_FT
    )
    return mod.path_category_lengths(paths, _classified_blocks(), tolerance, 500.0)


@pytest.mark.parametrize("tolerance", [0.0, 100.0])
def test_path_category_lengths_splits_miles_by_area(tolerance: float) -> None:
    lengths = _path_lengths(tolerance)
    share = lengths[mod.CAT_MINORITY] / lengths["length"]
    assert share["A"] == pytest.approx(0.5, abs=0.01)
    assert share["B"] == pytest.approx(500 / 2400, abs=0.01)
    outside = lengths[mod.CAT_OUTSIDE] / lengths["length"]
    assert outside["E"] == pytest.approx(0.4, abs=0.01)
    assert share["E"] == pytest.approx(0.2, abs=0.01)


def test_boundary_street_splits_between_both_sides() -> None:
    lengths = _path_lengths(100.0)
    share = lengths.loc["D", mod.CAT_MINORITY] / lengths.loc["D", "length"]
    assert share == pytest.approx(0.5, abs=0.01)


def test_boundary_street_counts_once_without_tolerance() -> None:
    lengths = _path_lengths(0.0).loc["D"]
    assert lengths[[*mod.CATEGORIES, mod.CAT_OUTSIDE]].sum() == pytest.approx(lengths["length"])


def test_summarize_routes_weights_patterns_by_trips() -> None:
    paths = gpd.GeoSeries(
        [_line(*F_MINORITY), _line(*F_OTHER)], index=["p_min", "p_other"], crs=CRS_FT
    )
    lengths = mod.path_category_lengths(paths, _classified_blocks(), 100.0, 500.0)
    routes = pd.DataFrame(
        {"route_id": ["F"], "route": ["F"], "route_long_name": [""], "route_type": [3]}
    )
    trips = pd.DataFrame(
        {
            "route_id": ["F"] * 4,
            "trip_id": ["t1", "t2", "t3", "t4"],
            "path_id": ["p_min", "p_other", "p_other", "p_other"],
        }
    )
    table = mod.summarize_routes(routes, trips, lengths, {}, unit_to_ft=1.0)
    row = table.iloc[0]
    assert row["n_trips"] == 4
    assert row["revenue_miles"] == pytest.approx(4 * 1800 / 5280, rel=1e-3)
    assert row["share_minority_miles"] == pytest.approx(0.25, abs=0.01)


# ---------------------------------------------------------------------------
# Stops
# ---------------------------------------------------------------------------


def test_stop_containing_area_on_boundary_and_outside() -> None:
    points = mod._as_geometry_array(
        [Point(_xy(500, 500)), Point(_xy(2000, 500)), Point(_xy(3500, 500)), Point(_xy(9000, 0))]
    )
    result = mod.stop_containing_area(points, _classified_blocks(), 100.0)
    shares = result["share_minority_circle"]
    assert shares[0] == pytest.approx(1.0)
    assert shares[1] == pytest.approx(0.5, abs=0.01)
    assert shares[2] == pytest.approx(0.0)
    assert np.isnan(shares[3])
    assert result.loc[0, "area_id"] == "110010001001"
    labels = mod.classify_stops_by_area(shares).tolist()
    assert labels == [
        mod.CLASS_MINORITY_AREA,
        mod.CLASS_MINORITY_AREA,
        mod.CLASS_NON_MINORITY_AREA,
        mod.CLASS_UNCLASSIFIED,
    ]


def test_classify_by_catchment_needs_residents() -> None:
    labels = mod.classify_by_catchment(
        pd.Series([100.0, 100.0, 0.0]), pd.Series([60.0, 40.0, 0.0]), 0.5
    ).tolist()
    assert labels == [mod.CLASS_MINORITY, mod.CLASS_NON_MINORITY, mod.CLASS_UNCLASSIFIED]


def test_classification_flag_leaves_unclassified_blank() -> None:
    labels = pd.Series([mod.CLASS_MINORITY, mod.CLASS_NON_MINORITY, mod.CLASS_UNCLASSIFIED])
    flag = mod.classification_flag(labels, mod.CLASS_MINORITY, mod.CLASS_NON_MINORITY)
    assert flag.dtype == "boolean"
    assert flag.iloc[:2].tolist() == [True, False]
    assert pd.isna(flag.iloc[2])


def test_file_fingerprint_reads_shapefile_attributes(tmp_path: Path) -> None:
    """The counts live in the .dbf, so changing only them changes the fingerprint."""
    path = _write_blocks(tmp_path)
    before = mod.file_fingerprint(path)
    assert len(before) == mod.FINGERPRINT_DIGITS
    assert mod.file_fingerprint(path) == before
    changed = _blocks_frame()
    changed.loc[0, "minority"] = 79.0
    changed.to_file(path)
    assert mod.file_fingerprint(path) != before


# ---------------------------------------------------------------------------
# Settings and inputs
# ---------------------------------------------------------------------------


def _settings(**overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "geography_level": "block_group",
        "service_area_method": "stop_buffer",
        "service_area_path": None,
        "buffer_miles": 0.25,
        "buffer_miles_by_route_type": {},
        "route_method": "revenue_miles",
        "route_minority_mile_share": 1 / 3,
        "boundary_tolerance_ft": 100.0,
        "stop_method": "containing_area",
    }
    settings.update(overrides)
    return settings


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"geography_level": "county"}, "GEOGRAPHY_LEVEL"),
        ({"route_method": "ridership"}, "ROUTE_METHOD"),
        ({"service_area_method": "polygon"}, "SERVICE_AREA_PATH"),
        ({"buffer_miles": 0}, "BUFFER_MILES"),
        ({"buffer_miles_by_route_type": {1: -0.5}}, r"BUFFER_MILES_BY_ROUTE_TYPE\[1\]"),
        ({"route_minority_mile_share": 1.5}, "ROUTE_MINORITY_MILE_SHARE"),
        ({"boundary_tolerance_ft": -1.0}, "BOUNDARY_TOLERANCE_FT"),
    ],
)
def test_validate_settings_rejects_bad_values(overrides: dict, message: str) -> None:
    with pytest.raises(mod.ConfigurationError, match=message):
        mod.validate_settings(**_settings(**overrides))  # type: ignore[arg-type]


def test_load_census_blocks_names_missing_minority_field(tmp_path: Path) -> None:
    path = tmp_path / "no_minority.shp"
    _blocks_frame().drop(columns="minority").to_file(path)
    with pytest.raises(mod.ConfigurationError, match="P9"):
        mod.load_census_blocks(
            path,
            CRS_FT,
            id_field="GEOID20",
            population_field="total_pop",
            minority_field="minority",
            geography_level="block_group",
        )


def test_defaults_read_the_census_pipeline_output(tmp_path: Path) -> None:
    """The default field names match what uscensus_tiger_join_gpd.py writes."""
    raw = _blocks_frame()
    tiger_blocks = gpd.GeoDataFrame(
        {"GEOID20": raw["GEOID20"], "POP20": raw["total_pop"], "HOUSING20": 40.0},
        geometry=raw.geometry,
        crs=CRS_FT,
    )
    tract_attrs = pd.DataFrame(
        {"tract_fips": ["11001000100", "11001000200"], "minority": [280.0, 40.0]}
    )
    joined = tiger.attach_demographics_to_blocks(tiger_blocks, tract_attrs)
    path = tmp_path / "va_md_dc_blocks_plus_data.shp"
    tiger.write_geo(joined, str(path))
    blocks = mod.load_census_blocks(
        path,
        CRS_FT,
        id_field=mod.BLOCK_ID_FIELD,
        population_field=mod.POPULATION_FIELD,
        minority_field=mod.MINORITY_FIELD,
        geography_level=mod.GEOGRAPHY_LEVEL,
    )
    assert blocks["pop"].sum() == pytest.approx(600)
    assert blocks["minority"].sum() == pytest.approx(320)
    # The pipeline splits tract counts by population: one share per tract.
    assert mod.minority_share_varies_within_tracts(blocks) is False


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------


def test_run_classifies_routes_and_stops(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = mod.run(
        gtfs_path=_write_gtfs(tmp_path / "gtfs"),
        census_blocks_path=_write_blocks(tmp_path),
        output_dir=out,
        service_area_method="census_layer",
        boundary_tolerance_ft=100.0,
        route_method="revenue_miles",
        stop_method="containing_area",
    )
    routes = result["routes"].set_index("route_id")
    assert routes.loc["A", "classification"] == mod.CLASS_MINORITY
    assert routes.loc["B", "classification"] == mod.CLASS_NON_MINORITY
    assert routes.loc["D", "classification"] == mod.CLASS_MINORITY  # exactly half
    assert routes.loc["E", "classification"] == mod.CLASS_NON_MINORITY
    assert routes.loc["F", "classification"] == mod.CLASS_NON_MINORITY  # 1 of 4 trips
    assert routes.loc["F", "share_minority_miles"] == pytest.approx(0.25, abs=0.01)
    assert routes.loc["E", "share_miles_outside_census"] == pytest.approx(0.4, abs=0.01)
    assert "outside the Census layer" in routes.loc["E", "note"]
    assert routes["service_area_share_minority"].iloc[0] == pytest.approx(LAYER_SHARE, abs=1e-4)

    stops = result["stops"]
    assert set(stops["classification"]) <= {
        mod.CLASS_MINORITY_AREA,
        mod.CLASS_NON_MINORITY_AREA,
        mod.CLASS_UNCLASSIFIED,
    }
    east = stops[stops["share_circle_outside_census"] == 1.0]
    assert (east["classification"] == mod.CLASS_UNCLASSIFIED).all()

    for name in (mod.ROUTES_FILENAME, mod.STOPS_FILENAME, mod.AREAS_FILENAME):
        assert (out / name).is_file()
    log_text = (out / mod.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert mod.CONFIG_BEGIN_MARKER in log_text and "Minority routes:" in log_text
    gpkg = out / str(mod.GEOPACKAGE_FILENAME)
    areas_layer = gpd.read_file(gpkg, layer="areas")
    assert len(areas_layer) == 4  # four block groups, dissolved from eight blocks
    assert len(gpd.read_file(gpkg, layer="routes")) == 5


def test_run_writes_keys_flags_and_basis(tmp_path: Path) -> None:
    out = tmp_path / "out"
    blocks_path = _write_blocks(tmp_path)
    result = mod.run(
        gtfs_path=_write_gtfs(tmp_path / "gtfs"),
        census_blocks_path=blocks_path,
        output_dir=out,
        service_area_method="census_layer",
        census_vintage="2020 Census DHC P9",
        service_ids=["wk"],
    )
    routes, stops, areas = result["routes"], result["stops"], result["areas"]
    basis = {
        "geography_level": "block_group",
        "service_area_method": "census_layer",
        "service_ids": "wk",
        "census_vintage": "2020 Census DHC P9",
        "census_source": "blocks_plus_data.shp",
        "census_fingerprint": mod.file_fingerprint(blocks_path),
    }
    for table in (routes, stops, areas):
        for col, value in basis.items():
            assert (table[col] == value).all(), col
        assert table["service_area_share_minority"].eq(round(LAYER_SHARE, 4)).all()

    # GTFS keys: route_short_name instead of a generic label, and stop_code kept as text.
    assert "route" not in routes.columns
    assert routes.columns[:2].tolist() == ["route_id", "route_short_name"]
    assert stops.columns[:3].tolist() == ["stop_id", "stop_code", "stop_name"]
    assert stops["stop_code"].str.startswith("0").all()
    assert routes["route_minority_mile_share"].eq(round(1 / 3, 4)).all()

    # Flags follow the text classification; unclassified rows are blank.
    by_route = routes.set_index("route_id")
    assert by_route.loc["A", "is_minority_route"] == True  # noqa: E712
    assert by_route.loc["B", "is_minority_route"] == False  # noqa: E712
    classified = stops["classification"] != mod.CLASS_UNCLASSIFIED
    assert stops["is_minority_area_stop"].isna().eq(~classified).all()
    assert (
        stops.loc[classified, "is_minority_area_stop"]
        .astype(bool)
        .eq(stops.loc[classified, "classification"] == mod.CLASS_MINORITY_AREA)
        .all()
    )
    assert (
        areas["is_predominantly_minority"].eq(areas["classification"] == mod.CLASS_MINORITY).all()
    )

    # Serving routes pair up position by position (routes A and F both start at s1).
    shared = stops.set_index("stop_id").loc["s1"]
    assert shared["route_ids"] == "A; F"
    assert shared["route_short_names"] == "A; F"
    assert shared["n_routes"] == 2

    # The CSV keeps codes as written and leaves unclassified flags blank.
    csv = pd.read_csv(out / mod.STOPS_FILENAME, dtype={"stop_code": str})
    assert csv["stop_code"].str.startswith("0").all()
    assert csv["is_minority_area_stop"].isna().eq(~classified.to_numpy()).all()
    assert "Census fingerprint:" in (out / mod.RUN_LOG_FILENAME).read_text(encoding="utf-8")


def test_run_boundary_stops_survive_coordinate_rounding(tmp_path: Path) -> None:
    """Stops on x=2000 come back from GTFS lat/lon a hair off the line; still minority."""
    stops = mod.run(
        gtfs_path=_write_gtfs(tmp_path / "gtfs"),
        census_blocks_path=_write_blocks(tmp_path),
        output_dir=tmp_path / "out",
    )["stops"]
    on_line = stops[stops["share_minority_circle"].round(3) == 0.5]
    assert len(on_line) >= 3  # route A's middle stop and route D's three stops
    assert (on_line["classification"] == mod.CLASS_MINORITY_AREA).all()
    assert on_line["near_boundary"].all()
    # Circles that only touch a boundary (100 ft away) are not flagged.
    whole = stops[stops["share_minority_circle"].round(3).isin([0.0, 1.0])]
    assert not whole["near_boundary"].any()


def test_run_stop_catchment_method(tmp_path: Path) -> None:
    result = mod.run(
        gtfs_path=_write_gtfs(tmp_path / "gtfs"),
        census_blocks_path=_write_blocks(tmp_path),
        output_dir=tmp_path / "out",
        service_area_method="stop_buffer",
        route_method="stop_catchment",
        stop_method="stop_catchment",
        buffer_miles=0.05,  # 264 ft
    )
    routes = result["routes"].set_index("route_id")
    assert routes["route_method"].eq("stop_catchment").all()
    share = routes["share_minority_catchment"]
    threshold = routes["service_area_share_minority"].iloc[0]
    expected = np.where(share > threshold, mod.CLASS_MINORITY, mod.CLASS_NON_MINORITY)
    assert routes["classification"].tolist() == expected.tolist()
    stops = result["stops"]
    assert stops["stop_method"].eq("stop_catchment").all()
    stop_share = stops["share_minority_catchment"]
    no_residents = stops["catchment_pop"] <= 0  # stops east of the layer
    assert no_residents.any() and not no_residents.all()
    expected_stops = np.select(
        [no_residents, stop_share > threshold],
        [mod.CLASS_UNCLASSIFIED, mod.CLASS_MINORITY_AREA],
        mod.CLASS_NON_MINORITY_AREA,
    )
    assert stops["classification"].tolist() == expected_stops.tolist()
    flags = stops["is_minority_area_stop"]
    assert flags.isna().eq(no_residents).all()
    assert flags[~no_residents].astype(bool).eq(stop_share[~no_residents] > threshold).all()


def test_main_returns_0_and_2(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    gtfs = _write_gtfs(tmp_path / "gtfs")
    blocks = _write_blocks(tmp_path)
    base = ["--gtfs-path", str(gtfs), "--census-blocks-path", str(blocks)]
    ok = mod.main([*base, "--output-dir", str(tmp_path / "ok")])
    assert ok == 0
    with caplog.at_level(logging.ERROR):
        bad = mod.main(
            [*base, "--output-dir", str(tmp_path / "bad"), "--route-minority-mile-share", "0"]
        )
    assert bad == 2
    assert "ROUTE_MINORITY_MILE_SHARE" in caplog.text
    assert not (tmp_path / "bad").exists()


def test_main_unknown_service_id_returns_2(tmp_path: Path) -> None:
    code = mod.main(
        [
            "--gtfs-path",
            str(_write_gtfs(tmp_path / "gtfs")),
            "--census-blocks-path",
            str(_write_blocks(tmp_path)),
            "--output-dir",
            str(tmp_path / "out"),
            "--service-ids",
            "saturday",
        ]
    )
    assert code == 2


def test_main_placeholders_return_2() -> None:
    assert mod.main([]) == 2


def test_stop_buffer_miles_takes_largest_route_type_distance() -> None:
    routes = pd.DataFrame({"route_id": ["bus", "rail"], "route_type": [3, 1]})
    route_stops = pd.DataFrame({"route_id": ["bus", "bus", "rail"], "stop_id": ["s1", "s2", "s2"]})
    route_miles, stop_miles = mod.stop_buffer_miles(route_stops, routes, 0.25, {1: 0.5})
    assert route_miles.to_dict() == {"bus": 0.25, "rail": 0.5}
    assert stop_miles.to_dict() == {"s1": 0.25, "s2": 0.5}


def test_run_polygon_service_area(tmp_path: Path) -> None:
    # The west half of the grid holds 400 residents, 280 minority (70%), so only the
    # 80% block group exceeds it; the 60% block group no longer does.
    polygon = tmp_path / "service_area.gpkg"
    gpd.GeoDataFrame(geometry=[box(X0, Y0, X0 + 2000, Y0 + 2000)], crs=CRS_FT).to_file(polygon)
    result = mod.run(
        gtfs_path=_write_gtfs(tmp_path / "gtfs"),
        census_blocks_path=_write_blocks(tmp_path),
        output_dir=tmp_path / "out",
        service_area_method="polygon",
        service_area_path=polygon,
    )
    areas = result["areas"].set_index("area_id")
    assert result["routes"]["service_area_share_minority"].iloc[0] == pytest.approx(0.7)
    assert areas.loc["110010001001", "classification"] == mod.CLASS_MINORITY
    assert areas.loc["110010001002", "classification"] == mod.CLASS_NON_MINORITY
    assert areas.loc["110010002001", "pop_in_service_area"] == 0


def _acs_folder(folder: Path, year: int = 2023) -> Path:
    """Two equally populated block groups in one tract plus an unselected county."""
    folder.mkdir()
    groups = _blocks_frame()[["GEOID20", "geometry"]].copy()
    groups["GEOID"] = groups["GEOID20"].str[:12]
    groups = groups[["GEOID", "geometry"]].dissolve(by="GEOID", as_index=False)
    groups["GEOID"] = ["010010001001", "010010001002", "010030001001", "010030001002"]
    groups.to_file(folder / f"tl_{year}_01_bg.shp", index=False)
    table = folder / f"ACSDT5Y{year}.B03002-Data.csv"
    table.write_text(
        "GEO_ID,NAME,B03002_001E,B03002_003E,B03002_003M\n"
        "Geography,Geographic Area Name,Estimate!!Total:,Estimate!!White alone,MOE\n"
        "1500000US010010001002,Second,100,80,3\n"
        "1500000US010010001001,First,100,20,4\n",
        encoding="utf-8-sig",
    )
    return table


@pytest.mark.parametrize("zipped", [True, False])
def test_default_acs_preserves_block_groups(tmp_path: Path, zipped: bool) -> None:
    """Use Census ZIPs or extracted files without the general-purpose tract join."""
    folder = tmp_path / "acs"
    table = _acs_folder(folder)
    if zipped:
        with zipfile.ZipFile(folder / "ACSDT5Y2023.B03002_20261231.zip", "w") as z:
            z.write(table, table.name)
            z.writestr("ACSDT5Y2023.B03002-Column-Metadata.csv", "Ignore this")
        table.unlink()
        parts = list(folder.glob("tl_2023_01_bg.*"))
        with zipfile.ZipFile(folder / "tl_2023_01_bg.zip", "w") as z:
            for part in parts:
                z.write(part, part.name)
                part.unlink()
    out = tmp_path / "result"
    assert (
        mod.main(
            [
                "--gtfs-path",
                str(_write_gtfs(tmp_path / "gtfs")),
                "--census-blocks-path",
                str(folder),
                "--output-dir",
                str(out),
            ]
        )
        == 0
    )
    areas = pd.read_csv(out / mod.AREAS_FILENAME, dtype={"area_id": str}).set_index("area_id")
    assert areas["share_minority"].to_dict() == {"010010001001": 0.8, "010010001002": 0.2}
    for filename in (mod.AREAS_FILENAME, mod.ROUTES_FILENAME, mod.STOPS_FILENAME):
        rows = pd.read_csv(out / filename)
        assert rows["geography_level"].eq("block_group").all()
        assert rows["census_vintage"].eq("ACS 2019-2023 5-year B03002").all()
        assert rows["census_source"].str.contains("tl_2023_01_bg").all()
        assert rows["census_fingerprint"].eq(areas["census_fingerprint"].iloc[0]).all()
    assert "ACS 2019-2023" in (out / mod.RUN_LOG_FILENAME).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("1500000US010010001002", "1400000US01001000100", "block groups"),
        ("010010001002", "010010001001", "Duplicate"),
        ("010010001002", "010010001003", "No TIGER polygon"),
        (",80,", ",101,", "invalid B03002"),
        (",80,", ",-666666666,", "invalid B03002"),
        (",80,", ",,", "invalid B03002"),
    ],
)
def test_invalid_acs_inputs(tmp_path: Path, old: str, new: str, message: str) -> None:
    table = _acs_folder(tmp_path / "acs")
    table.write_text(table.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    with pytest.raises(mod.ConfigurationError, match=message):
        mod.read_acs_block_groups(table.parent, 2023)


def test_acs_vintage_and_resolution_checks(tmp_path: Path) -> None:
    table = _acs_folder(tmp_path / "acs", year=2022)
    gtfs = _write_gtfs(tmp_path / "gtfs")
    out = tmp_path / "out"
    with pytest.raises(mod.ConfigurationError, match="ACSDT5Y2023"):
        mod.run(gtfs, table.parent, out)
    with pytest.raises(mod.ConfigurationError, match="block-level"):
        mod.run(gtfs, table.parent, out, geography_level="block", acs_end_year=2022)
    assert not out.exists()
    result = mod.run(gtfs, table.parent, out, acs_end_year=2022, geography_level="tract")
    assert result["areas"]["share_minority"].tolist() == [0.5]
    assert result["areas"]["census_vintage"].tolist() == ["ACS 2018-2022 5-year B03002"]
    table.rename(table.parent / "ACSDT5Y2023.B03002-Data.csv")
    with pytest.raises(mod.ConfigurationError, match="2023 TIGER"):
        mod.read_acs_block_groups(table.parent, 2023)
