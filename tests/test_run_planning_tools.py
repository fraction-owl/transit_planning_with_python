"""Regression checks for the planner batch runner, using local fixtures only."""

from __future__ import annotations

import csv
import importlib
import importlib.util
import inspect
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

import run_planning_tools as runner

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def config(tmp_path: Path) -> dict[str, str]:
    runner.templates(tmp_path)
    p = tmp_path / "input_paths.txt"
    p.write_text(
        p.read_text().replace("gtfs = ", f"gtfs = {FIXTURES / 'gtfs' / 'mock_gtfs_dc.zip'}", 1)
    )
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


def test_profiles_ignore_retired_spare_ratio_but_reject_unknown_keys(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    profile = tmp_path / "agency_settings.txt"
    assert "spare_ratio_pct" not in profile.read_text()
    assert "spare_ratio_pct" not in cfg
    with profile.open("a") as f:
        f.write("spare_ratio_pct = 20\n")
    assert runner.settings_from(tmp_path) == cfg
    with profile.open("a") as f:
        f.write("unknown_setting = 20\n")
    with pytest.raises(ValueError, match="unknown setting"):
        runner.settings_from(tmp_path)


def test_optional_hours_policy(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    assert cfg["min_recovery_pct"] == ""
    assert cfg["recovery_basis"] == "running_time"
    assert cfg["layover_in_revenue_hours"] == "true"
    profile = tmp_path / "agency_settings.txt"
    profile.write_text(profile.read_text() + "layover_in_revenue_hours = false\n")
    cfg = runner.settings_from(tmp_path)
    inv = runner.inventory(cfg, tmp_path, ["hours"])
    _, opts = runner.arguments("hours", cfg, inv, tmp_path, tmp_path, "gpd")
    assert opts["layover_in_revenue_hours"] is False
    cfg["layover_in_revenue_hours"] = "maybe"
    assert set(runner.setting_problems(cfg)) == {"layover_policy"}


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
    cfg["tods"] = str(FIXTURES / "tods" / "mock_tods_dc.zip")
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


def test_route_stop_inventory_uses_profile_and_exclusions(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    feed = tiny_feed(tmp_path)
    with (feed / "stop_times.txt").open("a") as times:
        times.write("t4,s1,1,09:00:00,09:00:00\n")
    (tmp_path / "non_revenue_routes.txt").write_text("R4\n")
    edit(tmp_path, "input_paths", "gtfs_current", "feed")
    edit(tmp_path, "agency_settings", "stop_key", "stop_id")
    edit(tmp_path, "run_settings", "route_stop_inventory", "all")
    assert runner.main(run_args(tmp_path, "--only", "route_stops")) == 0
    path = next((tmp_path / "runs").rglob("stop_inventory.csv"))
    with path.open(newline="", encoding="utf-8") as inventory:
        assert list(csv.reader(inventory)) == [
            ["stop_id", "stop_name", "Routes and directions", "X (longitude)", "Y (latitude)"],
            ["s1", "One", "10", "", ""],
        ]


def test_passenger_inventory_preserves_event_shared_and_unscheduled_stops(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    feed = tiny_feed(tmp_path)
    with (feed / "stops.txt").open("a") as stops:
        stops.write("s2,Garage,2\ns3,Event Center,3\ns4,Seasonal,4\n")
    with (feed / "stop_times.txt").open("a") as times:
        times.write(
            "t4,s1,1,09:00:00,09:00:00\nt4,s2,2,09:05:00,09:05:00\nt2,s3,1,10:00:00,10:00:00\n"
        )
    (tmp_path / "non_revenue_routes.txt").write_text("40\n")
    (tmp_path / "event_routes.txt").write_text("R2\n")
    edit(tmp_path, "input_paths", "gtfs_current", "feed")
    edit(tmp_path, "run_settings", "exclude_events", "true")
    edit(tmp_path, "run_settings", "route_stop_inventory", "passenger")
    assert runner.main(run_args(tmp_path, "--only", "route_stops")) == 0
    path = next((tmp_path / "runs").rglob("stop_inventory.csv"))
    with path.open(newline="", encoding="utf-8") as inventory:
        assert list(csv.reader(inventory))[1:] == [
            ["1", "One", "10", "", ""],
            ["3", "Event Center", "No selected service", "", ""],
            ["4", "Seasonal", "No scheduled trips", "", ""],
        ]
    log = (path.parent / "route_stops_exporter_runlog.txt").read_text(encoding="utf-8")
    assert "Non-revenue-only stop_ids (1): s2" in log
    assert "stop_code: 4 (Seasonal)" in log


def test_route_stop_inventory_legacy_and_invalid_settings(tmp_path: Path) -> None:
    config(tmp_path)
    path = tmp_path / "run_settings.txt"
    path.write_text(re.sub(r"(?m)^route_stop_inventory = .*\n", "", path.read_text()))
    cfg = runner.settings_from(tmp_path)
    assert cfg["route_stop_inventory"] == "off"
    cfg["route_stop_inventory"] = "invalid"
    problems = runner.setting_problems(cfg)
    assert set(problems) == {"route_stop_inventory"}
    assert "route_stop_inventory" in runner.JOBS["route_stops"].needs.split()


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
        .replace("gtfs = ", f"gtfs = {FIXTURES / 'gtfs' / 'mock_gtfs_dc.zip'}", 1)
        .replace("python_exe = ", "python_exe = ../venv/bin/python", 1)
        .replace("gis_python_exe = ", f"gis_python_exe = {link}", 1)
    )
    cfg = runner.settings_from(settings)
    assert cfg["python_exe"] == cfg["gis_python_exe"] == str(link)


def edit(folder: Path, name: str, key: str, value: str) -> None:
    path = folder / f"{name}.txt"
    path.write_text(re.sub(rf"(?m)^{key} = .*$", lambda _: f"{key} = {value}", path.read_text()))


def tiny_feed(folder: Path) -> Path:
    """Write a feed where two routes share short name 10 and route R3's short name is R1."""
    tables = {
        "routes.txt": "route_id,route_short_name\nR1,10\nR2,10\nR3,R1\nR4,40\n",
        "trips.txt": "route_id,service_id,trip_id,block_id\n"
        + "".join(f"R{n},WK,t{n},b{n}\n" for n in range(1, 5)),
        "stops.txt": "stop_id,stop_name,stop_code\ns1,One,1\n",
        "stop_times.txt": "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n"
        "t1,s1,1,08:00:00,08:00:00\n",
        "calendar.txt": "service_id,start_date,end_date,monday,tuesday,wednesday,thursday,"
        "friday,saturday,sunday\nWK,20260101,20261231,1,1,1,1,1,0,0\n",
    }
    feed = folder / "feed"
    feed.mkdir()
    for name, body in tables.items():
        (feed / name).write_text(body)
    return feed


def summary_rows(folder: Path) -> dict[str, dict[str, str]]:
    with next(folder.rglob("run_summary.csv")).open(encoding="utf-8-sig") as f:
        return {r["job"]: r for r in csv.DictReader(f)}


def test_example_settings_match_init(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    example = ROOT / "planning_settings_example"
    assert sorted(p.name for p in example.iterdir()) == sorted(p.name for p in tmp_path.iterdir())
    for path in example.iterdir():
        assert path.read_text(encoding="utf-8") == (tmp_path / path.name).read_text(
            encoding="utf-8"
        )


def test_input_groups_name_input_paths(tmp_path: Path) -> None:
    assert runner.INPUT_GROUPS.keys() <= runner.DEFAULTS["input_paths"].keys()
    runner.templates(tmp_path)
    text = (tmp_path / "input_paths.txt").read_text(encoding="utf-8")
    for key, note in runner.INPUT_GROUPS.items():
        assert note + f"{key} = " in text


def test_settings_without_route_key_use_auto(tmp_path: Path) -> None:
    config(tmp_path)
    path = tmp_path / "agency_settings.txt"
    path.write_text(re.sub(r"(?m)^route_key = .*\n", "", path.read_text()))
    assert runner.settings_from(tmp_path)["route_key"] == "auto"
    edit(tmp_path, "agency_settings", "stop_key", "stop_code\nroute_key = route_long_name")
    with pytest.raises(ValueError, match="route_key"):
        runner.settings_from(tmp_path)


def test_route_key_modes(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg["gtfs"] = str(tiny_feed(tmp_path))
    (tmp_path / "non_revenue_routes.txt").write_text("10\nR1\n")
    expected = {
        "auto": (["ambiguous", "ambiguous"], []),
        "route_id": (["no match", "matched"], ["R1"]),
        "route_short_name": (["matched", "matched"], ["R1", "R2", "R3"]),
    }
    for key, (statuses, excluded) in expected.items():
        cfg["route_key"] = key
        inv = runner.inventory(cfg, tmp_path, ["headways"])
        assert [e["status"] for e in inv.route_entries] == statuses
        assert inv.excluded == excluded
        assert ("exclusions" in inv.blocked) == (key == "auto")
    assert inv.route_entries[0]["route_ids"] == "R1 R2"
    assert inv.route_entries[0]["route_short_names"] == "10"


def test_route_lists_record(tmp_path: Path) -> None:
    config(tmp_path)
    (tmp_path / "non_revenue_routes.txt").write_text("20\nDC_R99\n")
    args = ["--settings-dir", str(tmp_path), "--only", "headways", "--validate-only"]
    assert runner.main([*args, "--output-dir", str(tmp_path / "runs")]) == 0
    record = next(tmp_path.rglob("route_lists.csv"))
    with record.open(encoding="utf-8-sig") as f:
        assert [list(r.values()) for r in csv.DictReader(f)] == [
            ["non_revenue_routes", "20", "matched", "DC_R20", "20"],
            ["non_revenue_routes", "DC_R99", "no match", "", ""],
        ]
    assert record.with_name("route_lists_runlog.txt").exists()


def test_list_problems_block_only_jobs_that_use_them(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg["gtfs"] = str(tiny_feed(tmp_path))
    (tmp_path / "express_routes.txt").write_text("10\n")
    (tmp_path / "event_routes.txt").write_text("10\n")
    inv = runner.inventory(cfg, tmp_path, ["headways", "coverage"])
    assert "express" in inv.blocked
    assert "exclusions" not in inv.blocked
    assert any("Not used" in note for note in inv.feed.notes)
    cfg["exclude_events"] = "true"
    assert "exclusions" in runner.inventory(cfg, tmp_path, ["headways"]).blocked


def test_bad_values_block_only_jobs_that_read_them(tmp_path: Path) -> None:
    config(tmp_path)
    (tmp_path / "holidays.txt").write_text("2026-13-01\n")
    edit(tmp_path, "service_standards", "otp_target_pct", "150")
    edit(tmp_path, "agency_settings", "projected_epsg", "EPSG:2248")
    edit(tmp_path, "run_settings", "period_start", "2026-02-30")
    args = ["--settings-dir", str(tmp_path), "--only", "calendar,headways,hours,otp,spacing"]
    assert runner.main([*args, "--validate-only", "--output-dir", str(tmp_path / "runs")]) == 2
    rows = summary_rows(tmp_path)
    assert rows["calendar"]["status"] == rows["headways"]["status"] == "BLOCKED"
    assert "period_start" in rows["headways"]["detail"]
    assert "holidays.txt" in rows["calendar"]["detail"]
    assert "holidays.txt" in rows["hours"]["detail"]
    assert "period_start" in rows["hours"]["detail"]
    assert "otp_target_pct" in rows["otp"]["detail"]
    assert "projected_epsg" in rows["spacing"]["detail"]


def test_period_needs_zero_padded_dates(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg.update(period_start="2026-01-11", period_end="2026-01-21")
    assert runner.inventory(cfg, tmp_path, ["hours"]).period == ("20260111", "20260121")
    # Without leading zeroes, the hyphen-free period read as 1 November to 1 December.
    cfg.update(period_start="2026-1-11", period_end="2026-1-21")
    inv = runner.inventory(cfg, tmp_path, ["hours"])
    assert "period_start" in inv.blocked["period"]
    assert inv.period == inv.feed.span


@pytest.mark.parametrize(
    ("table", "body", "message"),
    [
        ("routes.txt", "route_id,route_short_name\nR1,10\nR1,11\n", "duplicate route_id 'R1'"),
        ("trips.txt", "route_id,service_id,trip_id\nR9,WK,t1\n", "unknown route for 't1'"),
        ("trips.txt", "route_id,service_id,trip_id\nR1,,t1\n", "Missing service_id for trip 't1'"),
        ("trips.txt", "route_id,service_id,trip_id\nR1,WK,t1,x\n", "wrong column count at line 2"),
        ("stops.txt", "stop_id,stop_code\ns1,1\n", "stops.txt lacks ['stop_name']"),
        (
            "stop_times.txt",
            "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n",
            "Empty stop_times.txt",
        ),
        (
            "calendar.txt",
            "service_id,start_date,end_date,monday,tuesday,wednesday,thursday,friday,"
            "saturday,sunday\nWK,2026-01-01,20261231,1,1,1,1,1,0,0\n",
            "Invalid GTFS calendar date '2026-01-01'",
        ),
        (
            "calendar.txt",
            "service_id,start_date,end_date,monday,tuesday,wednesday,thursday,friday,"
            "saturday,sunday\nSA,20260101,20261231,0,0,0,0,0,1,0\n",
            "No calendar dates for any trip service_id",
        ),
    ],
)
def test_feed_problems_name_the_table(tmp_path: Path, table: str, body: str, message: str) -> None:
    feed = tiny_feed(tmp_path)
    (feed / table).write_text(body)
    with pytest.raises(ValueError, match=re.escape(message)):
        runner.inspect_feed(feed, "stop_code")


def test_feed_problem_blocks_every_job_with_its_reason(tmp_path: Path) -> None:
    config(tmp_path)
    feed = tiny_feed(tmp_path)
    (feed / "routes.txt").write_text("route_id,route_short_name\nR1,10\nR1,11\n")
    edit(tmp_path, "input_paths", "gtfs", str(feed))
    args = ["--settings-dir", str(tmp_path), "--only", "calendar,headways", "--validate-only"]
    assert runner.main([*args, "--output-dir", str(tmp_path / "runs")]) == 2
    rows = summary_rows(tmp_path)
    assert {r["status"] for r in rows.values()} == {"BLOCKED"}
    assert all("duplicate route_id 'R1'" in r["detail"] for r in rows.values())


@pytest.mark.parametrize(
    "value",
    [
        "2026-01-05",
        "1/5/2026",
        "20260105",
        "2026-01-05 00:00:00",
        "2026-01-05T00:00:00",
        "2026-01-05 00:00:00.000",
        " 1/5/2026 0:00 ",
    ],
)
def test_tides_dates_may_carry_a_time(value: str) -> None:
    # Database exports often write a midnight time; the TIDES scripts ignore it too.
    assert runner.service_day(value) == "20260105"


def test_unreadable_tides_date_names_the_value() -> None:
    with pytest.raises(ValueError, match="Invalid TIDES service_date 'Jan 5 2026'"):
        runner.service_day("Jan 5 2026")


TIDES_TRIPS = "service_date,trip_id_performed,route_id,schedule_relationship,trip_type\n"
TIDES_VISITS = (
    "service_date,trip_id_performed,schedule_departure_time,actual_departure_time,"
    "timepoint,boarding_1,alighting_1\n"
)


@pytest.mark.parametrize(
    ("trips", "visits", "blocked", "note"),
    [
        (
            "2026-01-05,A,DC_R10,Canceled,\n2026-01-05,B,DC_R10,,Deadhead\n",
            "2026-01-05,A,08:00,08:01,1,0,0\n",
            {"tides": "No eligible revenue trips"},
            "",
        ),
        (
            "2025-01-06,A,DC_R10,,\n",
            "2025-01-06,A,08:00,08:01,1,0,0\n",
            {"tides": "entirely outside the GTFS range"},
            "",
        ),
        (
            "2026-01-05,A,DC_R10,,\n",
            "2026-01-05,Z,08:00,08:01,1,0,0\n",
            {"tides": "No matching (service_date, trip_id_performed)"},
            "",
        ),
        (
            "2026-01-05,A,DC_R10,,\n",
            "2026-01-05,A,08:00,,1,0,0\n",
            {"times": "No matched timepoints"},
            "1 matched visits",
        ),
        (
            "2026-01-05 00:00:00,A,DC_R10,,\n2027-01-04,B,DC_R99,,\n",
            "2026-01-05 00:00:00,A,08:00,08:01,1,0,0\n",
            {},
            "1 matched visits | 1 observed dates outside GTFS range"
            " | TIDES route_ids absent from GTFS: ['DC_R99']",
        ),
    ],
)
def test_tides_checks(
    tmp_path: Path, trips: str, visits: str, blocked: dict[str, str], note: str
) -> None:
    cfg = config(tmp_path)
    (tmp_path / "trips.csv").write_text(TIDES_TRIPS + trips)
    (tmp_path / "visits.csv").write_text(TIDES_VISITS + visits)
    cfg.update(
        stop_visits=str(tmp_path / "visits.csv"),
        trips_performed=str(tmp_path / "trips.csv"),
    )
    inv = runner.inventory(cfg, tmp_path, ["otp", "ridership"])
    assert inv.blocked.keys() == blocked.keys()
    for need, message in blocked.items():
        assert message in inv.blocked[need]
    assert inv.notes.get("tides", "") == note


def test_tides_needs_both_files(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg["stop_visits"] = str(tmp_path / "visits.csv")
    inv = runner.inventory(cfg, tmp_path, ["otp"])
    assert "Supply both stop_visits and trips_performed" in inv.blocked["tides"]


@pytest.mark.parametrize(
    ("files", "complete", "message"),
    [
        ({}, "true", "Complete movements selected without TODS"),
        ({"deadheads.txt": "deadhead_id\n1\n"}, "false", "Legacy TODS v1 tables"),
        (
            {"trips_supplement.txt": "trip_id,block_id\nx1,z1\n"},
            "false",
            "no common block or trip IDs",
        ),
        (
            {"trips_supplement.txt": "trip_id,block_id\nt1,b1\n"},
            "true",
            "scheduled blocks lack supplements",
        ),
        (
            {
                "trips_supplement.txt": (
                    "trip_id,block_id,TODS_trip_type\nt1,b1,\ndh1,b1,Deadhead\n"
                ),
                "stop_times_supplement.txt": "trip_id,stop_sequence,stop_id\nt1,1,s1\n",
            },
            "false",
            "movement trips lack matching stop times",
        ),
    ],
)
def test_tods_checks(tmp_path: Path, files: dict[str, str], complete: str, message: str) -> None:
    inv = runner.Inventory(runner.inspect_feed(tiny_feed(tmp_path), "stop_code"))
    tods = tmp_path / "tods"
    tods.mkdir()
    for name, body in files.items():
        (tods / name).write_text(body)
    cfg = {"tods": str(tods) if files else "", "tods_movements_complete": complete}
    with pytest.raises(ValueError, match=message):
        runner.inspect_tods(cfg, inv)


@pytest.mark.parametrize(
    ("job", "module"),
    [
        ("otp", "scripts.operations_tools.otp_runtime"),
        ("ridership", "scripts.ridership_tools.ridership_from_tides"),
    ],
)
def test_tides_arguments_parse_in_their_scripts(tmp_path: Path, job: str, module: str) -> None:
    pytest.importorskip("matplotlib")
    script = importlib.import_module(module)
    cfg = config(tmp_path)
    cfg.update(
        stop_visits="visits.csv",
        trips_performed="trips.csv",
        period_start="2026-01-05",
        period_end="2026-01-31",
    )
    feed = runner.inspect_feed(Path(cfg["gtfs"]), "stop_code")
    inv = runner.Inventory(feed, excluded=["DC_R20"], holidays=["2026-01-19"])
    args, _ = runner.arguments(job, cfg, inv, tmp_path, tmp_path, "gpd")
    parsed = script.build_arg_parser().parse_args(args)
    assert parsed.gtfs == [cfg["gtfs"]]
    assert (parsed.start_date, parsed.end_date) == ("2026-01-05", "2026-01-31")
    assert parsed.holiday == ["2026-01-19"]
    assert parsed.routes_exclude == ["DC_R20"]
    assert parsed.time_cuts == ["all_day", "time_period"]
    assert parsed.charts is False


def test_sample_tides_jobs(tmp_path: Path) -> None:
    pytest.importorskip("matplotlib")
    assert runner.main(["--sample", "--only", "otp,ridership", "--output-dir", str(tmp_path)]) == 0
    rows = summary_rows(tmp_path)
    assert rows["otp"]["status"] == rows["ridership"]["status"] == "SUCCESS"
    with next(tmp_path.rglob("otp_target.csv")).open(encoding="utf-8-sig") as f:
        scores = list(csv.DictReader(f))
    assert {r["level"] for r in scores} == {"system", "route"}
    assert {r["result"] for r in scores} <= {"MET", "BELOW", "NO DATA"}
    missing = [row for row in scores if row["route_id"] == "DC_R40"]
    assert sum(int(r["scheduled_trips"]) for r in missing) == 2110
    assert all(r["readiness"] == "UNAVAILABLE" and r["otp_pct"] == "" for r in missing)
    assert all(r["assessment"] == "WITHHELD" for r in scores)
    assert {r["readiness"] for r in scores if r["evaluated"] != "0"} <= {"UNCHECKED", "REVIEW"}
    patterns = next(tmp_path.glob("run_*/otp/otp/monthly/patterns"))
    assert (patterns / "pattern_index.csv").exists()
    assert (patterns / "monthly.csv").exists()
    assert not list(patterns.glob("*.png"))
    assert any((next(tmp_path.glob("run_*")) / "ridership").rglob("*.csv"))


def test_optional_history_and_raw_operations(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    cfg.update(gtfs_historical="prior", clever_folder="raw")
    jobs = runner.selection(cfg)
    assert "archive" in jobs and "otp" in jobs and "ridership" not in jobs
    assert runner.selection(cfg, "calendar") == ["calendar"]
    cfg.update(exclude="otp,archive")
    assert "otp" not in runner.selection(cfg)
    assert "archive" not in runner.selection(cfg)


def test_pasted_runner_ignores_kernel_flags_and_stale_file(tmp_path: Path, monkeypatch) -> None:
    config(tmp_path / "planning_settings")
    (tmp_path / "scripts").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["kernel", "-f", "kernel.json"])
    source = (ROOT / "run_planning_tools.py").read_text(encoding="utf-8")
    source = source.replace("VALIDATE_ONLY = False", "VALIDATE_ONLY = True").replace(
        'ONLY_JOBS = ""', 'ONLY_JOBS = "calendar"'
    )
    namespace: dict[str, Any] = dict(
        __name__="__main__", __file__="stale.py", get_ipython=lambda: True
    )
    script = tmp_path / "scripts/gtfs_data_quality/gtfs_calendar_inspector.py"
    script.parent.mkdir()
    script.touch()
    exec(compile(source, "<ipython-input-1>", "exec"), namespace)
    assert namespace["exit_code"] == 0
    assert (namespace["run_folder"] / "run_summary.csv").is_file()
    assert namespace["run_summary"] is not None


def test_qa_preserves_requested_routes_and_rejects(tmp_path: Path) -> None:
    """Scope TIDES jobs with tides_routes, never with the conversion-only clever_routes."""
    from scripts.operations_tools import otp_runtime, tides_qaqc

    cfg = config(tmp_path)
    feed = runner.inspect_feed(Path(cfg["gtfs"]), "stop_code")
    routes = sorted(feed.routes)[:3]
    cfg.update(
        clever_folder=str(tmp_path / "raw"),
        clever_routes=",".join(routes),
        trips_performed="trips_performed.csv",
    )
    inv = runner.Inventory(feed, excluded=[routes[2]])
    rejected = tmp_path / "clever/unmatched_visits.csv"
    rejected.parent.mkdir()
    rejected.touch()

    def parsed(name: str, module: Any) -> Any:
        args, _ = runner.arguments(name, cfg, inv, tmp_path, tmp_path / name, "gpd")
        return module.build_arg_parser().parse_args(args)

    qa = parsed("tides_qaqc", tides_qaqc)
    assert qa.routes == sorted(set(feed.routes) - {routes[2]})
    assert qa.unmatched_visits == str(rejected)
    assert not qa.stop_visits
    assert not parsed("otp", otp_runtime).routes_include
    cfg["tides_routes"] = ",".join(routes[:2])
    assert parsed("tides_qaqc", tides_qaqc).routes == routes[:2]
    assert parsed("otp", otp_runtime).routes_include == routes[:2]
    cfg["tides_routes"] = ",".join(routes)
    with pytest.raises(ValueError, match="route lists exclude"):
        parsed("tides_qaqc", tides_qaqc)


def test_tides_routes_must_name_kept_gtfs_routes(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    route = sorted(runner.inspect_feed(Path(cfg["gtfs"]), "stop_code").routes)[0]
    cfg["tides_routes"] = f"{route},NOT_A_ROUTE"
    inv = runner.inventory(cfg, tmp_path, ["tides_qaqc"])
    assert "absent from GTFS: ['NOT_A_ROUTE']" in inv.blocked["tides_routes"]
    cfg["tides_routes"] = route
    inv = runner.inventory(cfg, tmp_path, ["tides_qaqc"])
    assert "tides_routes" not in inv.blocked
    assert inv.notes["tides_routes"].startswith("tides_routes keeps 1 of ")


def partial_clever_exports(root: Path) -> tuple[Path, Path]:
    """Write exports for a pilot of A, with timepoints, and B, runtime-only and missing a day.

    Route C has runtime records too, but sits outside the pilot.
    """
    gtfs, raw = root / "gtfs", root / "raw"
    gtfs.mkdir(parents=True)
    raw.mkdir()
    trips = [("A", "A1", 8, 0), ("A", "A2", 9, 0), ("B", "B1", 8, 30), ("B", "B2", 9, 30)]
    trips.append(("C", "C1", 10, 0))
    names = {"A": "Alpha", "B": "Beta", "C": "Gamma"}
    tables = {
        "agency": "agency_id,agency_name,agency_url,agency_timezone\n"
        "T,Test,https://example.com,America/New_York\n",
        "routes": "route_id,agency_id,route_short_name,route_long_name,route_type\n"
        + "".join(f"{r},T,{r},{n},3\n" for r, n in names.items()),
        "stops": "stop_id,stop_code,stop_name,stop_lat,stop_lon\n"
        "S1,101,One,38.90,-77.03\nS2,102,Two,38.91,-77.03\nS3,103,Three,38.92,-77.03\n",
        "calendar": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nW,1,1,1,1,1,0,0,20260101,20260131\n",
        "feed_info": "feed_publisher_name,feed_publisher_url,feed_lang,feed_version\n"
        "T,https://example.com,en,F\n",
        "trips": "route_id,service_id,trip_id,direction_id,block_id,shape_id\n"
        + "".join(f"{r},W,{t},0,{r},{r}\n" for r, t, _, _ in trips),
        "stop_times": "trip_id,arrival_time,departure_time,stop_id,stop_sequence,timepoint\n"
        + "".join(
            f"{t},{h:02d}:{m + 10 * i:02d}:00,{h:02d}:{m + 10 * i:02d}:00,S{i + 1},{i + 1},1\n"
            for _, t, h, m in trips
            for i in range(3)
        ),
    }
    for name, text in tables.items():
        (gtfs / f"{name}.txt").write_text(text, encoding="utf-8")
    runtime = [
        [
            "Vehicle",
            "Route",
            "Direction",
            "TripID",
            "Block",
            "Trip Type",
            "Scheduled Start Time",
            "Scheduled Finish Time",
            "Actual Start Time",
            "Actual Finish Time",
        ]
    ]
    points = [
        [
            "Date",
            "Trip",
            "Route",
            "Direction",
            "Vehicle",
            "Timepoint Order",
            "Timepoint ID",
            "Actual Time",
            "Arrival Time",
            "Departure Time",
            "Scheduled Passing Time",
        ]
    ]
    for day in ("1/5/2026", "1/6/2026", "1/7/2026"):
        for route, trip, h, m in trips:
            if route == "B" and day == "1/6/2026":
                continue
            name = f"{route} - {names[route]}"
            start = f"{h:02d}:{m:02d}"
            runtime.append(
                [
                    route,
                    name,
                    "N",
                    trip,
                    route,
                    "Revenue",
                    f"{day} {start}",
                    f"{day} {h:02d}:{m + 20:02d}",
                    f"{day} {h:02d}:{m + 1:02d}",
                    f"{day} {h:02d}:{m + 21:02d}",
                ]
            )
            if route == "A":
                for order, stop, offset in ((1, "S1", 0), (2, "S3", 20)):
                    actual = f"{day} {h:02d}:{m + offset + 1:02d}"
                    planned = f"{day} {h:02d}:{m + offset:02d}"
                    points.append(
                        [day, f"{start} {trip}", name, "N", route, str(order), stop]
                        + [actual, actual, actual, planned]
                    )
    for name, rows in (("runtime.csv", runtime), ("timepoints.csv", points)):
        with (raw / name).open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)
    return gtfs, raw


def test_clever_uses_non_revenue_route_list(tmp_path: Path) -> None:
    gtfs, raw = partial_clever_exports(tmp_path)
    routes = gtfs / "routes.txt"
    routes.write_text(
        routes.read_text().replace("B,T,B,", "B,T,9999A,").replace("C,T,C,", "C,T,9999C,")
    )
    with (raw / "runtime.csv").open("a") as f:
        f.write("X,STRGR,N,X1,X,Revenue,1/5/2026 08:00,1/5/2026 08:20,,\n")
    run = tmp_path / "run"
    settings = run / "settings"
    cfg = config(settings)
    cfg.update(gtfs=str(gtfs), period_start="2026-01-05", period_end="2026-01-07")
    path = settings / "non_revenue_routes.txt"
    path.write_text("9999* # two short names\nSTRGR\n")
    commands = {}
    report = runner.prepare_clever(ROOT, raw, run, cfg, ["tides_qaqc"], False, commands)
    assert report.status == "SUCCESS", report.detail
    with (run / "clever" / "excluded_routes.csv").open() as f:
        assert {row["route_id"] for row in csv.DictReader(f)} == {"B", "C", "STRGR"}
    inv = runner.inventory(cfg, settings, ["tides_qaqc"])
    assert inv.excluded == ["B", "C"]
    assert "exclusions" not in inv.blocked
    assert runner.clever_exclusions(dict(cfg, route_key="route_short_name"), settings) == ["B", "C"]
    assert runner.clever_exclusions(dict(cfg, route_key="route_id"), settings) == ["9999*", "STRGR"]


def test_clever_invalid_non_revenue_lists_block_conversion(tmp_path: Path) -> None:
    gtfs, raw = partial_clever_exports(tmp_path)
    routes = gtfs / "routes.txt"
    routes.write_text(routes.read_text().replace("B,T,B,", "B,T,A,"))
    settings = tmp_path / "settings"
    cfg = config(settings)
    cfg.update(gtfs=str(gtfs))
    for entry in ("A", "*", "A*B"):
        (settings / "non_revenue_routes.txt").write_text(entry)
        report = runner.prepare_clever(ROOT, raw, tmp_path, cfg, ["tides_qaqc"], False, {})
        assert report.status == "BLOCKED" and "non_revenue_routes.txt" in report.detail
        assert "exclusions" in runner.inventory(cfg, settings, ["tides_qaqc"]).blocked


@pytest.mark.parametrize(("scope", "checked"), [("A,B", {"A", "B"}), ("", {"A", "B", "C"})])
def test_clever_and_prepared_tides_share_route_scope(
    tmp_path: Path, scope: str, checked: set[str]
) -> None:
    """Give CLEVER and prepared TIDES runs one route scope, set by tides_routes alone."""
    pytest.importorskip("matplotlib")
    gtfs, raw = partial_clever_exports(tmp_path)

    def run(label: str, **paths: str) -> Path:
        folder = tmp_path / label
        runner.templates(folder)
        values = dict(gtfs=str(gtfs), period_start="2026-01-05", period_end="2026-01-07")
        values.update(clever_routes="A,B", tides_routes=scope, **paths)
        for name in ("input_paths.txt", "run_settings.txt"):
            text = (folder / name).read_text(encoding="utf-8")
            for key, value in values.items():
                line = f"{key} = {value}"
                text = re.sub(rf"(?m)^{key} = .*$", lambda _, line=line: line, text)
            (folder / name).write_text(text, encoding="utf-8")
        out = folder / "runs"
        args = ["--settings-dir", str(folder), "--only", "tides_qaqc,otp", "--output-dir", str(out)]
        assert runner.main(args) == 0
        assert {r["status"] for r in summary_rows(out).values()} == {"SUCCESS"}
        return next(out.glob("run_*"))

    runs = [run("clever", clever_folder=str(raw))]
    converted = runs[0] / "clever"
    runs.append(
        run(
            "csv",
            trips_performed=str(converted / "trips_performed.csv"),
            stop_visits=str(converted / "stop_visits.csv"),
        )
    )
    if importlib.util.find_spec("pyarrow"):  # CSV runs need no PyArrow
        from scripts.conversion_tools import tides_to_parquet

        archive = tmp_path / "archive"
        assert (
            tides_to_parquet.main(["--input-path", str(converted), "--output-dir", str(archive)])
            == 0
        )
        runs.append(
            run(
                "parquet",
                trips_performed=str(archive / "trips_performed.parquet"),
                stop_visits=str(archive / "stop_visits.parquet"),
            )
        )

    def reports(folder: Path) -> dict[str, bytes]:
        return {
            p.relative_to(folder).as_posix(): p.read_bytes()
            for job in ("otp", "tides_qaqc")
            for p in (folder / job).rglob("*.csv")
        }

    for other in runs[1:]:
        assert reports(other) == reports(runs[0])
    otp = runs[0] / "otp"
    with (otp / "trip_coverage.csv").open(encoding="utf-8-sig") as f:
        missing = {r["trip_id"]: r["days_without_record"] for r in csv.DictReader(f)}
    expected = {"A1": "0", "A2": "0", "B1": "1", "B2": "1"}
    if "C" in checked:
        expected["C1"] = "3"
    assert missing == expected
    with (otp / "otp_target.csv").open(encoding="utf-8-sig") as f:
        targets = {r["route_id"]: r for r in csv.DictReader(f) if r["level"] == "route"}
    assert set(targets) == checked
    assert targets["A"]["window_start"] == "2026-01-05"
    assert targets["A"]["window_end"] == "2026-01-07"
    assert targets["B"]["readiness"] == "UNAVAILABLE"
    with (otp / "date_classification.csv").open(encoding="utf-8-sig") as f:
        dates = {r["service_date"]: r for r in csv.DictReader(f)}
    day = dates["2026-01-06"]
    assert (day["trips_scheduled"], day["trips_without_record"]) == (
        ("5", "3") if "C" in checked else ("4", "2")
    )
    with (otp / "otp" / "otp_by_route.csv").open(encoding="utf-8-sig") as f:
        assert {r["route_id"] for r in csv.DictReader(f)} == {"A"}
    with (runs[0] / "tides_qaqc" / "route_date.csv").open(encoding="utf-8-sig") as f:
        recorded = {(r["route_id"], r["service_date"]): r["recorded"] for r in csv.DictReader(f)}
    assert {route for route, _ in recorded} == checked
    # A route outside the conversion stays visible as missing when the scope expects it.
    assert all(recorded[key] == "0" for key in recorded if key[0] == "C")


# ---------------------------------------------------------------------------
# Stop amenity inventory and stop improvement standards (facilities profile)
# ---------------------------------------------------------------------------

AMENITY_FIXTURE = FIXTURES / "stop_amenities"


def stop_project(folder: Path, ridership: bool = True) -> dict[str, str]:
    """Settings for the basic feed, the fixture stop_amenities.txt and daily ridership by code."""
    runner.templates(folder)
    edit(folder, "input_paths", "gtfs", str(FIXTURES / "gtfs" / "gtfs_basic"))
    edit(folder, "input_paths", "python_exe", sys.executable)
    edit(folder, "input_paths", "stop_amenities", str(AMENITY_FIXTURE / "stop_amenities.txt"))
    if ridership:
        usage = (AMENITY_FIXTURE / "stop_usage.csv").read_text(encoding="utf-8")
        path = folder / "stop_ridership.csv"
        path.write_text(
            usage.replace("STOP_ID,XBOARDINGS", "stop_code,average_weekday_boardings"),
            encoding="utf-8",
        )
        edit(folder, "input_paths", "stop_ridership", str(path))
    return runner.settings_from(folder)


def run_args(folder: Path, *extra: str) -> list[str]:
    return ["--settings-dir", str(folder), "--output-dir", str(folder / "runs"), *extra]


def test_stop_standard_defaults_match_the_flagger() -> None:
    flagger = importlib.import_module("scripts.facilities_tools.stop_upgrades_flagger")
    helpers = importlib.import_module("utils.stop_amenities_helpers")
    defaults = runner.STOP_STANDARD_DEFAULTS
    assert defaults["ridership_metric"] == flagger.THRESHOLD_METRIC
    for key, name in flagger.STANDARD_KEYS.items():
        assert float(defaults[key]) == flagger.AMENITIES[name]["thresh"]
    assert set(defaults) == {"ridership_metric", *flagger.STANDARD_KEYS}
    copy = inspect.getsource(runner.load_stop_standards)
    assert copy == inspect.getsource(helpers.load_stop_standards)


def test_gtfs_only_project_needs_no_stop_inputs(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    (tmp_path / f"{runner.STANDARDS_FILE}.txt").unlink()
    assert not {"stop_survey", "stop_flags"} & set(runner.selection(cfg))
    inv = runner.inventory(cfg, tmp_path, runner.selection(cfg))
    assert inv.standards["file"] == "(none: defaults)"
    assert inv.standards["values"]["shelter_min_boardings"] == 25.0
    assert not {"stop_standards", "stop_inventory", "stop_ridership"} & set(inv.blocked)
    assert runner.main(run_args(tmp_path, "--validate-only")) == 0
    assert not {"stop_survey", "stop_flags"} & set(summary_rows(tmp_path))


def test_stop_amenities_setting_adds_the_facilities_jobs(tmp_path: Path) -> None:
    cfg = stop_project(tmp_path)
    jobs = runner.selection(cfg)
    assert "stop_survey" in jobs and "stop_flags" in jobs
    inv = runner.inventory(cfg, tmp_path, ["stop_survey", "stop_flags"])
    assert not {"stop_standards", "stop_amenities", "stop_inventory", "stop_ridership"} & set(
        inv.blocked
    )
    survey = importlib.import_module("scripts.facilities_tools.stop_upgrades_survey")
    flagger = importlib.import_module("scripts.facilities_tools.stop_upgrades_flagger")
    for name, module in (("stop_survey", survey), ("stop_flags", flagger)):
        _, opts = runner.arguments(name, cfg, inv, tmp_path, tmp_path, "gpd")
        assert opts and all(hasattr(module, key) for key in opts)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("shelter_min_boardings = -1\n", "line 1: shelter_min_boardings must be a number"),
        ("ridership_metric = monthly_boardings\n", "Convert monthly totals"),
        ("shelter_min_boardings = 25\nshelter_min_boardings = 20\n", "repeats line 1"),
    ],
)
def test_invalid_standards_block_only_stop_flags(tmp_path: Path, body: str, message: str) -> None:
    stop_project(tmp_path)
    (tmp_path / f"{runner.STANDARDS_FILE}.txt").write_text(body, encoding="utf-8")
    code = runner.main(run_args(tmp_path, "--only", "calendar,stop_survey,stop_flags"))
    assert code == 2
    rows = summary_rows(tmp_path)
    assert rows["calendar"]["status"] == rows["stop_survey"]["status"] == "SUCCESS"
    assert rows["stop_flags"]["status"] == "BLOCKED"
    assert message in rows["stop_flags"]["detail"]


@pytest.mark.parametrize(
    ("header", "name", "message"),
    [
        ("stop_code,monthly_boardings", "stop_ridership.csv", "lacks column(s)"),
        ("stop_id,average_weekday_boardings", "stop_ridership.csv", "['stop_code']"),
        ("stop_code,average_weekday_boardings", "stop_ridership.xlsx", "must be a CSV"),
    ],
)
def test_stop_ridership_must_carry_the_threshold_units(
    tmp_path: Path, header: str, name: str, message: str
) -> None:
    cfg = stop_project(tmp_path, ridership=False)
    path = tmp_path / name
    path.write_text(header + "\n1001,30\n", encoding="utf-8")
    cfg["stop_ridership"] = str(path)
    inv = runner.inventory(cfg, tmp_path, ["stop_flags"])
    assert message in inv.blocked["stop_ridership"]
    assert "stop_ridership" not in runner.JOBS["stop_survey"].needs


def test_missing_inventory_blocks_flags_but_not_survey(tmp_path: Path) -> None:
    cfg = stop_project(tmp_path)
    cfg["stop_amenities"] = ""
    assert {"stop_survey", "stop_flags"} <= set(runner.selection(cfg))
    inv = runner.inventory(cfg, tmp_path, ["stop_survey", "stop_flags"])
    assert "stop_inventory" in inv.blocked
    assert "stop_inventory" not in runner.JOBS["stop_survey"].needs
    cfg["stop_amenities"] = str(tmp_path / "missing.txt")
    inv = runner.inventory(cfg, tmp_path, ["stop_survey", "stop_flags"])
    assert "not found" in inv.blocked["stop_amenities"]


def test_auto_profile_skips_stop_flags_without_ridership(tmp_path: Path) -> None:
    stop_project(tmp_path, ridership=False)
    runner.main(run_args(tmp_path, "--validate-only"))
    rows = summary_rows(tmp_path)
    assert rows["stop_flags"]["status"] == "SKIPPED"
    assert rows["stop_survey"]["status"] == "READY"


@pytest.mark.parametrize("layout", ["folder", "zip", "wrapped_zip"])
def test_auto_profile_finds_in_feed_amenities(tmp_path: Path, layout: str) -> None:
    runner.templates(tmp_path)
    feed = tiny_feed(tmp_path)
    (feed / "stop_amenities.txt").write_text("stop_id,amenity_type,amenity_status\ns1,shelter,1\n")
    if layout != "folder":
        prefix = "wrapper/" if layout == "wrapped_zip" else ""
        archive = tmp_path / "feed.zip"
        with zipfile.ZipFile(archive, "w") as z:
            for path in feed.iterdir():
                z.write(path, prefix + path.name)
        feed = archive
    edit(tmp_path, "input_paths", "gtfs", str(feed))

    assert runner.main(run_args(tmp_path, "--validate-only")) == 0
    rows = summary_rows(tmp_path)
    assert rows["stop_survey"]["status"] == "READY"
    assert "stop_amenities.txt in the GTFS feed" in rows["stop_survey"]["detail"]
    assert rows["stop_flags"]["status"] == "SKIPPED"


def test_in_feed_amenities_respect_explicit_settings(tmp_path: Path) -> None:
    cfg = stop_project(tmp_path, ridership=False)
    feed = tiny_feed(tmp_path)
    (feed / "stop_amenities.txt").write_text("stop_id,amenity_type,amenity_status\ns1,shelter,2\n")
    cfg["gtfs"] = str(feed)
    inv = runner.inventory(cfg, tmp_path, ["stop_survey"])
    _, opts = runner.arguments("stop_survey", cfg, inv, tmp_path, tmp_path, "gpd")
    assert opts["IMPROVEMENTS_CSV"] == cfg["stop_amenities"]

    cfg["stop_amenities"] = ""
    assert runner.selection(cfg, "calendar") == ["calendar"]
    cfg["exclude"] = "stop_survey"
    assert "stop_survey" not in runner.selection(cfg)
    cfg.update(profiles="qa", exclude="")
    assert "stop_survey" not in runner.selection(cfg)


def test_auto_profile_reports_unreadable_feed_in_summary(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    edit(tmp_path, "input_paths", "gtfs", "bad.zip")
    (tmp_path / "bad.zip").write_bytes(b"not a zip")
    assert runner.main(run_args(tmp_path, "--validate-only")) == 2
    assert summary_rows(tmp_path)["calendar"]["status"] == "BLOCKED"


def test_stop_jobs_run_end_to_end_with_snapshot_standards(tmp_path: Path) -> None:
    stop_project(tmp_path)
    (tmp_path / f"{runner.STANDARDS_FILE}.txt").write_text(
        "# Raise the shelter standard by one boarding.\nshelter_min_boardings = 26\n",
        encoding="utf-8",
    )
    assert runner.main(run_args(tmp_path, "--only", "stop_survey,stop_flags")) == 0
    rows = summary_rows(tmp_path)
    assert rows["stop_survey"]["status"] == rows["stop_flags"]["status"] == "SUCCESS"
    run = next((tmp_path / "runs").glob("run_*"))
    snapshot = run / "settings" / f"{runner.STANDARDS_FILE}.txt"
    assert "shelter_min_boardings = 26" in snapshot.read_text(encoding="utf-8")
    log = (run / "run_summary_runlog.txt").read_text(encoding="utf-8")
    audit = json.loads(log.partition("# === END CONFIG ===\n")[2])
    standards = audit["stop_standards"]
    assert standards["values"]["shelter_min_boardings"] == 26.0
    assert standards["sources"]["shelter_min_boardings"] == f"{runner.STANDARDS_FILE}.txt:2"
    assert standards["sources"]["seating_min_boardings"] == "default"
    detail = next(run.rglob("stop_improvement_detail.csv")).read_text(encoding="utf-8")
    assert "SHELTER_STATUS" in detail
    workbook = next(run.rglob("stops_needing_improvement.xlsx"))
    openpyxl = pytest.importorskip("openpyxl")
    sheet = openpyxl.load_workbook(workbook, read_only=True)["Shelter"]
    assert len(list(sheet.iter_rows(values_only=True))) == 1  # header only at 26


def test_stop_survey_runs_on_a_gtfs_only_project(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    edit(tmp_path, "input_paths", "gtfs", str(FIXTURES / "gtfs" / "gtfs_basic"))
    edit(tmp_path, "input_paths", "python_exe", sys.executable)
    (tmp_path / f"{runner.STANDARDS_FILE}.txt").unlink()
    assert runner.main(run_args(tmp_path, "--only", "stop_survey")) == 0
    rows = summary_rows(tmp_path)
    assert rows["stop_survey"]["status"] == "SUCCESS"
    assert "Route coverage only" in rows["stop_survey"]["detail"]


def census_config(folder: Path) -> dict[str, str]:
    """Set up nested raw folders for preflight without invoking GIS."""
    config(folder)
    for key in ("census_csv", "census_shp"):
        (folder / key / "nested").mkdir(parents=True)
        edit(folder, "input_paths", key, key)
    (folder / "census_csv/nested/P1.zip").touch()
    layer = folder / "census_shp/nested/tl_2026_51_tabblock20.shp"
    for ext in (".shp", ".shx", ".dbf", ".prj"):
        layer.with_suffix(ext).touch()
    return runner.settings_from(folder)


def test_county_scope_requires_explicit_all(tmp_path: Path) -> None:
    path = tmp_path / "county_fips.txt"
    for contents in (None, "", "# 51059\n"):
        if contents is not None:
            path.write_text(contents)
        with pytest.raises(ValueError, match="allow_unfiltered_census"):
            runner.census_counties(path, "false")
        assert runner.census_counties(path, "true") == []
    path.write_text("\ufeff01001 County\n51059# VA\n01001\n", encoding="utf-8")
    assert runner.census_counties(path, "true") == ["01001", "51059"]
    with pytest.raises(ValueError, match="true or false"):
        runner.census_counties(path, "yes")
    for bad in ("1234", "012345", "５１０５９", "51A59", "51059,11001"):
        path.write_text(f"51059\n{bad}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="line 2"):
            runner.census_counties(path, "true")


def test_raw_census_blocks_only_coverage(tmp_path: Path) -> None:
    cfg = census_config(tmp_path)
    assert "coverage" in runner.selection(cfg)
    inv = runner.inventory(cfg, tmp_path, ["calendar", "coverage"])
    assert list(inv.blocked) == ["demographics"]
    assert "county_fips.txt" in inv.blocked["demographics"]
    assert not runner.inventory(cfg, tmp_path, ["calendar"]).blocked
    layer = next(tmp_path.rglob("*.shp"))
    cfg["demographics"] = str(layer)
    assert "Choose" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]
    cfg.update(census_csv="", census_shp="")
    assert not runner.inventory(cfg, tmp_path, ["coverage"]).blocked


def test_raw_census_partial_folder_and_missing_sidecar(tmp_path: Path) -> None:
    cfg = census_config(tmp_path)
    cfg["allow_unfiltered_census"] = "true"
    for key in ("census_shp", "census_csv"):
        partial = dict(cfg, **{key: ""})
        assert key in runner.inventory(partial, tmp_path, ["coverage"]).blocked["demographics"]
    next(tmp_path.rglob("*.dbf")).unlink()
    assert "DBF" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]


@pytest.mark.parametrize("gis", ["gpd", "arcpy"])
def test_census_plan_without_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gis: str
) -> None:
    cfg = census_config(tmp_path)
    (tmp_path / "county_fips.txt").write_text("01001\n51059\n")
    available = set("pandas geopandas pyproj shapely networkx matplotlib openpyxl".split())
    if gis == "arcpy":
        available.add("arcpy")
    monkeypatch.setattr(runner, "packages", lambda _: available)
    out = tmp_path / "output"
    assert runner.run_batch(ROOT, tmp_path, cfg, ["coverage"], out, True) == 0
    run = next(out.iterdir())
    assert not (run / "census").exists()
    assert (run / "settings/county_fips.txt").read_text() == "01001\n51059\n"
    assert [r["status"] for r in summary_rows(out).values()] == ["READY", "READY"]
    audit = json.loads(
        (run / "run_summary_runlog.txt").read_text().split("# === END CONFIG ===")[-1]
    )
    cmd = audit["commands"]["census"]
    assert any(arg.endswith(f"uscensus_tiger_join_{gis}.py") for arg in cmd)
    joined = str(run / "census/joined.shp")
    if gis == "arcpy":
        assert json.loads(cmd[-1])["FIPS_TO_FILTER"] == ["01001", "51059"]
        assert json.loads(audit["commands"]["coverage"][-1])["DEMOGRAPHICS_FC"] == joined
    else:
        assert cmd[-3:] == ["--fips", "01001", "51059"]
        assert joined in audit["commands"]["coverage"]


def test_failed_census_blocks_downstream_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = census_config(tmp_path)
    cfg["allow_unfiltered_census"] = "true"
    monkeypatch.setattr(runner, "packages", lambda _: {"arcpy", "pandas"})
    calls = []

    def execute(report: runner.Report, *args: Any) -> None:
        calls.append(report.job)
        report.status = "FAILED" if report.job == "census" else "SUCCESS"

    monkeypatch.setattr(runner, "execute", execute)
    out = tmp_path / "output"
    assert runner.run_batch(ROOT, tmp_path, cfg, ["calendar", "coverage"], out, False) == 1
    assert calls == ["calendar", "census"]
    assert summary_rows(out)["coverage"]["status"] == "BLOCKED"


def test_census_requires_consistent_extracted_inputs(tmp_path: Path) -> None:
    cfg = census_config(tmp_path)
    cfg["allow_unfiltered_census"] = "true"
    root = Path(cfg["census_shp"])
    (root / "tl_2026_51_tabblock20.zip").touch()
    assert not runner.inventory(cfg, tmp_path, ["coverage"]).blocked
    (root / "tl_2026_24_tabblock20.zip").touch()
    assert "Extract" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]


def test_census_output_requires_joined_shapefile(tmp_path: Path) -> None:
    report = runner.Report("census", "READY", "")
    cmd = [sys.executable, "-c", "from pathlib import Path; Path('attributes.csv').write_text('a')"]
    runner.execute(report, cmd, tmp_path / "census", {})
    assert report.status == "FAILED"
    assert "joined.shp" in report.detail


def test_resume_coverage_checks_saved_geography(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gpd = pytest.importorskip("geopandas")
    geometry = pytest.importorskip("shapely.geometry")
    census_config(tmp_path)
    county = tmp_path / "county_fips.txt"
    county.write_text("01001\n51059\n")
    saved = tmp_path / "joined.shp"
    gpd.GeoDataFrame(
        {"GEOID20": ["010010000000001", "510590000000002"], "total_pop": [10, 20]},
        geometry=[geometry.box(0, 0, 1, 1), geometry.box(1, 0, 2, 1)],
        crs=4326,
    ).to_file(saved)
    with pytest.raises(ValueError, match="POP_TOT"):
        runner.joined_counties(saved, "arcpy")
    modules = set("pandas geopandas pyproj shapely networkx matplotlib openpyxl".split())
    monkeypatch.setattr(runner, "packages", lambda _: modules)
    monkeypatch.setattr(runner, "RESUME_COVERAGE", str(saved))
    out = tmp_path / "plan"
    args = ["--settings-dir", str(tmp_path), "--validate-only", "--output-dir", str(out)]
    assert runner.main(args) == 0
    assert list(summary_rows(out)) == ["coverage"]
    assert "01001, 51059" in summary_rows(out)["coverage"]["detail"]
    assert not list(out.rglob("census"))
    monkeypatch.setattr(runner, "RESUME_COVERAGE", "")
    county.write_text("51059\n")
    args[-1] = str(tmp_path / "mismatch")
    assert runner.main([*args, "--resume-coverage", str(saved)]) == 2
    assert "Unexpected ['01001']" in summary_rows(tmp_path / "mismatch")["coverage"]["detail"]
    saved.with_suffix(".shx").unlink()
    args[-1] = str(tmp_path / "missing")
    assert runner.main([*args, "--resume-coverage", str(saved)]) == 2
    assert "SHX" in summary_rows(tmp_path / "missing")["coverage"]["detail"]


def test_show_failed_coverage_without_warnings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = tmp_path / "coverage"
    dest.mkdir()
    log = dest / "console.log"
    log.write_text("first line\n" + "info\n" * 60 + "OSError: work layer does not exist\n")
    runner.save_summary(
        tmp_path / "run_summary.csv",
        [runner.Report("coverage", "FAILED", "Child exit 1", folder="coverage")],
    )
    runner.show_notebook_results(tmp_path)
    text = capsys.readouterr().out
    assert "OSError: work layer does not exist" in text and "first line" not in text
    assert runner.main(["--coverage-log", str(tmp_path)]) == 0
    assert "OSError: work layer does not exist" in capsys.readouterr().out


LOAD_FIXTURE = FIXTURES / "avl_apc_exports" / "mock_statistics_by_route_and_trip_dc.xlsx"


def test_sample_max_load(tmp_path: Path) -> None:
    """Exercise the aggregate fixture, GTFS ID to short name conversion and actual child."""
    before = LOAD_FIXTURE.read_bytes()
    assert runner.main(["--sample", "--only", "max_load", "--output-dir", str(tmp_path)]) == 0
    assert LOAD_FIXTURE.read_bytes() == before
    report = summary_rows(tmp_path)["max_load"]
    assert report["status"] == "SUCCESS"
    assert "7 over limit out of 10 measured trip rows. 0 unknown." in report["detail"]
    assert "max_load/load_flags.txt" in report["detail"]
    folder = next(tmp_path.glob("run_*")) / "max_load"
    log = (folder / "load_flags.txt").read_text(encoding="utf-8")
    assert "1000009" in log and "1000004" not in log
    assert "TRIPS_COUNT" in log and "TRIP_NUMBER" in log
    with next(folder.glob("*_processed.csv")).open(encoding="utf-8-sig") as handle:
        trips = list(csv.DictReader(handle))
    assert len(trips) == 10
    for row in trips:
        express = row["ROUTE_NAME"] == "20"
        assert float(row["LOAD_FACTOR_LIMIT"]) == (1.0 if express else 1.25)
        assert row["BUS_SEATS"] == "39"
        assert row["LOAD_FACTOR_VIOLATION"] == ("FALSE" if express else "TRUE")
    assert len(list(folder.glob("*.xlsx"))) == 4
    assert "['20']" in next(folder.glob("*_runlog.txt")).read_text(encoding="utf-8")


def test_max_load_selection_and_old_settings(tmp_path: Path) -> None:
    config(tmp_path)
    for name in ("input_paths", "agency_settings", "service_standards"):
        path = tmp_path / f"{name}.txt"
        path.write_text(
            re.sub(
                r"(?m)^(bus_seats|max_load_workbook|\w+_load_factor_limit) = .*\n",
                "",
                path.read_text(),
            )
        )
    cfg = runner.settings_from(tmp_path)
    assert cfg["bus_seats"] == "39"
    assert "max_load" not in runner.selection(cfg)
    assert runner.main(run_args(tmp_path, "--only", "max_load", "--validate-only")) == 2
    assert "max_load_workbook" in summary_rows(tmp_path)["max_load"]["detail"]
    cfg["max_load_workbook"] = str(LOAD_FIXTURE)
    jobs = runner.selection(cfg)
    assert "max_load" in jobs and "ridership" not in jobs and "otp" not in jobs
    cfg["exclude"] = "max_load"
    assert "max_load" not in runner.selection(cfg)
    assert runner.selection(cfg, "max_load") == ["max_load"]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("bus_seats", "0"),
        ("bus_seats", "2.5"),
        ("express_load_factor_limit", "nan"),
        ("local_load_factor_limit", "inf"),
        ("local_load_factor_limit", "-1"),
    ],
)
def test_bad_load_settings_are_isolated(tmp_path: Path, name: str, value: str) -> None:
    cfg = config(tmp_path)
    cfg[name] = value
    problems = runner.setting_problems(cfg)
    assert set(problems) == {"max_load"}
    assert name in problems["max_load"]


def test_mixed_service_class_cannot_share_a_short_name(tmp_path: Path) -> None:
    config(tmp_path)
    edit(tmp_path, "input_paths", "gtfs", str(tiny_feed(tmp_path)))
    edit(tmp_path, "input_paths", "max_load_workbook", str(LOAD_FIXTURE))
    edit(tmp_path, "agency_settings", "route_key", "route_id")
    (tmp_path / "express_routes.txt").write_text("R1\n")
    assert runner.main(run_args(tmp_path, "--only", "calendar,max_load", "--validate-only")) == 2
    rows = summary_rows(tmp_path)
    assert rows["calendar"]["status"] == "READY"
    assert rows["max_load"]["status"] == "BLOCKED"
    assert "express_routes.txt" in rows["max_load"]["detail"]


def test_load_alerts_and_unknowns(tmp_path: Path) -> None:
    """Apply agency overrides to a prepared month without TIDES and respect exclusions."""
    from openpyxl import load_workbook

    config(tmp_path)
    book = load_workbook(LOAD_FIXTURE)
    sheet = book.worksheets[0]
    # Three local and three express trips. Exclude the remaining route.
    for row, value in enumerate((60, 60.01, None, 40, 40.01, 0), 2):
        sheet[f"O{row}"].value = value
    book.save(tmp_path / "month.xlsx")
    edit(tmp_path, "input_paths", "max_load_workbook", "month.xlsx")
    edit(tmp_path, "agency_settings", "bus_seats", "50")
    edit(tmp_path, "service_standards", "express_load_factor_limit", "0.8")
    edit(tmp_path, "service_standards", "local_load_factor_limit", "1.2")
    (tmp_path / "express_routes.txt").write_text("20 # express\n")
    (tmp_path / "non_revenue_routes.txt").write_text("DC_R30\n")
    assert runner.main(run_args(tmp_path, "--only", "max_load")) == 0
    report = summary_rows(tmp_path)["max_load"]
    assert report["status"] == "SUCCESS"
    assert "2 over limit out of 5 measured trip rows. 1 unknown." in report["detail"]
    folder = next(tmp_path.glob("runs/run_*/max_load"))
    over, unknown = (folder / "load_flags.txt").read_text().split("1 trip(s) have no MAX_LOAD")
    assert "1000002" in over and "1000005" in over
    assert "1000003" in unknown and "1000003" not in over
    assert not (folder / "30.xlsx").exists()
    assert "Seats: 50" in (folder / "month_processed_runlog.txt").read_text()


@pytest.mark.parametrize("validate", [True, False])
def test_invalid_workbook_blocks_only_max_load(tmp_path: Path, validate: bool) -> None:
    from openpyxl import load_workbook

    config(tmp_path)
    book = load_workbook(LOAD_FIXTURE)
    book.create_sheet("Totals")
    book.save(tmp_path / "month.xlsx")
    edit(tmp_path, "input_paths", "max_load_workbook", "month.xlsx")
    args = run_args(tmp_path, "--only", "calendar,max_load")
    assert runner.main([*args, "--validate-only"] if validate else args) == 2
    rows = summary_rows(tmp_path)
    assert rows["calendar"]["status"] == ("READY" if validate else "SUCCESS")
    assert rows["max_load"]["status"] == "BLOCKED"
    assert "one detail sheet" in rows["max_load"]["detail"]
    assert not list(tmp_path.rglob("*_processed.xlsx"))


def test_validate_max_load_does_not_export_trips(tmp_path: Path) -> None:
    config(tmp_path)
    edit(tmp_path, "input_paths", "max_load_workbook", str(LOAD_FIXTURE))
    args = run_args(tmp_path, "--only", "max_load", "--validate-only")
    assert runner.main(args) == 0
    assert summary_rows(tmp_path)["max_load"]["status"] == "READY"
    assert not list(tmp_path.rglob("*_processed.*"))
    assert not list(tmp_path.rglob("load_flags.txt"))
    (tmp_path / "express_routes.txt").write_text("missing_route\n")
    assert runner.main([*args, "--output-dir", str(tmp_path / "retry")]) == 2
    assert "missing_route" in summary_rows(tmp_path / "retry")["max_load"]["detail"]


@pytest.mark.parametrize("key", runner.TITLE_VI_THRESHOLDS)
def test_title_vi_thresholds(tmp_path: Path, key: str) -> None:
    runner.templates(tmp_path)
    profile = tmp_path / "agency_settings.txt"
    original = profile.read_text()
    for suffix in ("", f"{key} =\n"):
        profile.write_text(original + suffix)
        cfg = runner.read_settings(tmp_path, ["agency_settings"])
        assert runner.title_vi_threshold_met(cfg, key, 100) is None

    profile.write_text(original + f"{key} = 12.5\n")
    cfg = runner.read_settings(tmp_path, ["agency_settings"])
    assert runner.title_vi_threshold_met(cfg, key, 12.5) is True
    assert runner.title_vi_threshold_met(cfg, key, 12.49) is False
    assert runner.title_vi_threshold_met(cfg, key, -13) is (key == "major_service_change_pct")
    assert all(not cfg[k] for k in runner.TITLE_VI_THRESHOLDS if k != key)
    with pytest.raises(ValueError, match="finite"):
        runner.title_vi_threshold_met(cfg, key, float("nan"))

    for bad in ("0", "-1", "100.1", "nan", "inf", "10%"):
        profile.write_text(original + f"{key} = {bad}\n")
        with pytest.raises(ValueError, match=key):
            runner.read_settings(tmp_path, ["agency_settings"])


def test_coverage_geopackage(tmp_path: Path) -> None:
    """Check layer selection before launching a GIS process."""
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    cfg = config(tmp_path)
    package = tmp_path / "joined.gpkg"
    cfg["demographics"] = str(package)
    assert "GeoPackage" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]
    assert not package.exists()
    frame = gpd.GeoDataFrame({"total_pop": [8]}, geometry=[box(-78, 38, -76, 40)], crs=4326)
    frame.to_file(package, layer="one", index=False)
    inv = runner.inventory(cfg, tmp_path, ["coverage"])
    assert not inv.blocked
    assert "layer: one" in inv.notes["demographics"]
    args, _ = runner.arguments("coverage", cfg, inv, tmp_path, tmp_path, "gpd")
    assert args[args.index("--demographics-shp") + 1] == str(package)
    frame.to_file(package, layer="two", index=False)
    inv = runner.inventory(cfg, tmp_path, ["calendar", "coverage"])
    assert list(inv.blocked) == ["demographics"]
    assert "exactly one polygon" in inv.blocked["demographics"]


def test_coverage_acs_preflight(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    folder = tmp_path / "acs"
    folder.mkdir()
    cfg.update(demographics=str(folder), title_vi_acs_end_year="2022", gis_backend="gpd")
    assert "coverage" in runner.selection(cfg)
    assert "B03002" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]
    (folder / "ACSDT5Y2022.B03002_download.zip").touch()
    layer = folder / "tl_2021_11_bg.zip"
    layer.touch()
    assert "2022 TIGER" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]
    layer.rename(folder / "tl_2022_11_bg.zip")
    assert not runner.inventory(cfg, tmp_path, ["coverage"]).blocked
    cfg["title_vi_acs_end_year"] = "2023"
    assert "ACSDT5Y2023" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]
    cfg["census_csv"] = str(tmp_path)
    assert "Choose" in runner.inventory(cfg, tmp_path, ["coverage"]).blocked["demographics"]


def test_coverage_acs_end_to_end(tmp_path: Path) -> None:
    """Use only native block-group counts and leave unrelated metrics unavailable."""
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import box

    cfg = config(tmp_path)
    folder = tmp_path / "Census data"
    folder.mkdir()
    cfg.update(demographics=str(folder), gis_backend="gpd")
    groups = gpd.GeoDataFrame(
        {"GEOID": ["110010001001", "110010001002"]},
        geometry=[box(-78, 38, -77, 40), box(-77, 38, -76, 40)],
        crs=4326,
    )
    groups.to_file(folder / "tl_2023_11_bg.shp", index=False)
    table = folder / "ACSDT5Y2023.B03002-Data.csv"
    table.write_text(
        "GEO_ID,B03002_001E,B03002_003E\n1500000US110010001001,120,100\n1500000US110010001002,90,10\n"
    )
    out = tmp_path / "output"
    assert runner.run_batch(ROOT, tmp_path, cfg, ["coverage"], out, False) == 0
    assert [r["status"] for r in summary_rows(out).values()] == ["SUCCESS", "SUCCESS"]
    joined = gpd.read_file(next(out.glob("*/census/joined.shp"))).set_index("GEOID")
    assert joined["minority"].to_dict() == {"110010001001": 20, "110010001002": 80}
    assert "total_hh" not in joined
    # Verify the ArcPy staging schema without requiring ArcGIS on the CI host.
    arc_dest = tmp_path / "arc"
    cmd = runner.acs_command(ROOT, dict(cfg, gis_backend="arcpy"), sys.executable, arc_dest)
    report = runner.Report("census", "READY", "")
    runner.execute(report, cmd, arc_dest, cfg)
    assert report.status == "SUCCESS"
    arc = gpd.read_file(arc_dest / "joined.shp").set_index("GEOID")
    assert arc["MINOR_CNT"].to_dict() == joined["minority"].to_dict()
    assert arc["POP_TOT"].to_dict() == joined["total_pop"].to_dict()
    assert "total_pop" not in arc
    table.write_text(table.read_text() + "1500000US110010001002,90,10\n")
    bad = tmp_path / "bad"
    assert runner.run_batch(ROOT, tmp_path, cfg, ["coverage"], bad, False) == 1
    assert [r["status"] for r in summary_rows(bad).values()] == ["FAILED", "BLOCKED"]
