"""Verify reporting windows and representative service with small artificial feeds."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

import run_planning_tools as runner

ROOT = Path(__file__).resolve().parents[1]


def seasonal_feed(tmp: Path) -> Path:
    """Run two winter trips and six summer trips, with two January exceptions."""
    path = tmp / "feed"
    shutil.copytree(ROOT / "tests/fixtures/gtfs/gtfs_split_weekday", path)
    (path / "calendar.txt").write_text(
        "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
        "MON,1,1,1,1,1,0,0,20260101,20260210\n"
        "TWR,1,1,1,1,1,0,0,20260211,20261231\n"
        "SUN,0,0,0,0,0,0,1,20260101,20261231\n"
    )
    (path / "calendar_dates.txt").write_text(
        "service_id,date,exception_type\nMON,20260115,2\nTWR,20260115,1\n"
    )
    trips = (path / "trips.txt").read_text().splitlines()
    (path / "trips.txt").write_text(
        "\n".join(
            [trips[0]]
            + [
                r
                for r in trips[1:]
                if r.split(",")[2][0] in "TU" or r.split(",")[2] in {"M1", "M2"}
            ]
        )
        + "\n"
    )
    keep = {line.split(",")[2] for line in (path / "trips.txt").read_text().splitlines()}
    stops = path / "stop_times.txt"
    stops.write_text(
        "".join(line for line in stops.read_text().splitlines(True) if line.split(",")[0] in keep)
    )
    return path


def records(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def batch(tmp: Path, start: str, end: str, jobs: list[str], status: int = 0) -> Path:
    runner.templates(tmp)
    (tmp / "holidays.txt").write_text("2026-01-01\n")
    feed = seasonal_feed(tmp)
    inputs = tmp / "input_paths.txt"
    inputs.write_text(inputs.read_text().replace("gtfs = ", f"gtfs = {feed}", 1))
    cfg = runner.settings_from(tmp)
    cfg.update(period_start=start, period_end=end)
    out = tmp / "results"
    assert runner.run_batch(ROOT, tmp, cfg, jobs, out, False) == status
    run = next(out.glob("run_*"))
    assert (run / "run_scope_runlog.txt").exists()
    assert all(r["scope_file"] == "run_scope.csv" for r in records(run / "run_summary.csv"))
    return run


def test_january_differs_from_summer(tmp_path: Path) -> None:
    run = batch(tmp_path, "2026-01-01", "2026-01-31", ["calendar", "headways"])
    scope = records(run / "run_scope.csv")
    snapshots = [r for r in scope if r["day_type"] == "weekday"]
    assert len(snapshots) == 2
    assert len({r["representative_date"] for r in snapshots}) == 1
    assert all(r["representative_date"].startswith("2026-01-") for r in snapshots)
    assert all(r["service_ids"] == "MON" and r["service_patterns"] == "2" for r in snapshots)
    assert all(r["candidate_dates"] == "21" and r["gtfs"] == "feed" for r in snapshots)
    assert any(r["scope"] == "full feed" and r["end"] == "2026-12-31" for r in scope)
    calendar = records(run / "calendar/calendar_day_type_summary.csv")
    assert calendar[0]["representative_date"] == snapshots[0]["representative_date"]
    assert calendar[1]["representative_date"] == ""
    assert records(run / "headways/weekday_headways.csv")[0]["trip_count"] == "2"


def test_change_month_and_headways_alone(tmp_path: Path) -> None:
    run = batch(tmp_path, "2026-02-01", "2026-02-28", ["headways"])
    (row,) = records(run / "run_scope.csv")
    assert row["service_ids"] == "TWR" and row["service_patterns"] == "2"
    assert row["representative_date"] >= "2026-02-11"
    assert records(run / "headways/weekday_headways.csv")[0]["trip_count"] == "6"


def test_only_holiday_does_not_fall_back(tmp_path: Path) -> None:
    run = batch(tmp_path, "2026-01-01", "2026-01-01", ["calendar", "headways"], 2)
    scope = records(run / "run_scope.csv")
    row = next(r for r in scope if r["job"] == "headways")
    assert row["status"] == "BLOCKED" and row["representative_date"] == ""
    assert "No eligible" in row["detail"]
    assert not (run / "headways/weekday_headways.csv").exists()
    assert (run / "calendar/calendar_service_summary.csv").is_file()


def test_no_period_retains_feed_wide_selection(tmp_path: Path) -> None:
    run = batch(tmp_path, "", "", ["calendar", "headways"])
    day = records(run / "calendar/calendar_day_type_summary.csv")[0]
    assert day["service_ids"] == "TWR"
    assert records(run / "headways/weekday_headways.csv")[0]["trip_count"] == "6"
    row = next(r for r in records(run / "run_scope.csv") if r["job"] == "headways")
    assert row["representative_date"] == day["representative_date"]


def test_external_dates_and_filtered_service(tmp_path: Path) -> None:
    inv = runner.Inventory(runner.Feed(span=("20260101", "20261231")))
    (tmp_path / "run_summary_runlog.txt").touch()
    cfg = dict(
        period_start="2026-01-01",
        period_end="2026-01-31",
        gtfs="feed.zip",
        coverage_service_ids="wk,sa",
        max_load_workbook="routes.xlsx",
        ntd_workbook="month.xlsx",
    )
    reports = [
        runner.Report(k, "READY", "") for k in ["max_load", "ntd", "coverage", "interlining"]
    ]
    runner.save_scope(tmp_path, reports, cfg, inv)
    scope = {r["job"]: r for r in records(tmp_path / "run_scope.csv")}
    assert scope["max_load"]["start"] == scope["max_load"]["end"] == ""
    assert scope["max_load"]["source"] == "routes.xlsx"
    assert scope["coverage"]["service_ids"] == "wk,sa"
    assert scope["ntd"]["end"] == "2026-01-31"
    assert scope["interlining"]["end"] == "2026-12-31"


def test_signup_has_its_own_window(tmp_path: Path) -> None:
    inv = runner.Inventory(runner.Feed(span=("20260101", "20261231")))
    (tmp_path / "run_summary_runlog.txt").touch()
    cfg = dict(
        gtfs="feed.zip",
        period_start="2026-10-01",
        period_end="2026-10-31",
        ridecheck_folder="data/2026_JUN",
    )
    job = runner.Report("ridecheck", "SUCCESS", "")
    runner.save_scope(tmp_path, [job], cfg, inv)
    (row,) = records(tmp_path / "run_scope.csv")
    assert row["start"] == row["end"] == ""
    assert row["scope"] == "signup" and row["source"] == "2026_JUN"
    assert "unconfirmed" in row["detail"]
    cfg.update(ridecheck_start_date="2026-06-29", ridecheck_end_date="2026-11-01")
    runner.save_scope(tmp_path, [job], cfg, inv)
    (row,) = records(tmp_path / "run_scope.csv")
    assert (row["start"], row["end"]) == ("2026-06-29", "2026-11-01")
    assert row["requested_start"] == "2026-10-01"


def test_calendar_headways_and_profile_share_january(tmp_path: Path) -> None:
    runner.templates(tmp_path, sample=True)
    cfg = runner.settings_from(tmp_path)
    cfg.update(
        gtfs=str(ROOT / "sample_data/gtfs/current/dc_2026.zip"),
        tods="",
        period_start="2026-01-01",
        period_end="2026-01-31",
    )
    out = tmp_path / "results"
    jobs = ["calendar", "headways", "hours", "route_profile"]
    assert runner.run_batch(ROOT, tmp_path, cfg, jobs, out, False) == 0
    run = next(out.glob("run_*"))
    snapshots = [r for r in records(run / "run_scope.csv") if r["day_type"] == "weekday"]
    assert {r["job"] for r in snapshots} == {"calendar", "headways", "route_profile"}
    hours = [r for r in records(run / "run_scope.csv") if r["job"] == "hours"]
    assert any(r["scope"] == "period" and r["end"] == "2026-01-31" for r in hours)
    assert any(r["scope"] == "full feed" and r["end"] == "2026-12-31" for r in hours)
    assert len({r["representative_date"] for r in snapshots}) == 1
    assert snapshots[0]["representative_date"].startswith("2026-01-")
    assert all(r["service_ids"] == "weekday" for r in snapshots)
    profile = records(run / "route_profile/typical_service.csv")
    assert all(r["Representative date"].startswith("2026-01-") for r in profile)


def test_validation_does_not_infer_workbook_or_observation_dates(tmp_path: Path) -> None:
    inv = runner.Inventory(runner.Feed(span=("20260101", "20261231")))
    (tmp_path / "run_summary_runlog.txt").touch()
    cfg = dict(period_start="", period_end="", gtfs="feed.zip", max_load_workbook="profile.xlsx")
    reports = [runner.Report(job, "READY", "") for job in ("otp", "max_load")]
    runner.save_scope(tmp_path, reports, cfg, inv)
    assert all(r["start"] == r["end"] == "" for r in records(tmp_path / "run_scope.csv"))
    folder = tmp_path / "otp"
    folder.mkdir()
    (folder / "date_classification.csv").write_text(
        "service_date,day_type,excluded,gtfs_services\n"
        "2026-01-01,Holiday,True,H\n2026-01-02,Weekday,False,A;B\n"
    )
    reports[0].status = "SUCCESS"
    runner.save_scope(tmp_path, reports, cfg, inv)
    otp, workbook = records(tmp_path / "run_scope.csv")
    assert otp["start"] == otp["end"] == "2026-01-02"
    assert otp["service_ids"] == "A; B" and otp["day_type"] == "Weekday"
    assert "differs" in otp["detail"]
    assert workbook["start"] == workbook["end"] == ""
