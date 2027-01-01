import csv
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

import planning_ridecheck as adapter
import run_planning_tools as runner

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures"
LOAD = ["ROUTE_NAME", "TRIP_START_TIME", "MAX_LOAD", "ALL_RECORDS_MAX_LOAD", "TRIPS_COUNT"]
USAGE = ["ROUTE_NAME", "STOP_ID", "XBOARDINGS", "XALIGHTINGS"]
TRIPS = ["ROUTE_NAME", "TRIP_START_TIME", "PASSENGERS_ON", "PASSENGERS_OFF"]


def save(path: Path, *rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    w = Workbook()
    for row in rows:
        w.active.append(row)
    w.save(path)


def project(folder: Path, facilities: bool = False) -> dict:
    runner.templates(folder)
    source = FIX / "gtfs" / ("gtfs_basic" if facilities else "mock_gtfs_dc.zip")
    p = folder / "input_paths.txt"
    p.write_text(
        p.read_text()
        .replace("gtfs = ", f"gtfs = {source}", 1)
        .replace('ridecheck_folder = ""', "ridecheck_folder = 2026_JUN")
    )
    cfg = runner.settings_from(folder)
    cfg.update(period_start="2026-01-01", period_end="2026-01-31", ridecheck_units="daily_average")
    if facilities:
        cfg.update(
            stop_amenities=str(FIX / "stop_amenities/stop_amenities.txt"),
            ridecheck_start_date=cfg["period_start"],
            ridecheck_end_date=cfg["period_end"],
            ridecheck_stop_flags="true",
        )
    return cfg


def batch(
    folder: Path, cfg: dict, jobs: list[str], expected: int = 0, validate: bool = False
) -> Path:
    target = folder / "runs"
    code = runner.run_batch(ROOT, folder, cfg, jobs, target, validate)
    run = next(target.glob("run_*"))
    assert code == expected, (run / "run_summary.csv").read_text(encoding="utf-8-sig")
    return run


def test_selection_and_legacy_settings(tmp_path: Path) -> None:
    cfg = project(tmp_path)
    assert "ridecheck" in runner.selection(cfg) and "ridership" not in runner.selection(cfg)
    p = tmp_path / "input_paths.txt"
    p.write_text(p.read_text().replace("ridecheck_folder = 2026_JUN", ""))
    assert "ridecheck" not in runner.selection(runner.settings_from(tmp_path))


def test_profile_uses_only_matching_routes(tmp_path: Path) -> None:
    cfg = project(tmp_path)
    source = Path(cfg["ridecheck_folder"])
    save(
        source / "holiday" / "statistics_by_route_and_trip.xlsx",
        LOAD,
        ["20", "08:00", 39.0, 60, 5],
        ["20", "09:00", 39.001, 60, 4],
        ["20", "10:00", None, None, 0],
        ["10", "13:15", 40, 66, 2],
    )
    save(
        source / "holiday" / "ridership_by_route_and_trip.xlsx",
        TRIPS,
        ["20", "08:00", 8, 3],
        ["30", "09:00", 1, 2],
        ["no match", "09:00", 12, 12],
    )
    (tmp_path / "express_routes.txt").write_text("DC_R20\n")
    (tmp_path / "non_revenue_routes.txt").write_text("DC_R30\n")
    run = batch(tmp_path, cfg, ["ridecheck", "route_profile"])
    rc = run / "ridecheck"
    assert {r["match"] for r in adapter.read(rc, "route_matches")} == {
        "matched",
        "unmatched",
        "excluded",
    }
    checks = adapter.read(rc, "load_checks")
    assert {r["LOAD_FACTOR_VIOLATION"] for r in checks} == {"TRUE", "FALSE", "UNKNOWN"}
    profile = run / "route_profile"
    with (profile / "routes.csv").open(encoding="utf-8-sig") as f:
        assert all(
            r["Weekday boardings"] == r["NTD avg weekday boardings"] == ""
            for r in csv.DictReader(f)
        )
    w = load_workbook(profile / "route_profile.xlsx", read_only=True)
    try:
        sheet = iter(w["Ridecheck"].values)
        headers = next(sheet)
        rows = [dict(zip(headers, r)) for r in sheet]
    finally:
        w.close()
    a, b = sorted(rows, key=lambda r: r["Route"])
    assert (a["Above limit"], b["Above limit"]) == (0, 1)
    assert b["Measured loads"] == 2 and b["Load rows"] == 3 and b["Highest observation"] == 60
    assert b["Start"] == "Unconfirmed" and b["Boardings"] == 8 and b["Day type"] == "holiday"
    assert not (rc / "stop_ridership.csv").exists()


def test_partial_retains_valid_days(tmp_path: Path) -> None:
    cfg = project(tmp_path)
    source = Path(cfg["ridecheck_folder"])
    save(source / "stop_usage_by_stop_id" / "SUN" / "bad.xlsx", USAGE, ["10", "X", -123, 2])
    save(source / "stop_usage_by_stop_id" / "SAT" / "ok.xlsx", USAGE, ["10", "Y", 0, 2])
    run = batch(tmp_path, cfg, ["ridecheck", "route_profile"], 2)
    assert [r["status"] for r in adapter.read(run, "run_summary")] == ["PARTIAL", "SUCCESS"]
    (record,) = adapter.read(run / "route_profile", "ridecheck")
    assert record["Day type"] == "saturday" and float(record["Boardings"]) == 0
    assert "bad.xlsx" in (run / "ridecheck/console.log").read_text()


@pytest.mark.parametrize("validate", [True, False])
def test_same_run_stop_check(tmp_path: Path, validate: bool) -> None:
    cfg = project(tmp_path, True)
    save(
        Path(cfg["ridecheck_folder"]) / "weekday" / "stop_usage_by_stop_id.xlsx",
        USAGE,
        ["R1", "1001", 4, 1],
        ["R2", "1001", 7, 2],
        ["R1", "1002", None, 0],
        ["R2", "1002", 5, 0],
        ["R1", "1003", 0, 1],
    )
    run = batch(tmp_path, cfg, ["ridecheck", "stop_flags"], validate=validate)
    assert all(
        r["status"] == ("READY" if validate else "SUCCESS")
        for r in adapter.read(run, "run_summary")
    )
    if validate:
        assert {p.name for p in (run / "ridecheck").glob("*.csv")} == {
            "inventory.csv",
            "route_matches.csv",
        }
    else:
        assert adapter.read(run / "ridecheck", "stop_ridership") == [
            {"stop_code": "1001", "average_weekday_boardings": "11.0"},
            {"stop_code": "1003", "average_weekday_boardings": "0.0"},
        ]


@pytest.mark.parametrize(
    "override",
    [
        {"ridecheck_units": "period_total"},
        {"ridecheck_start_date": "2025-12-15"},
        {"stop_ridership": "other.csv"},
        {"ridecheck_start_date": "", "ridecheck_end_date": ""},
    ],
)
def test_stop_threshold_guards(tmp_path: Path, override: dict) -> None:
    cfg = project(tmp_path, True)
    cfg.update(override, _ridecheck_stops="future.csv")
    inv = runner.inventory(cfg, tmp_path, ["ridecheck", "stop_flags"])
    assert "stop_ridership" in inv.blocked and "_ridecheck_metric" not in cfg


def test_ambiguous_route_mapping(tmp_path: Path) -> None:
    (tmp_path / "routes.txt").write_text("route_id,route_short_name\n10,R\n20,10\n30,Other\n")
    cfg = {"gtfs": str(tmp_path), "route_key": "auto", "excluded": []}
    rows = [dict(route=r, day_type="sunday") for r in ("10", "30", "Other", "R", "0010")]
    assert adapter.match_routes(rows, cfg) == {("sunday", "R"): "10"}
    assert [r["match"] for r in rows] == [
        "ambiguous",
        "multiple labels",
        "multiple labels",
        "matched",
        "unmatched",
    ]


def test_stop_filter_blocks_unmapped_inputs_only(tmp_path: Path) -> None:
    cfg = project(tmp_path, True)
    save(
        Path(cfg["ridecheck_folder"]) / "weekday" / "stop_usage_by_stop_id.xlsx",
        USAGE,
        ["R1", "1001", 11, 1],
        ["R1", "UNKNOWN", 22, 1],
    )
    run = batch(tmp_path, cfg, ["ridecheck", "stop_flags"], 2)
    a, b = adapter.read(run, "run_summary")
    assert a["status"] == "SUCCESS" and b["status"] == "BLOCKED"
    assert "UNKNOWN" in b["detail"] and not (run / "ridecheck/stop_ridership.csv").exists()


@pytest.mark.parametrize("units", ["daily_average", "unconfirmed"])
def test_hour_summaries_keep_missing_counts_and_units(tmp_path: Path, units: str) -> None:
    data = [
        {
            "label": "feed",
            "period_type": "signup",
            "start_date": "",
            "end_date": "",
            "units": units,
            "route": "A",
            "direction": "in",
            "start_time": time,
            "boardings": b,
            "alightings": a,
        }
        for time, b, a in (("08:04", 2, 2), ("08:55", 3, None), ("09:00", 0, 0))
    ]
    adapter.converter.write_table(tmp_path, "trips_weekday", data, "settings")
    adapter.by_hour(tmp_path, {("weekday", "A"): "007"}, "test")
    a, b = adapter.read(tmp_path, "trips_by_hour")
    assert a["start_hour"] == "08" and a["route_id"] == "007" and a["alightings"] == ""
    assert a["boardings"] == ("5.0" if units == "daily_average" else "")
    assert b["boardings"] == ("0.0" if units == "daily_average" else "")


def test_auto_skips_only_tides_ridership_without_apc(tmp_path: Path) -> None:
    cfg = project(tmp_path)
    rides = Path(cfg["ridecheck_folder"])
    save(rides / "weekday" / "ridership_by_route_and_trip.xlsx", TRIPS, ["10", "08:15", 42, 39])
    sample = ROOT / "sample_data"
    visits = tmp_path / "stop_visits.csv"
    with (
        (sample / "tides/stop_visits.csv").open(encoding="utf-8-sig") as src,
        visits.open("w", encoding="utf-8", newline="") as dest,
    ):
        reader = csv.DictReader(src)
        fields = [
            name
            for name in reader.fieldnames or []
            if not name.startswith(("boarding_", "alighting_", "departure_load"))
        ]
        writer = csv.DictWriter(dest, fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(reader)
    cfg.update(
        stop_visits=str(visits),
        trips_performed=str(sample / "tides/trips_performed.csv"),
        ntd_workbook=str(sample / "ntd/ntd_ridership_by_route_2026_01_jan.xlsx"),
        include="route_profile",
        exclude="calendar,headways,hours,route_stops,interlining",
    )
    run = batch(tmp_path, cfg, runner.selection(cfg))
    status = {r["job"]: r["status"] for r in adapter.read(run, "run_summary")}
    assert status["ridership"] == "SKIPPED"
    assert all(
        status[k] == "SUCCESS" for k in ("ridecheck", "otp", "tides_qaqc", "ntd", "route_profile")
    )
    rows = adapter.read(run / "route_profile", "routes")
    assert all(not r["Weekday boardings"] for r in rows)
    assert any(r["NTD avg weekday boardings"] for r in rows)
    (row,) = adapter.read(run / "route_profile", "ridecheck")
    assert float(row["Boardings"]) == 42 and row["Start"] == "Unconfirmed"
