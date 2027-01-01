"""Observation and readiness checks on the monthly OTP comparison."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

import run_planning_tools as runner


def targets(folder: Path) -> dict:
    with (folder / "otp_target.csv").open(encoding="utf-8-sig") as handle:
        return {(r["route_id"], r["day_type"]): r for r in csv.DictReader(handle)}


def test_sample_evidence(tmp_path: Path) -> None:
    pytest.importorskip("matplotlib")
    args = ["--sample", "--only", "tides_qaqc,otp", "--output-dir", str(tmp_path)]
    assert runner.main(args) == 0
    scores = targets(next(tmp_path.glob("run_*/otp")))
    row = scores["DC_R30", "Weekday"]
    assert (row["on_time"], row["evaluated"], row["otp_pct"]) == ("42", "46", "91.3043")
    assert (row["result"], row["readiness"], row["assessment"]) == ("MET", "REVIEW", "WITHHELD")
    assert (row["scheduled_trips"], row["recorded_trips"], row["canceled_trips"]) == (
        "3392",
        "24",
        "1",
    )
    assert (row["trips_with_scores"], row["expected_timepoints"], row["linked_timepoints"]) == (
        "23",
        "6782",
        "46",
    )
    assert (row["qa_all_days_scheduled"], row["qa_all_days_recorded"]) == ("4052", "42")
    missing = [r for (route, _), r in scores.items() if route == "DC_R40"]
    assert sum(int(r["scheduled_trips"]) for r in missing) == 2110
    assert all(r["recorded_trips"] == r["canceled_trips"] == "0" for r in missing)
    assert all(r["readiness"] == "UNAVAILABLE" and r["result"] == "NO DATA" for r in missing)
    system = scores["", "Weekday"]
    routes = [r for (route, day), r in scores.items() if route and day == "Weekday"]
    for field in (
        "scheduled_trips",
        "recorded_trips",
        "on_time",
        "evaluated",
        "expected_timepoints",
    ):
        assert int(system[field]) == sum(int(r[field]) for r in routes)
    assert system["assessment"] == "WITHHELD" and "without scored calls" in system["reason"]


def test_assessment_requires_matching_evidence(tmp_path: Path) -> None:
    dest, qa = tmp_path / "otp", tmp_path / "tides_qaqc"
    qa.mkdir()
    (dest / "otp").mkdir(parents=True)
    for level, route in (("route", "01"), ("system", "")):
        (dest / "otp" / f"otp_by_{level}.csv").write_text(
            f"route_id,day_type,on_time,evaluated,trips_observed\n{route},Holiday,17,20,4\n"
        )
    (dest / "trip_coverage.csv").write_text(
        "route_id,day_type,days_scheduled,days_recorded,days_canceled\n01,Holiday,4,4,0\n"
    )
    (dest / "date_classification.csv").write_text(
        "service_date,day_type,excluded\n2026-01-05,Holiday,False\n2026-01-06,Holiday,True\n"
    )
    summary = tmp_path / "run_summary.csv"
    summary.write_text("job,status\ntides_qaqc,SUCCESS\n")
    (qa / "analysis_readiness.csv").write_text("route_id,otp,scheduled,recorded\n01,PASS,8,8\n")
    (qa / "route_date.csv").write_text(
        "route_id,service_date,scheduled,explicit_points\n01,2026-01-05,4,20\n01,2026-01-06,4,20\n"
    )
    avl = qa / "avl_coverage.csv"
    avl.write_text(
        "service_date,level,route_id,expected,observed,avl_flag\n"
        "2026-01-05,route,01,20,20,OK\n2026-01-06,route,01,20,0,NO_OBSERVATIONS\n"
    )
    runner.scorecard(dest, 85)
    for row in targets(dest).values():
        assert row["assessment"] == "MET" and row["readiness"] == "PASS"
        assert row["expected_timepoints"] == "20"
    avl.write_text(avl.read_text().replace("20,20,OK", "20,5,LOW_COVERAGE"))
    runner.scorecard(dest, 85)
    assert all(row["readiness"] == "REVIEW" for row in targets(dest).values())
    avl.write_text(avl.read_text().replace("2026-01-05", "2025-01-05"))
    runner.scorecard(dest, 85)
    assert all(row["expected_timepoints"] == "" for row in targets(dest).values())
    summary.write_text("job,status\ntides_qaqc,FAILED\n")
    runner.scorecard(dest, 85)
    for row in targets(dest).values():
        assert row["readiness"] == "UNCHECKED" and row["assessment"] == "WITHHELD"
        assert row["result"] == "MET" and row["qa_all_days_recorded"] == ""
