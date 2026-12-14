"""Regression checks for the planner batch runner, using local fixtures only."""

from __future__ import annotations

import csv
import importlib
import sys
import zipfile
from pathlib import Path

import pytest

import run_planning_tools as runner

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "sample_data"


def config(tmp_path: Path) -> dict[str, str]:
    runner.templates(tmp_path)
    p = tmp_path / "input_paths.txt"
    p.write_text(p.read_text().replace("gtfs = ", f"gtfs = {SAMPLE / 'gtfs_current.zip'}", 1))
    return runner.settings_from(tmp_path)


def test_setup_preserves_existing_files(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    runner.templates(tmp_path)
    assert cfg == runner.settings_from(tmp_path)
    assert cfg["stop_key"] == "stop_code"
    assert cfg["otp_target_pct"] == "85"
    assert cfg["min_spacing_ft"] == "1000"
    assert cfg["coverage_miles"] == "0.25"
    assert not (tmp_path / "route_crosswalk.txt").exists()
    assert runner.selection(cfg) == ["calendar", "headways", "route_stops", "interlining", "hours"]


def test_profile_errors(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg["profiles"] = "all"
    cfg["exclude"] = "coverage"
    assert len(runner.selection(cfg)) == len(runner.JOBS) - 1
    assert runner.selection(cfg, "otp") == ["otp"]
    with pytest.raises(ValueError, match="Unknown job"):
        runner.selection(cfg, "otpp")


def test_validate_only_and_blocked_inputs(tmp_path: Path) -> None:
    config(tmp_path)
    code = runner.main(
        [
            "--settings-dir",
            str(tmp_path),
            "--only",
            "calendar,otp",
            "--validate-only",
            "--output-dir",
            str(tmp_path / "runs"),
        ]
    )
    assert code == 2
    summary = next(tmp_path.rglob("run_summary.csv"))
    assert not (summary.parent / "calendar").exists()
    with summary.open(encoding="utf-8-sig") as f:
        assert [r["status"] for r in csv.DictReader(f)] == ["READY", "BLOCKED"]
    assert summary.with_name("run_summary_runlog.txt").exists()


def test_ambiguous_zip(tmp_path: Path) -> None:
    path = tmp_path / "ambiguous.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name in ("one", "two"):
            z.writestr(name + "/routes.txt", "route_id\n10\n")
    with pytest.raises(ValueError, match="expected one routes.txt"):
        runner.inspect_feed(path, "stop_code")


def test_tods_and_manual_holidays(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg["tods"] = str(SAMPLE / "tods_current.zip")
    (tmp_path / "holidays.txt").unlink()
    inv = runner.inventory(cfg, tmp_path, ["hours"])
    assert not inv.holidays
    assert "tods" not in inv.blocked
    (tmp_path / "holidays.txt").write_text("2026-01-05\n")
    inv = runner.inventory(cfg, tmp_path, ["hours"])
    _, opts = runner.arguments("hours", cfg, inv, tmp_path, tmp_path, "gpd")
    assert opts["holiday_dates"] == ["20260105"]
    assert not opts["use_federal_holidays"]
    assert not opts["tods_movements_complete"]
    assert opts["periods"][0][1:] == ("20260101", "20261231")
    cfg["tods"] = str(tmp_path / "missing.zip")
    assert "tods" in runner.inventory(cfg, tmp_path, ["hours"]).blocked


def test_tides_requires_same_day_and_checks_counts_separately(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    trips = tmp_path / "trips.csv"
    visits = tmp_path / "visits.csv"
    cfg.update(stop_visits=str(visits), trips_performed=str(trips))
    trips.write_text("service_date,trip_id_performed,route_id\n2026-01-05,A,DC_R10\n")
    header = (
        "service_date,trip_id_performed,schedule_departure_time,actual_departure_time,"
        "timepoint,boarding_1,alighting_1\n"
    )
    visits.write_text(header + "1/6/2026,A,08:00,08:01,1,,\n")
    assert "tides" in runner.inventory(cfg, tmp_path, ["otp", "ridership"]).blocked
    visits.write_text(header + "1/5/2026,A,08:00,08:01,1,,\n")
    inv = runner.inventory(cfg, tmp_path, ["otp", "ridership"])
    assert set(inv.blocked) == {"apc"}
    visits.write_text(header + "1/5/2026,A,08:00,08:01,1,0,0\n")
    assert not runner.inventory(cfg, tmp_path, ["otp", "ridership"]).blocked


def test_periods(tmp_path: Path) -> None:
    path = tmp_path / "time_periods.txt"
    path.write_text("Day=04:00-23:00\nNight=23:00-04:00\n")
    runner.check_periods(path)
    path.write_text("Day=04:00-23:00\nNight=23:00-04:01\n")
    with pytest.raises(ValueError, match="overlap"):
        runner.check_periods(path)


def test_filtered_schedule_consistency(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    (tmp_path / "non_revenue_routes.txt").write_text("20\n")
    inv = runner.inventory(cfg, tmp_path, ["interlining", "hours"])
    assert inv.excluded == ["DC_R20"]
    path = tmp_path / "schedule.zip"
    runner.schedule_tables(Path(cfg["gtfs"]), inv, path)
    feed = runner.inspect_feed(path, "stop_code")
    assert "DC_R20" not in feed.routes
    assert feed.trips == inv.feed.trips - inv.omit_trips
    assert all(r["trip_id"] in feed.trips for r in runner.rows(path, "stop_times.txt", "trip_id"))


def test_score_before_rounding(tmp_path: Path) -> None:
    (tmp_path / "otp").mkdir()
    for level in ("system", "route"):
        (tmp_path / "otp" / f"otp_by_{level}.csv").write_text(
            "day_type,on_time,evaluated,pct_on_time\nWeekday,8499,10000,85.0\nSaturday,17,20,85\n"
        )
    runner.scorecard(tmp_path, 85)
    with (tmp_path / "otp_target.csv").open(encoding="utf-8-sig") as f:
        assert [r["result"] for r in csv.DictReader(f)] == ["BELOW", "MET"] * 2


def test_gis_settings(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    inv = runner.inventory(cfg, tmp_path, ["spacing", "coverage"])
    for backend in ("gpd", "arcpy"):
        _, opts = runner.arguments("spacing", cfg, inv, tmp_path, tmp_path, backend)
        assert opts["MIN_SPACING_FT"] == 1000
    args, opts = runner.arguments("coverage", cfg, inv, tmp_path, tmp_path, "gpd")
    assert args[args.index("--buffer-distance") + 1] == "0.25"
    _, opts = runner.arguments("coverage", cfg, inv, tmp_path, tmp_path, "arcpy")
    assert opts["BUFFER_DISTANCE_MILES"] == 0.25


def test_failure_does_not_cancel_next_job(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    root = tmp_path / "test_repo"
    for name, body in (
        ("calendar", "raise SystemExit(1)"),
        ("headways", "from pathlib import Path\nPath('test.csv').write_text('ok')"),
    ):
        script = root / "scripts" / (runner.JOBS[name].script + ".py")
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(body)
    cfg["python_exe"] = sys.executable
    assert runner.run_batch(root, tmp_path, cfg, ["calendar", "headways"], tmp_path, False) == 1
    with next(tmp_path.rglob("run_summary.csv")).open(encoding="utf-8-sig") as f:
        assert [r["status"] for r in csv.DictReader(f)] == ["FAILED", "SUCCESS"]


def test_sample_calendar(tmp_path: Path) -> None:
    assert runner.main(["--sample", "--only", "calendar", "--output-dir", str(tmp_path)]) == 0
    assert next(tmp_path.rglob("calendar_service_summary.csv")).stat().st_size > 0


def test_coverage_excludes_routes_by_short_name(tmp_path: Path) -> None:
    pytest.importorskip("geopandas")
    coverage = importlib.import_module("scripts.service_coverage.gtfs_service_demographics_gpd")
    cfg = config(tmp_path)
    (tmp_path / "non_revenue_routes.txt").write_text("DC_R20\n")
    inv = runner.inventory(cfg, tmp_path, ["coverage"])
    args, _ = runner.arguments("coverage", cfg, inv, tmp_path, tmp_path, "gpd")
    parsed = coverage.parse_args(args)
    routes = coverage.pd.DataFrame(runner.rows(Path(cfg["gtfs"]), "routes.txt", "route_id"))
    kept = coverage.get_included_routes(routes, parsed.routes_include, parsed.routes_exclude)
    assert sorted(kept["route_id"]) == sorted(set(routes["route_id"]) - {"DC_R20"})


def test_short_name_exclusions_must_be_unambiguous(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    feed = runner.Feed(routes={"A": "1", "B": "1", "C": "2"})
    inv = runner.Inventory(feed, routes={"express_routes": []}, excluded=["A"])
    for name in ("headways", "coverage"):
        with pytest.raises(ValueError, match="ambiguous"):
            runner.arguments(name, cfg, inv, tmp_path, tmp_path, "gpd")


def test_route_stops_never_selects_excluded_routes(tmp_path: Path) -> None:
    exporter = importlib.import_module("scripts.gtfs_exports.route_stops_exporter")
    cfg = config(tmp_path)
    routes = exporter.pd.DataFrame(
        {"route_id": ["A", "B", "C"], "route_short_name": ["C", "1", "2"]}
    )
    # The exporter matches names against short names too, so "C" also selects route A.
    assert exporter.identify_target_route_ids(routes, {"B", "C"})[0] == {"A", "B", "C"}
    inv = runner.Inventory(runner.Feed(routes={"A": "C", "B": "1", "C": "2"}), excluded=["A"])
    with pytest.raises(ValueError, match="equal retained route_ids"):
        runner.arguments("route_stops", cfg, inv, tmp_path, tmp_path, "gpd")
    routes.loc[0, "route_short_name"] = inv.feed.routes["A"] = "9"
    args, _ = runner.arguments("route_stops", cfg, inv, tmp_path, tmp_path, "gpd")
    names = set(args[args.index("--routes") + 1 :])
    assert exporter.identify_target_route_ids(routes, names)[0] == {"B", "C"}


def test_python_paths_keep_symlinks(tmp_path: Path) -> None:
    settings = tmp_path / "settings"
    runner.templates(settings)
    link = tmp_path / "venv" / "bin" / "python"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(sys.executable)
    except OSError:
        pytest.skip("Symlinks are unavailable.")
    p = settings / "input_paths.txt"
    p.write_text(
        p.read_text()
        .replace("gtfs = ", f"gtfs = {SAMPLE / 'gtfs_current.zip'}", 1)
        .replace("python_exe = ", "python_exe = ../venv/bin/python", 1)
        .replace("gis_python_exe = ", f"gis_python_exe = {link}", 1)
    )
    cfg = runner.settings_from(settings)
    assert cfg["python_exe"] == cfg["gis_python_exe"] == str(link)
