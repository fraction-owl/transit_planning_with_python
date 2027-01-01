"""Regression checks for independent monthly coverage and monitoring."""

from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd
import pytest

import planning_coverage as coverage
import run_planning_tools as runner

FIXTURE = Path(__file__).parent / "fixtures" / "gtfs" / "gtfs_basic"


def test_monitoring_is_optional(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    with (tmp_path / "agency_settings.txt").open("a") as profile:
        profile.write(
            "major_service_change_pct = 150\ntitle_vi_service_area = boundaries/reference.shp\n"
        )
    inputs = tmp_path / "input_paths.txt"
    inputs.write_text(inputs.read_text().replace("gtfs = ", f"gtfs = {FIXTURE}", 1))
    cfg = runner.settings_from(tmp_path)
    assert cfg["title_vi_service_area"] == str(tmp_path / "boundaries" / "reference.shp")
    cfg["demographics"] = "planning.shp"
    assert "coverage" in runner.selection(cfg)
    assert "title_vi" not in runner.selection(cfg)
    cfg.update(title_vi_census="monitoring", demographics="")
    assert "title_vi" in runner.selection(cfg)
    assert "coverage" not in runner.selection(cfg)
    with pytest.raises(ValueError, match="major_service_change_pct"):
        runner.read_settings(tmp_path, ["agency_settings"])


def test_single_service_selection(tmp_path: Path) -> None:
    (tmp_path / "calendar_dates.txt").write_text(
        "service_id,date,exception_type\nA,20261205,1\nB,20261206,1\nC,20261207,1\n"
    )
    (tmp_path / "trips.txt").write_text("route_id,trip_id,service_id\n1,a,A\n1,b,B\n1,c,C\n2,d,A\n")
    (tmp_path / "stop_times.txt").write_text(
        "trip_id,stop_id,pickup_type,drop_off_type\n"
        "a,001,0,1\na,002,1,1\nb,001,0,0\nb,003,1,0\nc,004,0,0\nd,005,0,0\n"
    )
    cfg = dict(excluded=["2"], period=["20261205", "20261206"])
    routes: dict[str, set[str]] = {}
    assert coverage.passenger_calls(tmp_path, cfg, routes) == (
        {"A", "B"},
        {"a", "b"},
        {"001", "003"},
    )
    assert set().union(*routes.values()) == {"001", "003"}
    assert coverage.passenger_calls(tmp_path, dict(cfg, services=["A"])) == ({"A"}, {"a"}, {"001"})
    with pytest.raises(ValueError, match="No passenger stops"):
        coverage.passenger_calls(tmp_path, dict(cfg, services=["C"]))
    assert not coverage.active_services(FIXTURE, ["20260703", "20260703"])["WKDY"]


@pytest.mark.parametrize(
    ("share", "status"), [(0, "no_overlap"), (0.45, "partial"), (1, "covered")]
)
def test_one_summary_row(tmp_path: Path, share: float, status: str) -> None:
    cfg = dict(output=tmp_path, radius=0.25, period=["20261201", "20261231"], active_services=["4"])
    stops = pd.DataFrame([dict(stop_id="01", stop_name="Main", stop_lat=38, stop_lon=-77)])
    coverage.summarize(cfg, stops, {"residents": 17, "jobs": 0}, share)
    with (tmp_path / "coverage_summary.csv").open(encoding="utf-8-sig") as handle:
        (row,) = csv.DictReader(handle)
    assert row["status"] == status
    assert row["jobs"] == ("0" if share == 1 else "")
    assert row["residents"] == ("17" if share else "")
    assert row["households"] == ""
    assert row["service_ids"] == "4"
    assert float(row["layer_coverage_pct"]) == 100 * share
    with pytest.raises(ValueError, match="overlapping"):
        coverage.summarize(cfg, stops, {}, 1.05)


def test_cutoff_uses_bands_or_verified_count() -> None:
    pytest.importorskip("geopandas")
    bands = ["sub_10k"] + [f"{i}k_{i + 5}k" for i in range(10, 50, 5)]
    row = dict.fromkeys(bands, 0)
    row.update({"sub_10k": 2, "50k_60k": 3, "60k_75k": 5, "75k_100k": 7, "total_hh": 17})
    for cutoff, expected in [(50000, 2), (75000, 10)]:
        layer = pd.DataFrame([row])
        coverage.prepare_income(layer, dict(cutoff=cutoff))
        assert layer.loc[0, "low_income"] == expected
        assert layer.loc[0, "total_hh"] == 17
    layer = pd.DataFrame([dict(low_income=10, cutoff_usd=75000)])
    coverage.prepare_income(layer, dict(cutoff=75000))
    assert layer.loc[0, "low_income"] == 10
    coverage.prepare_income(layer, dict(cutoff=50000))
    assert "low_income" not in layer


def test_coverage_without_monitoring_inputs(tmp_path: Path) -> None:
    """Exercise the worker and its summary with real polygons and no Title VI data."""
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    profile = tmp_path / "profile"
    runner.templates(profile)
    source = tmp_path / "regional.shp"
    frame = gpd.GeoDataFrame({"total_pop": [10000], "minority": [2000], "tot_empl": [0]})
    frame.set_geometry(gpd.GeoSeries([box(-77.2, 38.6, -76.9, 38.9)], crs=4326), inplace=True)
    frame.to_file(source, index=False)
    inputs = profile / "input_paths.txt"
    inputs.write_text(
        inputs.read_text()
        .replace("gtfs = ", f"gtfs = {FIXTURE}", 1)
        .replace("demographics = ", f"demographics = {source}", 1)
    )
    with (profile / "agency_settings.txt").open("a") as f:
        f.write("major_service_change_pct = 150\n")
    cfg = runner.settings_from(profile)
    cfg.update(gis_backend="gpd", coverage_service_ids="WKDY", min_daily_trips="9999")
    out = tmp_path / "out"
    assert (
        runner.run_batch(
            Path(__file__).resolve().parents[1], profile, cfg, ["coverage"], out, False
        )
        == 0
    )
    (result,) = out.glob("run_*/coverage/coverage_summary.csv")
    with result.open(encoding="utf-8-sig") as f:
        (row,) = csv.DictReader(f)
    assert row["status"] == "covered"
    assert int(row["residents"]) > 0
    assert row["jobs"] == "0"
    assert row["households"] == ""
    assert not (result.parent.parent / "title_vi").exists()
