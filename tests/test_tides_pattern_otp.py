"""Check the transition from legacy monthly timepoint totals to TIDES events."""

from pathlib import Path

import pandas as pd
import pytest

from scripts.operations_tools import otp_by_timepoint_from_avl as legacy
from scripts.operations_tools import otp_runtime_from_tides as otp


def test_tides_patterns_match_legacy_counts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Two patterns share a stop. The longer one serves it twice on a loop."""
    raw = tmp_path / "totals.csv"
    raw.write_text(
        "Route,Direction,Variation,Year-Month,Timepoint Order,Timepoint ID,"
        "Sum # Early,Sum # On Time,Sum # Late\n"
        "101-East,EASTBOUND,Long,2026-01,2,A,0,2,0\n"
        "101-East,EASTBOUND,Long,2026-01,10,A,1,0,1\n"
        "101-East,EASTBOUND,Short,2026-01,1,A,0,1,0\n",
        encoding="utf-8",
    )
    archive = tmp_path / "archive"
    assert legacy.main(["--input", str(raw), "--outdir", str(archive), "--no-line-plots"]) == 0
    assert "otp_runtime_from_tides.py" in caplog.text
    original = pd.read_csv(archive / "totals_processed.csv")
    trips = tmp_path / "trips_performed.csv"
    trips.write_text(
        "service_date,trip_id_performed,route_id,direction_id,pattern_id\n"
        "2026-01-05,t1,101,0,Long\n2026-01-06,t2,101,0,Long\n2026-01-05,t3,101,0,Short\n",
        encoding="utf-8",
    )
    stops = tmp_path / "stop_visits.csv"
    stops.write_text(
        "service_date,trip_id_performed,trip_stop_sequence,scheduled_stop_sequence,stop_id,"
        "timepoint,schedule_departure_time,actual_departure_time,actual_arrival_time\n"
        "2026-01-05,t1,1,2,A,true,2026-01-05T08:00,2026-01-05T07:59,\n"
        "2026-01-05,t1,2,10,A,true,2026-01-05T08:30,2026-01-05T08:28,\n"
        "2026-01-06,t2,1,2,A,true,2026-01-06T08:00,2026-01-06T08:06,\n"
        "2026-01-06,t2,2,10,A,true,2026-01-06T08:30,2026-01-06T08:37,\n"
        "2026-01-05,t3,1,1,A,true,2026-01-05T09:00,,2026-01-05T09:02\n"
        "2026-01-05,t3,2,2,B,true,2026-01-05T09:10,,\n",
        encoding="utf-8",
    )
    args = [
        "--stop-visits",
        str(stops),
        "--trips-performed",
        str(trips),
        "--output-dir",
        str(tmp_path / "report"),
        "--no-charts",
        "--monthly-reports",
        "--levels",
        "route_stop",
        "--measures",
        "otp",
        "--time-cuts",
        "month",
        "--late-min",
        "6",
    ]
    assert otp.main(args) == 0
    folder = tmp_path / "report/otp/monthly"
    long = pd.read_csv(folder / "otp_monthly_pattern_stop.csv")
    pct = pd.read_csv(folder / "otp_monthly_pattern_stop_pct.csv")
    counts = pd.read_csv(folder / "otp_monthly_pattern_stop_counts.csv")
    assert pct.scheduled_stop_sequence.tolist() == [2, 10, 1, 2]
    assert pct["2026-01"].iloc[:3].tolist() == [100, 0, 100]
    assert pd.isna(pct["2026-01"].iloc[-1])
    assert counts["2026-01"].tolist() == [2, 2, 1, 0]
    assert long.candidates.sum() == 6
    assert long.evaluated.sum() == 5
    for col, old in [
        ("early", "Sum # Early"),
        ("on_time", "Sum # On Time"),
        ("late", "Sum # Late"),
    ]:
        assert long.loc[long.evaluated.gt(0), col].tolist() == original[old].tolist()

    # Missing pattern metadata removes only the ordered tables on rerun.
    pd.read_csv(trips).drop(columns="pattern_id").to_csv(trips, index=False)
    assert otp.main(args) == 0
    assert not list(folder.glob("otp_monthly_pattern_stop*.csv"))
    assert pd.read_csv(folder / "otp_monthly_direction_stop.csv").evaluated.sum() == 5


def test_bad_positions_stay_in_pooled_report_only() -> None:
    rows = pd.DataFrame(
        {
            "service_date": pd.to_datetime(["2026-01-05"] * 5),
            "route_id": ["01"] * 5,
            "stop_id": ["A"] * 5,
            "trip_id_performed": list("abcde"),
            "pattern_id": ["a", "a", "a", " ", "a"],
            "scheduled_stop_sequence": ["2", "?", "1.5", "3", None],
            "schedule_departure_time": ["2026-01-05T08:00:00"] * 5,
            "actual_departure_time": ["2026-01-05T08:05:00"] * 5,
        }
    )
    visits = otp.add_parsed_timestamps(rows)
    scored, _ = otp.score_otp(visits, timepoints_only=False)
    trips = rows[otp.TRIP_KEY].assign(_start_min=480)
    tables = otp.monthly_stop_reports(visits, scored, trips, False)
    assert tables["direction_stop"].evaluated.sum() == 5
    assert tables["pattern_stop"].evaluated.sum() == 1
    pivot = otp.monthly_pattern_pivots(tables["pattern_stop"], ["2026-01", "2026-02"])
    assert pd.isna(pivot["pattern_stop_counts"]["2026-02"].item())
