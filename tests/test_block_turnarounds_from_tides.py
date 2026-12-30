"""Regression tests for exact block, schedule and observed turnaround matching."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pandas as pd
import pytest

from scripts.operations_tools import block_turnarounds_from_tides as audit


@pytest.fixture
def data(tmp_path: Path) -> tuple:
    """Two consecutive trips with different route IDs and vendor terminal codes."""
    files = {
        "trips": "route_id,service_id,trip_id,block_id\nR,W,01,001\nX,W,02,001\n",
        "stop_times": (
            "trip_id,stop_sequence,stop_id,arrival_time,departure_time\n"
            "01,10,G1,16:05:00,16:05:00\n01,20,G2,16:49:00,16:49:00\n"
            "02,10,G2,17:02:00,17:02:00\n02,20,G1,17:47:00,17:47:00\n"
        ),
        "calendar_dates": "service_id,date,exception_type\nW,20260102,1\n",
    }
    for name, text in files.items():
        (tmp_path / (name + ".txt")).write_text(text, encoding="utf-8")
    (tmp_path / "trips.csv").write_text(
        "service_date,trip_id_performed,trip_id_scheduled,block_id,vehicle_id,route_id,"
        "schedule_trip_start,schedule_trip_end,actual_trip_start,actual_trip_end\n"
        "2026-01-02,A,01,001,009,R,2026-01-02T16:05,2026-01-02T16:49,"
        "2026-01-02T16:05,2026-01-02T16:49\n"
        "2026-01-02,B,02,001,009,X,2026-01-02T17:02,2026-01-02T17:47,"
        "2026-01-02T17:08,2026-01-02T17:52\n",
        encoding="utf-8",
    )
    (tmp_path / "visits.csv").write_text(
        "service_date,trip_id_performed,vehicle_id,stop_id,trip_stop_sequence,"
        "schedule_arrival_time,schedule_departure_time,actual_arrival_time,actual_departure_time\n"
        "2026-01-02,A,009,TC,2,2026-01-02T16:49,2026-01-02T16:49,2026-01-02T16:45,2026-01-02T16:49\n"
        "2026-01-02,B,009,TC,1,2026-01-02T17:02,2026-01-02T17:02,2026-01-02T17:02,2026-01-02T17:09\n"
        "2026-01-02,B,009,Q,2,2026-01-02T17:47,2026-01-02T17:47,2026-01-02T17:52,2026-01-02T17:52\n",
        encoding="utf-8",
    )
    return (
        tmp_path,
        audit.read_tides(tmp_path / "trips.csv"),
        audit.read_tides(tmp_path / "visits.csv"),
    )


def test_thresholds_and_clock_disagreement(data: tuple) -> None:
    """Use inbound arrival and outbound departure, retaining the alternative clocks."""
    folder, t, v = data
    row = audit.audit(folder, "001", t, v, 6).iloc[0]
    assert row.source == "GTFS" and row.status == "matched" and row.flagged
    assert not row.trip_flagged and pd.isna(row.same_operator)
    assert (row.scheduled_gap_min, row.remaining_min, row.elapsed_min) == (13, 17, 24)
    assert row.next_delay_min == 5 and row.trip_gap_min == 19
    assert not audit.audit(folder, "001", t, v, 7).iloc[0].flagged


@pytest.mark.parametrize(
    "change,status",
    [
        ("vehicle", "vehicle_change"),
        ("terminal", "different_terminal"),
        ("missing", "missing_event_or_vehicle"),
        ("duplicate", "ambiguous_events"),
        ("id", "missing_trip"),
        ("clock", "reversed_events"),
    ],
)
def test_exclusions(data: tuple, change: str, status: str) -> None:
    """Do not infer activity or delay from unsuitable matches."""
    folder, t, v = data
    if change == "vehicle":
        t.loc[1, "vehicle_id"] = "8"
        v.loc[v.trip_id_performed == "B", "vehicle_id"] = "8"
    elif change == "terminal":
        v.loc[1, "stop_id"] = "other"
    elif change == "missing":
        v = v.drop(index=1)
    elif change == "duplicate":
        t = pd.concat([t, t.iloc[[1]].assign(trip_id_performed="C")])
        v = pd.concat([v, v.iloc[[1]].assign(trip_id_performed="C")])
    elif change == "id":
        t.loc[1, "trip_id_scheduled"] = "99"
    else:
        v.loc[1, "actual_departure_time"] = pd.Timestamp("2026-01-02 16:42")
    result = audit.audit(folder, "001", t, v, 6)
    assert result.status.tolist() == [status] and result.flagged.isna().all()


@pytest.mark.parametrize("gap", [-1, 0])
@pytest.mark.parametrize("covered", [True, False])
def test_schedule_overlap_boundary(data: tuple, gap: int, covered: bool) -> None:
    """A departure exactly at the previous arrival is a valid zero-minute gap."""
    folder, trips, visits = data
    end = pd.Timestamp("2026-01-02 17:02") - pd.Timedelta(minutes=gap)
    trips.loc[0, "schedule_trip_end"] = end
    visits.loc[0, ["schedule_arrival_time", "schedule_departure_time"]] = end
    if covered:
        times = folder / "stop_times.txt"
        times.write_text(times.read_text().replace("16:49:00", end.strftime("%H:%M:%S")))
    else:
        (folder / "calendar_dates.txt").write_text("service_id,date,exception_type\nW,20260103,1\n")
    row = audit.audit(folder, "001", trips, visits, 6).iloc[0]
    assert row.scheduled_gap_min == gap
    assert row.status == ("overlapping_schedule" if gap < 0 else "matched")


def test_no_bridging_missing_trip(data: tuple) -> None:
    """Retain a scheduled intervening trip even if the export omits its route."""
    folder, t, v = data
    with (folder / "trips.txt").open("a") as f:
        f.write("Y,W,03,001\n")
    with (folder / "stop_times.txt").open("a") as f:
        f.write("03,1,G2,16:50:00,16:50:00\n03,2,G2,16:59:00,16:59:00\n")
    rows = audit.audit(folder, "001", t, v, 6)
    assert rows.status.tolist() == ["missing_trip", "missing_trip"]
    assert rows.inbound_id.tolist() == ["01", "03"]


def test_feed_boundaries(data: tuple) -> None:
    """Distinguish dates before the feed from scheduled connections."""
    folder, t, v = data
    (folder / "calendar_dates.txt").write_text("service_id,date,exception_type\nW,20260103,1\n")
    result = audit.audit(folder, "001", t, v, 6)
    assert result.source.tolist() == ["TIDES_only"]


def test_calendar_exception(data: tuple) -> None:
    """Reject connections on days removed by the service calendar."""
    folder, t, v = data
    (folder / "calendar.txt").write_text(
        "service_id,start_date,end_date,friday\nW,20260101,20260131,1\n"
    )
    (folder / "calendar_dates.txt").write_text("service_id,date,exception_type\nW,20260102,2\n")
    with pytest.raises(ValueError, match="No adjacent"):
        audit.audit(folder, "001", t, v, 6)


def test_cli(data: tuple) -> None:
    """Use a nested feed archive, writing a reproducible report."""
    folder, _, _ = data
    with zipfile.ZipFile(folder / "feed.zip", "w") as z:
        for file in folder.glob("*.txt"):
            z.write(file, "feed/" + file.name)
    assert audit.main([]) == 2
    assert (
        audit.main(
            [
                "--gtfs",
                str(folder / "feed.zip"),
                "--block-id",
                "001",
                "--trips-performed",
                str(folder / "trips.csv"),
                "--stop-visits",
                str(folder / "visits.csv"),
                "--output-dir",
                str(folder),
            ]
        )
        == 0
    )
    assert (folder / "block_turnarounds_runlog.txt").exists()
    assert pd.read_csv(folder / "block_turnarounds.csv").flagged.tolist() == [True]


def test_unpublished_movement(data: tuple) -> None:
    """A scheduled deadhead in TIDES precludes an uninterrupted turnaround."""
    folder, t, v = data
    t = t.assign(trip_type="In service")
    movement = t.iloc[[0]].assign(
        trip_id_performed="Z",
        trip_id_scheduled="ZZ",
        trip_type="Deadhead",
        schedule_trip_start=pd.Timestamp("2026-01-02 16:50"),
        schedule_trip_end=pd.Timestamp("2026-01-02 16:56"),
    )
    result = audit.audit(folder, "001", pd.concat([t, movement]), v, 6)
    assert result.status.tolist() == ["intervening_tides_trip"]


def test_service_day_after_midnight(data: tuple) -> None:
    """Match extended GTFS hours to local dates without changing the service date."""
    folder, trips, visits = data
    path = folder / "stop_times.txt"
    text = path.read_text().replace("16:", "23:").replace("17:", "24:")
    path.write_text(text)
    for frame in (trips, visits):
        for col in frame.select_dtypes(include=["datetime64"]).columns:
            frame[col] += pd.Timedelta(hours=7)
    row = audit.audit(folder, "001", trips, visits, 6).iloc[0]
    assert str(row.service_date) == "2026-01-02" and row.flagged
    assert row.due_out == pd.Timestamp("2026-01-03 00:02")
    assert row.elapsed_min == 24


def test_missing_trip_clock(data: tuple) -> None:
    """Keep a measured stop pair when the optional trip timing check is unavailable."""
    folder, trips, visits = data
    trips.loc[1, "actual_trip_start"] = pd.NaT
    trips["operator_id"] = "example"
    row = audit.audit(folder, "001", trips, visits, 6).iloc[0]
    assert row.flagged and pd.isna(row.trip_flagged)
    assert row.same_operator and "operator_id" not in row.index
