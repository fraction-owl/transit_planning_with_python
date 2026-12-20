"""Exercise both GTFS tools through the pre-check command."""

import csv
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from run_pre_service_change import Unavailable, main, weekday_service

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
