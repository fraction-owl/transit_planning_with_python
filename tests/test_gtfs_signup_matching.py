"""Exercise dated schedule selection with reused trip IDs and overnight service."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from scripts.conversion_tools import clever_to_tides as converter
from scripts.conversion_tools import convert_to_tides_trips_performed as trips


@pytest.mark.parametrize("split_folders", [False, True])
def test_matching_across_signups(tmp_path: Path, split_folders: bool) -> None:
    """Use service dates and retain the right attributes for reused GTFS IDs."""
    raw = tmp_path / "raw"
    runtime = raw / "runtime" if split_folders else raw
    runtime.mkdir(parents=True)
    if split_folders:
        (raw / "stop_events").mkdir()
    (runtime / "runtime.csv").write_text(
        "Vehicle,Route,Direction,TripID,Block,Trip Type,Scheduled Start Time,"
        "Scheduled Finish Time,Actual Start Time,Actual Finish Time\n"
        "01,B,N,101,c,Revenue,1/7/2026 00:15,1/7/2026 00:25,,\n"
        "01,B,N,100,b,Revenue,1/6/2026 00:10,1/6/2026 00:20,,\n",
        encoding="utf-8",
    )
    for folder, block, minute in [("old", "b", 10), ("new", "c", 15)]:
        feed = tmp_path / folder
        feed.mkdir()
        (feed / "trips.txt").write_text(
            f"route_id,trip_id,service_id,shape_id,block_id\nB,001,S,{folder},{block}\n"
        )
        (feed / "stop_times.txt").write_text(
            "trip_id,stop_sequence,arrival_time,departure_time\n"
            f"001,1,24:{minute}:00,24:{minute}:00\n"
            f"001,2,24:{minute + 10}:00,24:{minute + 10}:00\n"
        )
        (feed / "calendar_dates.txt").write_text(
            "service_id,date,exception_type\nS,20260105,1\nS,20260106,1\nS,20260107,1\n"
        )
    manifest = tmp_path / "feeds.csv"
    manifest.write_text(
        "signup,start_date,end_date,gtfs\n"
        "winter,2026-01-06,2026-01-07,new\nfall,2026-01-05,2026-01-05,old\n"
    )
    output = tmp_path / "output"
    assert (
        converter.main(
            [
                *(["--split-folders"] if split_folders else []),
                "--csv",
                "--no-parquet",
                "--no-by-month",
                "--folder",
                str(raw),
                "--gtfs",
                str(manifest),
                "--output",
                str(output),
                "--start",
                "2026-01-05",
                "--end",
                "2026-01-07",
            ]
        )
        == 0
    )
    result = pd.read_csv(output / "trips_performed.csv", dtype=str).sort_values("service_date")
    assert result.trip_id_scheduled.tolist() == ["001", "001"]
    assert result.shape_id.tolist() == ["old", "new"]
    audit = pd.read_csv(output / "trip_match_audit.csv").sort_values("service_date")
    assert audit.signup.tolist() == ["fall", "winter"]
    assert audit.start_delta_seconds.tolist() == [0, 0]
    assert audit.candidate_block_id.tolist() == ["b", "c"]
    assert not audit.shared_schedule_slot.any()
    days = pd.read_csv(output / "schedule_by_date.csv")
    assert days.signup.tolist() == ["fall", "winter", "winter"]
    assert days.slots_without_match.tolist() == [0, 0, 1]


@pytest.mark.parametrize(
    "row,problem",
    [
        ("b,2026-01-05,2026-02-01,new", "overlapping"),
        ("b,2026-01-07,2026-02-01,new", "No GTFS signup covers"),
        ("a,2026-01-06,2026-02-01,new", "unique"),
        ("b,2026-01-06,2026-01-01,new", "Reversed"),
        ("b,2026-01-06,2026-01-07,", "all GTFS manifest fields"),
    ],
)
def test_invalid_manifest(tmp_path: Path, row: str, problem: str) -> None:
    """Reject ambiguous or uncovered service dates."""
    manifest = tmp_path / "feeds.csv"
    manifest.write_text(
        "signup,start_date,end_date,gtfs\na,2026-01-01,2026-01-05,old\n" + row + "\n"
    )
    with pytest.raises(ValueError, match=problem):
        trips.signup_windows(manifest, {"2026-01-06"})
