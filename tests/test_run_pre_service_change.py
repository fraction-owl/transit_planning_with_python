"""Exercise both GTFS tools through the pre-check command."""

import csv
import json
import re
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from run_planning_tools import templates
from run_pre_service_change import (
    Unavailable,
    fiscal_year,
    main,
    operating_day,
    operating_settings,
    weekday_service,
)

RUNNER = Path(__file__).resolve().parents[1] / "run_pre_service_change.py"


def feed(path: Path, stops: str, trips: str, calls: str, routes: str = "R,1,Main,3") -> Path:
    """Make a fixed schedule with Wednesday and Sunday service."""
    path.mkdir()
    tables = {
        "routes": f"route_id,route_short_name,route_long_name,route_type\n{routes}",
        "trips": f"route_id,service_id,trip_id,direction_id\n{trips}",
        "stops": f"stop_id,stop_code,stop_name,stop_lat,stop_lon\n{stops}",
        "stop_times": "trip_id,arrival_time,departure_time,stop_id,stop_sequence,"
        f"pickup_type,drop_off_type\n{calls}",
        "calendar_dates": "service_id,date,exception_type\nW,20260107,1\nS,20260111,1",
    }
    for table, data in tables.items():
        (path / f"{table}.txt").write_text(data, encoding="utf-8")
    return path


def simple(path: Path, last: str, lat: str = "38.1") -> Path:
    return feed(
        path,
        f"01,001,A,38,-77\n{last},00{last},B,{lat},-77",
        "R,W,T,0",
        f"T,08:00:00,08:00:00,01,1,,\nT,08:10:00,08:10:00,{last},2,,",
    )


@pytest.mark.parametrize(
    ("section", "line", "problem"),
    [
        ("agency_settings", "fiscal_year_start_month = 0", "fiscal_year_start_month"),
        ("agency_settings", "fiscal_year_start_month = 13", "fiscal_year_start_month"),
        ("service_standards", "min_interline_minutes = -5", "min_interline_minutes"),
        ("agency_settings", "layover_in_revenue_hours = yes", "layover_in_revenue_hours"),
        ("service_standards", "min_layover_minutes = nan", "min_layover_minutes"),
        ("service_standards", "recovery_basis = span", "recovery_basis"),
        ("service_standards", "min_recovery_pct = 20\nmax_recovery_pct = 10", "min_recovery"),
        ("service_standards", "min_recovery_pct = 1\nmin_recovery_pct = 1", "duplicate"),
    ],
)
def test_invalid_operating_settings(tmp_path: Path, section: str, line: str, problem: str) -> None:
    templates(tmp_path)
    with (tmp_path / f"{section}.txt").open("a") as f:
        f.write(line + "\n")
    with pytest.raises(ValueError, match=problem):
        operating_settings(tmp_path)


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "nan"])
def test_validate_daily_minimum(tmp_path: Path, value: str) -> None:
    templates(tmp_path)
    rules = tmp_path / "service_standards.txt"
    rules.write_text(rules.read_text().replace("min_daily_trips =", f"min_daily_trips = {value}"))
    with pytest.raises(ValueError, match="positive integer"):
        operating_settings(tmp_path)


def test_optional_rules_and_fiscal_year_rollover(tmp_path: Path) -> None:
    templates(tmp_path)
    cfg = operating_settings(tmp_path)
    assert cfg["min_daily_trips"] == cfg["fiscal_year_start_month"] == ""
    rules = tmp_path / "service_standards.txt"
    rules.write_text(rules.read_text().replace("min_daily_trips =", ""))
    assert operating_settings(tmp_path)["min_daily_trips"] == ""
    assert fiscal_year(date(2026, 6, 30), 7) == 2026
    assert fiscal_year(date(2026, 7, 1), 7) == 2027
    assert fiscal_year(date(2026, 12, 31), 1) == 2026


def test_turn_checks_are_optional(tmp_path: Path) -> None:
    templates(tmp_path)
    cfg = operating_settings(tmp_path)
    routes = {"excluded": [], "operating": []}
    trips = pd.DataFrame(
        [
            ("A", "X", "1", 0, 1200, "a", "b"),
            ("A", "Y", "2", 1500, 2100, "b", "a"),
            ("A", "Z", "2", 2220, 2640, "a", "b"),
            ("A", "U", "2", 2700, 3000, "c", "d"),
            ("B", "V", "2", 3000, 3600, "d", "e"),
        ],
        columns=pd.Index("block_id trip_id route_id start end first_stop last_stop".split()),
    ).assign(category="revenue")
    counts, turns = operating_day(trips, {}, routes, cfg)
    assert counts["pvr"] == 1
    assert {"spares", "estimated_fleet"}.isdisjoint(counts)
    assert counts["vehicle_revenue_hours"] == pytest.approx((3120 + 420) / 3600)
    assert counts["unresolved_gap_hours"] == pytest.approx(1 / 60)
    assert turns[0]["layover_minutes"] == 5 and turns[0]["recovery_pct"] == 25
    assert not any(turns[0][k] for k in ("minutes_check", "recovery_check", "target_check"))
    cfg.update(
        recovery_basis="cycle_time",
        min_layover_minutes="5",
        min_interline_minutes="3",
        min_recovery_pct="17",
        max_recovery_pct="20",
        target_recovery_pct="18",
        layover_in_revenue_hours="false",
    )
    counts, turns = operating_day(trips, {}, routes, cfg)
    assert counts["vehicle_revenue_hours"] == pytest.approx(3120 / 3600)
    assert turns[0]["recovery_pct"] == 20 and turns[0]["recovery_check"] == "within"
    assert turns[0]["minutes_check"] == turns[0]["target_check"] == "met"
    assert turns[1]["minutes_check"] == turns[1]["recovery_check"] == "below"
    assert turns[2]["layover_minutes"] is None and turns[2]["recovery_check"] == ""
    with pytest.raises(Unavailable, match="discarded trip"):
        operating_day(trips, {}, {"excluded": ["1"], "operating": []}, cfg)
    with pytest.raises(ValueError, match="shared operating"):
        operating_day(trips, {}, {"excluded": ["1"], "operating": ["1"]}, cfg)
    trips.loc[1, "start"] = 1199
    with pytest.raises(Unavailable, match="Overlapping"):
        operating_day(trips, {}, routes, cfg)


def test_profile_separates_passengers_and_operating_work(tmp_path: Path) -> None:
    folder = tmp_path / "settings"
    templates(folder)
    (folder / "non_revenue_routes.txt").write_text("Test\nStandby\n")
    (folder / "operating_non_revenue_routes.txt").write_text("Standby\n")
    with (folder / "agency_settings.txt").open("a") as f:
        f.write("spare_ratio_pct = 20\nfiscal_year_start_month = 7\n")
        f.write("major_service_change_pct = 25\ndisparate_impact_pct_points = 10\n")
    before = simple(tmp_path / "before", "02")
    after = simple(tmp_path / "after", "02")
    for path in (before, after):
        (path / "trips.txt").write_text(
            "route_id,service_id,trip_id,direction_id,block_id\nR,W,T,0,01\nR,W,U,1,01"
        )
        with (path / "stop_times.txt").open("a") as f:
            f.write("\nU,08:11:00,08:11:00,02,1,,\nU,08:21:00,08:21:00,01,2,,")
    for route in ("Test", "Standby"):
        with (after / "routes.txt").open("a") as f:
            f.write(f"\n{route},{route},Internal,3")
        with (after / "trips.txt").open("a") as f:
            f.write(f"\n{route},W,{route},0,{route}")
        with (after / "stop_times.txt").open("a") as f:
            f.write(f"\n{route},08:00:00,08:00:00,01,1,,\n{route},09:00:00,09:00:00,02,2,,")
    # Sunday needs one vehicle. Wednesday still sets the proposed peak.
    with (after / "trips.txt").open("a") as f:
        f.write("\nR,S,V,0,02")
    with (after / "stop_times.txt").open("a") as f:
        f.write("\nV,08:00:00,08:00:00,01,1,,\nV,08:10:00,08:10:00,02,2,,")
    out = tmp_path / "out"
    args = [
        "--before",
        str(before),
        "--after",
        str(after),
        "--out",
        str(out),
        "--settings-dir",
        str(folder),
    ]
    assert main(args) == 0
    assert not read_impacts(out, "stop_code")
    review = (out / "review.md").read_text()
    assert "Major service change: ≥ 25%" in review
    assert "Disparate impact: ≥ 10 percentage points" in review
    assert "Disproportionate burden:" not in review
    assert "Eliminated 0 · Added 0" in review
    assert "After maximum PVR across screened dates is 2." in review
    assert "## Fleet sizing" not in review and "estimated fleet" not in review
    assert not (out / "fleet_sizing.csv").exists()
    days = pd.read_csv(out / "operating_days.csv")
    assert days["fiscal_year"].tolist() == [2026, 2026, 2026]
    assert days["pvr"].tolist() == [1, 2, 1]
    assert {"spares", "estimated_fleet", "spare_ratio_pct"}.isdisjoint(days.columns)
    assert not (out / "daily_trips.csv").exists()
    assert days["operating_non_revenue_hours"].tolist() == [0, 1, 0]
    assert days["scheduled_trip_hours"].tolist() == pytest.approx([1 / 3, 4 / 3, 1 / 6])
    assert pd.read_csv(out / "layovers.csv")["layover_minutes"].tolist() == [1, 1]
    log = (out / "operating_days_runlog.txt").read_text()
    assert "spare_ratio_pct" not in log and "Standby" in log
    assert "Standby" in (after / "trips.txt").read_text()


def test_unblocked_feed_keeps_passenger_results(tmp_path: Path) -> None:
    folder = tmp_path / "settings"
    templates(folder)
    before, after = simple(tmp_path / "before", "02"), simple(tmp_path / "after", "03")
    out = tmp_path / "out"
    assert (
        main(
            [
                "--before",
                str(before),
                "--after",
                str(after),
                "--out",
                str(out),
                "--settings-dir",
                str(folder),
                "--primary-stop-key",
                "stop_id",
            ]
        )
        == 0
    )
    assert read_impacts(out)["02"]["service"] == "lost"
    days = pd.read_csv(out / "operating_days.csv")
    assert days["skipped_reason"].eq("Missing block IDs.").all()
    assert "pvr" not in days and not (out / "layovers.csv").exists()
    assert "Skipped before services" in (out / "review.md").read_text()


def read_impacts(output: Path, key: str = "stop_id") -> dict:
    with (output / "stop_impacts.csv").open(encoding="utf-8-sig", newline="") as handle:
        return {r[key]: r for r in csv.DictReader(handle)}


def test_inventory_change(tmp_path: Path) -> None:
    simple(tmp_path / "current", "02")
    simple(tmp_path / "proposal", "03")
    command = [
        sys.executable,
        str(RUNNER),
        "--before",
        "current",
        "--after",
        "proposal",
        "--out",
        "review",
    ]
    subprocess.run(command, cwd=tmp_path, check=True)
    output = tmp_path / "review"
    review = (output / "review.md").read_text(encoding="utf-8")
    assert "Removed 1" in review and "Added 1" in review.split("## Routes")[0]
    assert "GIS skipped" in review
    links = re.findall(r"\]\(([^)]+)\)", review)
    assert {Path(link).name for link in links} == {
        "stops_comparison.xlsx",
        "routes_comparison.xlsx",
        "stop_impacts.csv",
    }
    assert all((output / link).is_file() for link in links)
    impacts = read_impacts(output)
    assert {k: r["service"] for k, r in impacts.items()} == {"02": "lost", "03": "gained"}
    assert impacts["02"]["trip_delta"] == "-1"
    assert (output / "stop_impacts_runlog.txt").is_file()
    assert subprocess.run(command, cwd=tmp_path, check=False).returncode == 2
    assert (output / "review.md").read_text(encoding="utf-8") == review


def test_retained_stops_and_rekeys(tmp_path: Path) -> None:
    stops = (
        "a,001,First,38,-77\nb,002,Second,38.01,-77\nc,003,Third,38.02,-77\nd,004,Fourth,38.03,-77"
    )
    calls = "T,08:00:00,08:00:00,a,1,,\nT,08:05:00,08:05:00,b,2,,\nT,08:10:00,08:10:00,c,3,,"
    before = feed(
        tmp_path / "before",
        stops,
        "R,W,T,0\nB,W,V,0\nB,W,X,1\nR,S,H,0",
        calls + "\nT,08:20:00,08:20:00,a,4,,"
        "\nV,09:00:00,09:00:00,b,1,,\nV,09:05:00,09:05:00,d,2,,"
        "\nX,10:00:00,10:00:00,c,1,,\nX,10:05:00,10:05:00,d,2,,"
        "\nH,11:00:00,11:00:00,a,1,,\nH,11:05:00,11:05:00,b,2,,",
        "R,1,Main,3\nB,2,Other,3",
    )
    after = feed(
        tmp_path / "after",
        stops.replace("b,002", "new,002"),
        "RR,W,T,0\nC,W,Y,0",
        calls.replace(",b,", ",new,")
        + "\nY,12:00:00,12:00:00,new,1,,\nY,12:05:00,12:05:00,d,2,1,1",
        "RR,1,Main,3\nC,3,New,3",
    )
    proposal = tmp_path / "proposed.zip"
    with zipfile.ZipFile(proposal, "w") as archive:
        for file in after.iterdir():
            archive.write(file, "feed/" + file.name)
    out = tmp_path / "out"
    assert (
        main(
            [
                "--before",
                str(before),
                "--after",
                str(proposal),
                "--out",
                str(out),
                "--primary-stop-key",
                "stop_code",
            ]
        )
        == 0
    )
    impact = read_impacts(out, "stop_code")
    # Loop, inactive trip and matched route rekey must not flag the unchanged control.
    assert "001" not in impact
    assert impact["002"]["service"] == "redistributed"
    assert impact["002"]["stop_id_after"] == "new"
    assert impact["002"]["trip_delta"] == "0"
    assert impact["002"]["routes_lost"] == "B"
    assert impact["002"]["routes_gained"] == "C"
    assert json.loads(impact["002"]["trips_by_route_after"]) == {"RR": 1, "C": 1}
    assert impact["003"]["service"] == "reduced"
    assert impact["004"]["service"] == "lost"
    assert impact["004"]["inventory"] == "unchanged"
    assert impact["004"]["trips_after"] == "0"


def test_missing_weekday_and_frequency_templates(tmp_path: Path) -> None:
    current = simple(tmp_path / "current", "02")
    with pytest.raises(Unavailable, match="no active Friday trips"):
        weekday_service(current, "friday")
    (current / "frequencies.txt").write_text(
        "trip_id,start_time,end_time,headway_secs\nT,08:00:00,09:00:00,600", encoding="utf-8"
    )
    output = tmp_path / "out"
    assert main(["--before", str(current), "--after", str(current), "--out", str(output)]) == 0
    report = (output / "review.md").read_text(encoding="utf-8")
    assert "Skipped weekday stop impacts" in report and "frequencies.txt" in report
    assert "Major schedule changes unavailable" in report
    assert not (output / "stop_impacts.csv").exists()


def test_buffer_overlap_and_shapefiles(tmp_path: Path) -> None:
    gpd = pytest.importorskip("geopandas")
    pytest.importorskip("matplotlib")
    # Removing a stop co-located with 01 cannot remove any coverage.
    before = simple(tmp_path / "before", "02", lat="38")
    after = simple(tmp_path / "after", "03")
    out = tmp_path / "out"
    assert (
        main(
            [
                "--before",
                str(before),
                "--after",
                str(after),
                "--out",
                str(out),
                "--buffer-miles",
                "0.25",
            ]
        )
        == 0
    )
    zones = gpd.read_file(out / "gis/coverage.shp")
    assert zones.crs.is_projected
    assert sorted(zones["coverage"]) == ["Gained", "Retained"]
    assert all(area == pytest.approx(0.196, abs=0.001) for area in zones["sq_miles"])
    points = gpd.read_file(out / "gis/stops.shp")
    assert set(zip(points["stop_key"], points["feed"])) == {("02", "before"), ("03", "after")}
    assert (out / "gis/map.png").read_bytes().startswith(b"\x89PNG")
    assert all(
        (out / link).is_file()
        for link in re.findall(r"\]\(([^)]+)\)", (out / "review.md").read_text(encoding="utf-8"))
    )


def test_invalid_and_unsafe_inputs(tmp_path: Path) -> None:
    before = simple(tmp_path / "before", "02")
    out = tmp_path / "out"
    args = ["--before", str(before), "--after", str(tmp_path / "missing"), "--out"]
    assert main(args + [str(before / "review")]) == 2
    assert not (before / "review").exists()
    assert main(args + [str(out), "--buffer-miles", "nan"]) == 2
    assert main(args + [str(out)]) == 1
    assert not (out / "review.md").exists()


def test_missing_calls_do_not_look_like_cuts(tmp_path: Path) -> None:
    current = simple(tmp_path / "current", "02")
    with (current / "trips.txt").open("a", encoding="utf-8") as handle:
        handle.write("\nR,W,missing,0")
    with pytest.raises(Unavailable, match="1 active trips without stop times"):
        weekday_service(current, "wednesday")


def test_unusable_coordinates_preserve_service_results(tmp_path: Path) -> None:
    pytest.importorskip("geopandas")
    pytest.importorskip("matplotlib")
    before = simple(tmp_path / "before", "02", lat="bad")
    after = simple(tmp_path / "after", "03")
    out = tmp_path / "out"
    assert (
        main(
            [
                "--before",
                str(before),
                "--after",
                str(after),
                "--out",
                str(out),
                "--buffer-miles",
                "0.25",
            ]
        )
        == 0
    )
    assert "GIS skipped" in (out / "review.md").read_text(encoding="utf-8")
    assert not (out / "gis").exists()
    assert read_impacts(out)["02"]["service"] == "lost"


def test_network_estimates_use_original_areas_and_unrounded_counts() -> None:
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    from run_pre_service_change import compare_totals, count_fields
    from scripts.service_coverage import gtfs_service_demographics_gpd as coverage

    blocks = gpd.GeoDataFrame(
        {
            "POP_TOT": [101, 50],
            "MINOR_CNT": [80, 10],
            "HH_TOT": [40, 20],
            "sub_10k": [3, 1],
            "10k_15k": [2, 1],
            "HH_LOWINC": [25, 12],
            "EMP_TOT": [0, 12],
            "area_ac_og": [1, 1],
        },
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)],
        crs=32618,
    )
    areas = [
        gpd.GeoDataFrame(geometry=[box(0, 0, 5, 10)], crs=32618),
        gpd.GeoDataFrame(geometry=[box(10, 0, 20, 10)], crs=32618),
    ]

    def compare(cutoff: int) -> tuple[pd.DataFrame, list[str]]:
        fields = count_fields(blocks, cutoff)
        requested = [col for group in fields.values() for col in group if col in blocks]
        # Fix the service areas so each expected fraction can be checked by hand.
        with patch.object(coverage, "build_service_area_polygon", side_effect=areas):
            results = {
                side: coverage.analyze_network(
                    gpd.GeoDataFrame(geometry=[], crs=32618), blocks, requested, allow_partial=True
                )
                for side in ("before", "after")
            }
        return compare_totals(blocks, results, fields)

    result, notes = compare(15000)
    totals = result.set_index("metric")
    assert not notes
    assert totals.loc["population", "before"] == pytest.approx(50.5)
    assert totals.loc["population", "net_change"] == pytest.approx(-0.5)
    assert totals.loc["population", "percent_change"] == pytest.approx(-50 / 50.5)
    assert totals.loc["minority_population", "net_change"] == pytest.approx(-30)
    assert totals.loc["households", "net_change"] == 0
    assert totals.loc["low_income_households", "before"] == pytest.approx(2.5)
    assert totals.loc["jobs", "net_change"] == 12
    assert pd.isna(totals.loc["jobs", "percent_change"])
    assert "Zero baseline" in str(totals.loc["jobs", "note"])

    blocks.loc[0, "MINOR_CNT"] = 150
    blocks["hh_source"] = ["H9", "HOUSING20"]
    blocks.loc[1, "EMP_TOT"] = -3
    result, notes = compare(20000)
    totals = result.set_index("metric")
    # The command-line mode still stops on invalid counts by default.
    with patch.object(coverage, "build_service_area_polygon", return_value=areas[1]):
        with pytest.raises(coverage.AllocationInputError, match="negative"):
            coverage.analyze_network(gpd.GeoDataFrame(geometry=[], crs=32618), blocks, ["EMP_TOT"])
    assert "15k_20k" in str(totals.loc["low_income_households", "note"])
    assert "H9" in str(totals.loc["households", "note"])
    assert "exceed" in str(totals.loc["minority_population", "note"])
    assert pd.isna(totals.loc["jobs", "after"])
    assert totals.loc["population", "after"] == 50


@pytest.mark.parametrize("minimum", ["", "1", "2"])
def test_systemwide_census_and_title_vi_comparison(tmp_path: Path, minimum: str) -> None:
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    from scripts.service_coverage import gtfs_service_demographics_gpd as coverage

    folder = tmp_path / "profile"
    templates(folder)
    source = tmp_path / "joined.gpkg"
    gpd.GeoDataFrame(
        {
            "GEOID20": ["110010001001001", "110010002001001"],
            "total_pop": [100, 100],
            "minority": [80, 10],
            "total_hh": [40, 40],
            "sub_10k": [2, 3],
            "10k_15k": [1, 1],
            "low_income": [30, 32],
            "tot_empl": [100, 60],
        },
        geometry=[box(-77.1, 37.95, -77.0, 38.05), box(-77.0, 37.95, -76.9, 38.05)],
        crs=4326,
    ).to_file(source)
    paths = folder / "input_paths.txt"
    paths.write_text(paths.read_text().replace("demographics = ", "demographics = ../joined.gpkg"))
    with (folder / "agency_settings.txt").open("a") as f:
        f.write("low_income_cutoff = 15000\n")
    (folder / "non_revenue_routes.txt").write_text("T\n")
    stops = (
        "A,001,West,38,-77.03\nB,002,East,38,-76.97\nC,003,Weekend,38,-77.05\n"
        "D,004,Pass only,38,-76.94\nE,005,Same location,38,-77.03\nF,006,Test,38,-77.08"
    )
    trips = "R,W,t,0\nT,W,z,0"
    calls = (
        "t,08:00:00,08:00:00,A,1,,\nt,08:01:00,08:01:00,E,2,,\n"
        "t,08:05:00,08:05:00,B,3,,\nt,08:06:00,08:06:00,D,4,1,1\n"
        "z,09:00:00,09:00:00,F,1,,\nz,09:20:00,09:20:00,B,2,,"
    )
    routes = "R,1,Main,3\nT,9,Test,3"
    before = feed(tmp_path / "before", stops, trips, calls, routes)
    after = feed(
        tmp_path / "after",
        stops,
        trips + "\nX,S,s,1",
        calls + "\ns,11:00:00,11:00:00,A,1,,\ns,11:10:00,11:10:00,C,2,,",
        routes + "\nX,2,Sunday,3",
    )
    out = tmp_path / "review"
    rules = folder / "service_standards.txt"
    rules.write_text(rules.read_text().replace("min_daily_trips =", f"min_daily_trips = {minimum}"))
    with patch.object(coverage, "analyze_network", wraps=coverage.analyze_network) as analyze:
        assert (
            main(
                [
                    "--before",
                    str(before),
                    "--after",
                    str(after),
                    "--out",
                    str(out),
                    "--settings-dir",
                    str(folder),
                ]
            )
            == 0
        )
    assert analyze.call_count == (4 if minimum else 2)
    assert [len(call.args[0]) for call in analyze.call_args_list[:2]] == [3, 4]
    daily = out / "daily_trips.csv"
    filtered = out / "demographics_min_daily_trips.csv"
    if minimum:
        checks = pd.read_csv(daily)
        assert checks["meets_after"].sum() == (3 if minimum == "1" else 0)
        assert not checks.loc[checks["stop_name"] == "Weekend", "meets_after"].any()
        subset = pd.read_csv(filtered).set_index("metric")
        assert subset.loc["population", "net_change"] == 0
        assert (subset.loc["population", "before"] == 0) == (minimum == "2")
    else:
        assert not daily.exists() and not filtered.exists()
    table = pd.read_csv(out / "demographics.csv").set_index("metric")
    assert len(table) == 5
    assert table.loc["population", "percent_change"] == pytest.approx(50, abs=0.2)
    assert table.loc["low_income_households", "source_fields"] == "sub_10k, 10k_15k"
    assert float(str(table.loc["low_income_households", "net_change"])) > 0
    # The only new service runs Sunday. D and F are not passenger stops.
    tags = pd.read_csv(out / "title_vi_stops.csv", dtype={"comparison_key": str}).set_index(
        "comparison_key"
    )
    assert set(tags.index) == {"001", "002", "003", "005"}
    assert tags.loc["003", "classification_after"] == "minority area"
    assert tags.loc["003", "impacted_minority"]
    assert not tags.loc["002", "impacted"]
    rt = pd.read_csv(out / "title_vi_routes.csv").set_index("route_id")
    assert set(rt.index) == {"R", "X"}
    assert rt.loc["X", "impacted_minority"]
    thresholds = [
        pd.read_csv(out / "title_vi" / side / "minority_routes.csv")[
            "service_area_share_minority"
        ].iloc[0]
        for side in ("before", "after")
    ]
    assert thresholds[0] == thresholds[1]
    assert "Households under $15,000" in (out / "review.md").read_text()
    assert "source_fingerprint" in (out / "demographics_runlog.txt").read_text()
    assert (out / "title_vi_routes_runlog.txt").exists()


def test_reject_partial_income_band() -> None:
    from run_pre_service_change import build_arg_parser

    with pytest.raises(SystemExit):
        build_arg_parser().parse_args(["--low-income-cutoff", "52000"])


def test_missing_p9_keeps_available_measures(tmp_path: Path) -> None:
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    from run_pre_service_change import build_arg_parser, demographic_review

    layer = tmp_path / "blocks.gpkg"
    gpd.GeoDataFrame(
        {"GEOID20": ["110010001001001"], "total_pop": [100], "low_income": [15]},
        geometry=[box(-77.2, 37.9, -76.8, 38.2)],
        crs=4326,
    ).to_file(layer)
    folder = tmp_path / "profile"
    templates(folder)
    (folder / "input_paths.txt").write_text("demographics = ../blocks.gpkg\n")
    args = build_arg_parser().parse_args([])
    args.before = simple(tmp_path / "old", "02")
    args.after = simple(tmp_path / "new", "02")
    args.settings_dir = folder
    args.settings = operating_settings(folder)
    args.out = tmp_path
    summary = demographic_review(args, args, tmp_path, tmp_path)
    assert "Skipped Title VI screening" in summary
    totals = pd.read_csv(tmp_path / "demographics.csv").set_index("metric")
    assert totals.loc["population", "percent_change"] == pytest.approx(0)
    assert totals.loc["low_income_households", "source_fields"] == "low_income"
    assert pd.isna(totals.loc["minority_population", "before"])
    assert pd.isna(totals.loc["jobs", "after"])
    assert not (tmp_path / "title_vi_routes.csv").exists()


def test_route_line_and_agency_comparisons(tmp_path: Path) -> None:
    """Shape-only reroutes are visible even when the scheduled stops stay the same."""
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import LineString

    before, after = simple(tmp_path / "old", "02"), simple(tmp_path / "new", "02")
    for folder, lon in [(before, "-77.0"), (after, "-77.03")]:
        (folder / "trips.txt").write_text(
            "route_id,service_id,trip_id,direction_id,shape_id,trip_headsign\nR,W,T,0,A,End"
        )
        (folder / "shapes.txt").write_text(
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            f"A,38,-77,1\nA,38.05,{lon},2\nA,38.10,-77,3"
        )
    reference = tmp_path / "routes.shp"
    gpd.GeoDataFrame(
        {"LINE": ["1"]}, geometry=[LineString([(-77, 38), (-77.03, 38.05), (-77, 38.1)])], crs=4326
    ).to_file(reference)
    out = tmp_path / "results"
    assert (
        main(
            [
                "--before",
                str(before),
                "--after",
                str(after),
                "--out",
                str(out),
                "--linear-diff",
                "--route-shapes",
                str(reference),
                "--shp-route-field",
                "LINE",
            ]
        )
        == 0
    )
    report = (out / "review.md").read_text(encoding="utf-8")
    assert "0 stops changed" in report
    assert "Realigned 1" in report
    assert "1 matched" in report
    assert not (out / "gis").exists()
    assert (out / "alignments/linear_segments_new.shp").exists()
    assert (out / "alignments/linear_network_eliminated.shp").exists()
    assert (out / "reference/gtfs_shp_route_comparison.csv").exists()
    assert all((out / link).is_file() for link in re.findall(r"\]\(([^)]+)\)", report))


def test_alignment_fallback_and_reference_failure_are_independent(tmp_path: Path) -> None:
    pytest.importorskip("geopandas")
    current = simple(tmp_path / "current", "02")
    with (current / "routes.txt").open("a") as routes:
        routes.write("\nU,9,No trips,3")
    out = tmp_path / "out"
    assert (
        main(
            [
                "--before",
                str(current),
                "--after",
                str(current),
                "--out",
                str(out),
                "--linear-diff",
                "--route-shapes",
                str(tmp_path / "absent.shp"),
            ]
        )
        == 0
    )
    report = (out / "review.md").read_text(encoding="utf-8")
    assert "straight lines between stops" in report
    assert "Missing geometry** · 9" in report
    stats = json.loads((out / "alignments/linear_diff_summary.json").read_text())
    assert stats["before_route_count"] == stats["after_route_count"] == stats["matched_count"] == 2
    assert "reference/console.log" in report
    assert "linear_segments_new.shp" not in report
    assert (out / "alignments/linear_segments_retained.shp").exists()
    assert (out / "stop_impacts.csv").exists()


def test_pre_service_acs_block_group_folder(tmp_path: Path) -> None:
    """Both feeds use the same native estimates and record the same source."""
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    from scripts.service_coverage import title_vi_minority_classifier_gpd as title

    profile = tmp_path / "settings"
    templates(profile)
    settings = operating_settings(profile)
    assert settings["title_vi_acs_end_year"] == str(title.ACS_END_YEAR) == "2023"
    assert settings["title_vi_geography"] == title.GEOGRAPHY_LEVEL == "block_group"
    data = tmp_path / "acs"
    data.mkdir()
    gpd.GeoDataFrame(
        {"GEOID": ["510590001001", "510590001002"]},
        geometry=[box(-77.2, 37.9, -76.8, 38.05), box(-77.2, 38.05, -76.8, 38.2)],
        crs=4326,
    ).to_file(data / "tl_2023_51_bg.shp", index=False)
    (data / "ACSDT5Y2023.B03002-Data.csv").write_text(
        "GEO_ID,B03002_001E,B03002_003E\n"
        "1500000US510590001001,100,20\n1500000US510590001002,100,80\n"
    )
    out = tmp_path / "review"
    with patch.object(title, "read_acs_block_groups", wraps=title.read_acs_block_groups) as read:
        assert (
            main(
                [
                    "--before",
                    str(simple(tmp_path / "before", "02")),
                    "--after",
                    str(simple(tmp_path / "after", "02")),
                    "--out",
                    str(out),
                    "--demographics",
                    str(data),
                    "--settings-dir",
                    str(profile),
                ]
            )
            == 0
        )
    read.assert_called_once_with(data, 2023)
    for side in ("before", "after"):
        areas = pd.read_csv(out / "title_vi" / side / "minority_areas.csv")
        assert areas["share_minority"].tolist() == [0.8, 0.2]
        assert areas["census_vintage"].eq("ACS 2019-2023 5-year B03002").all()
    assert "ACS 2019-2023" in (out / "review.md").read_text()
    assert "ACSDT5Y2023.B03002" in (out / "demographics_runlog.txt").read_text()
