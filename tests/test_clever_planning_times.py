"""Verify the planning clock from paired reports in CSV and Parquet."""

from pathlib import Path

import pandas as pd
import pytest

from scripts.conversion_tools import clever_to_tides as converter


def reports(folder: Path) -> list[str]:
    raw = folder / "raw"
    raw.mkdir()
    (raw / "runtime.csv").write_text(
        "Route,Trip Type,Direction,Block,TripID,Vehicle,Scheduled Start Time,"
        "Scheduled Finish Time,Actual Start Time,Actual Finish Time\n"
        "R,Revenue,E,B,1,V,1/31/2026 23:45,2/1/2026 00:30,1/31/2026 23:15,2/1/2026 00:34\n"
        "R,Revenue,E,B,2,V,2/1/2026 09:00,2/1/2026 09:30,2/1/2026 08:52,2/1/2026 09:33\n"
        "R,Revenue,E,B,3,V,2/1/2026 10:00,2/1/2026 10:30,2/1/2026 09:51,2/1/2026 10:31\n"
        "R,Revenue,E,B,4,V,2/1/2026 11:00,2/1/2026 11:30,2/1/2026 11:01,2/1/2026 11:31\n",
        encoding="utf-8",
    )
    (raw / "events.csv").write_text(
        "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Scheduled Passing Time,"
        "Arrival Time,Departure Time,Actual Time\n"
        # Out of order. Both terminal calls have dwell. Arrival crosses midnight.
        "1/31/2026,1,R,V,2,C,2/1/2026 00:30,2/1/2026 00:31,2/1/2026 00:34,2/1/2026 00:31\n"
        "1/31/2026,1,R,V,1,A,1/31/2026 23:45,1/31/2026 23:40,1/31/2026 23:46,1/31/2026 23:46\n"
        # Generic Actual Time is not a direct departure.
        "2/1/2026,2,R,V,1,A,2/1/2026 09:00,2/1/2026 08:58,,2/1/2026 09:01\n"
        "2/1/2026,2,R,V,2,C,2/1/2026 09:30,2/1/2026 09:31,2/1/2026 09:32,\n"
        # Sequence 2 is the last reported visit but is an intermediate stop.
        "2/1/2026,3,R,V,1,A,2/1/2026 10:00,2/1/2026 09:57,2/1/2026 10:02,\n"
        "2/1/2026,3,R,V,2,B,2/1/2026 10:15,2/1/2026 10:16,2/1/2026 10:17,\n"
        # Correct dates and trip token, wrong vehicle.
        "2/1/2026,4,R,W,1,A,2/1/2026 11:00,2/1/2026 11:00,2/1/2026 11:01,\n",
        encoding="utf-8",
    )
    return ["--csv", "--folder", str(raw), "--output", str(folder / "out")]


def test_planning_times_round_trip(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    out = tmp_path / "out"
    assert converter.main([*reports(tmp_path), "--parquet", "--no-by-month"]) == 0
    trips = pd.read_parquet(out / "trips_performed.parquet").sort_values("schedule_trip_start")
    assert trips.trip_timing_status.tolist() == [
        "complete",
        "missing_departure",
        "missing_arrival",
        "missing_both",
    ]
    assert trips.raw_actual_trip_start.iloc[0] == "2026-01-31T23:15:00"
    assert trips.raw_actual_trip_end.iloc[0] == "2026-02-01T00:34:00"
    assert trips.actual_trip_start.iloc[0] == "2026-01-31T23:46:00"
    assert trips.actual_trip_end.iloc[0] == "2026-02-01T00:31:00"
    assert trips.planning_runtime_min.dropna().tolist() == [45.0]
    assert trips.actual_trip_start_source.iloc[1] == "actual_time"
    assert trips.actual_trip_start.isna().tolist() == [False, True, False, True]
    assert trips.actual_trip_end.isna().tolist() == [False, False, True, True]
    daily = pd.read_csv(out / "runtime_by_date.csv")
    assert daily.paired_trips.tolist() == [1, 0]
    assert daily.mean_actual_minutes.iloc[0] == 45
    csv = pd.read_csv(out / "trips_performed.csv").sort_values("schedule_trip_start")
    for field in [
        "actual_trip_start",
        "actual_trip_end",
        "trip_timing_status",
        "planning_runtime_min",
    ]:
        pd.testing.assert_series_equal(csv[field].convert_dtypes(), trips[field].convert_dtypes())
    visits = pd.read_parquet(out / "stop_visits.parquet")
    assert len(visits) == 6
    assert visits.departure_time_source.eq("actual_time").sum() == 1
    assert pd.read_csv(out / "stop_visits.csv").departure_time_source.tolist() == (
        visits.departure_time_source.tolist()
    )


def test_month_split_and_clock_opt_out(tmp_path: Path) -> None:
    args = reports(tmp_path)
    assert converter.main([*args, "--by-month", "--no-parquet", "--no-diagnostics"]) == 0
    month = pd.read_csv(tmp_path / "out/trips_performed_2026-01.csv")
    assert month.planning_runtime_min.tolist() == [45.0]
    assert (
        converter.main(
            [
                *args[:-1],
                str(tmp_path / "old"),
                "--no-planning-times",
                "--no-by-month",
                "--no-parquet",
            ]
        )
        == 0
    )
    legacy = pd.read_csv(tmp_path / "old/trips_performed.csv")
    assert list(legacy) == converter.TIDES_COLS
    assert legacy.actual_trip_start.iloc[0] == "2026-01-31T23:15:00"
    assert list(pd.read_csv(tmp_path / "old/stop_visits.csv")) == converter.VISIT_TIDES_COLS


def test_invalid_order_and_ambiguous_schedule(tmp_path: Path) -> None:
    args = reports(tmp_path)
    path = tmp_path / "raw/events.csv"
    rows = path.read_text().replace("2/1/2026 00:31", "1/31/2026 23:45")
    rows += "2/1/2026,3,R,V,3,C,2/1/2026 10:00,2/1/2026 10:18,2/1/2026 10:19,\n"
    path.write_text(rows, encoding="utf-8")
    assert converter.main([*args, "--no-by-month", "--no-parquet"]) == 0
    tr = pd.read_csv(tmp_path / "out/trips_performed.csv")
    assert tr.trip_timing_status.iloc[0] == "invalid_order"
    assert tr.actual_trip_start.isna().all() and tr.planning_runtime_min.isna().all()
    assert tr.actual_trip_start_source.iloc[2] == "no_terminal"


def test_month_without_visits_uses_paired_schema(tmp_path: Path) -> None:
    args = reports(tmp_path)
    path = tmp_path / "raw/events.csv"
    path.write_text("\n".join(r for r in path.read_text().splitlines() if not r.startswith("2/")))
    assert converter.main([*args, "--no-parquet"]) == 1
    out = tmp_path / "out"
    assert (out / "stop_visits_2026-01.csv").is_file()
    assert not (out / "stop_visits_2026-02.csv").exists()
    february = pd.read_csv(out / "trips_performed_2026-02.csv")
    assert february.trip_timing_status.tolist() == ["missing_both"] * 3
    assert february.actual_trip_start.isna().all()
    assert february.raw_actual_trip_start.notna().all()


def test_late_conflict_prevents_partial_publication(tmp_path: Path) -> None:
    args = reports(tmp_path)
    path = tmp_path / "raw/runtime.csv"
    lines = path.read_text().splitlines()
    (path.parent / "overlap.csv").write_text(lines[0] + "\n" + lines[-1].replace("11:31", "11:34"))
    assert converter.main([*args, "--no-parquet"]) == 1
    out = tmp_path / "out"
    assert (out / "trips_conflicts.csv").is_file()
    assert not list(out.glob("trips_performed*.csv"))
    assert not list(out.glob("stop_visits*.csv"))
