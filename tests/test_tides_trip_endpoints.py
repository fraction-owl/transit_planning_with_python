"""Exercise TIDES endpoint matching across the two runtime reports."""

from pathlib import Path

import pandas as pd
import pytest

from scripts.operations_tools import otp_runtime_from_tides as otp
from scripts.operations_tools import runtime_by_route as route


def test_check_trip_endpoints(tmp_path: Path) -> None:
    """Require agreement on both dates and times, independent of extension columns."""
    start, end = "2026-03-01T23:50", "2026-03-02T00:15"
    trips = pd.DataFrame(
        {
            "service_date": ["2026-03-01"] * 5,
            "trip_id_performed": ["ok", "no_start", "no_end", "other_start", "other_end"],
            "route_id": ["001"] * 5,
            "schedule_trip_start": [start, start, start, "2026-03-01T23:48", start],
            "schedule_trip_end": [end, end, end, end, "2026-03-02T00:16"],
            "actual_trip_start": ["2026-03-01T23:49", None, start, start, start],
            "actual_trip_end": [end, end, None, end, end],
            # Another feed may use the same optional name with different meanings.
            "trip_timing_status": ["valid", "complete", "complete", "valid", "valid"],
        }
    )
    visits = (
        trips[otp.TRIP_KEY]
        .loc[trips.index.repeat(2)]
        .assign(
            trip_stop_sequence=[1, 2] * 5,
            actual_departure_time=[start + ":00", None] * 5,
            actual_arrival_time=[None, end + ":00"] * 5,
            schedule_departure_time=[start, end] * 5,
            timepoint=True,
        )
    )
    file = tmp_path / "trips_performed.csv"
    trips.to_csv(file, index=False)
    visits.to_csv(tmp_path / "stop_visits.csv", index=False)
    stops = route.load_stop_visits(tmp_path / "stop_visits.csv", require_complete_trips=True)
    bounds = route.load_trips_performed(file, require_complete_trips=True)
    joined = otp.add_parsed_timestamps(otp.join_trips(visits, trips))
    assert len(otp.compute_trip_runtimes(joined)) == len(route.compute_trip_runtimes(stops)) == 5
    for result in (
        otp.compute_trip_runtimes(joined, require_complete_trips=True),
        route.compute_trip_runtimes(stops, verify_against=bounds),
    ):
        assert result.trip_id_performed.tolist() == ["ok"]
        assert result.actual_runtime_min.item() == 25
    assert otp.score_otp(joined)[1]["scored"] == 10

    trips.drop(columns="actual_trip_end").to_csv(file, index=False)
    assert len(route.load_trips_performed(file)) == 5
    with pytest.raises(ValueError, match="actual_trip_end"):
        route.load_trips_performed(file, require_complete_trips=True)
    with pytest.raises(otp.InputDataError, match="actual_trip_end"):
        otp.compute_trip_runtimes(
            joined.drop(columns="actual_trip_end"), require_complete_trips=True
        )


@pytest.mark.parametrize("report", [otp, route])
def test_endpoint_check_defaults_to_verified_trips(report) -> None:
    parser = report.build_arg_parser()
    assert parser.parse_args([]).require_complete_trips
    assert parser.parse_args(["--require-complete-trips"]).require_complete_trips
    assert not parser.parse_args(["--no-require-complete-trips"]).require_complete_trips


@pytest.mark.parametrize("missing", ["untimed", "skipped"])
def test_intermediate_stop_sharing_schedule_time_is_not_an_endpoint(missing: str) -> None:
    """The physical last visit is missing even though the previous one has the same schedule."""
    day = "2026-01-05"
    start, end = day + "T08:00", day + "T08:30"
    trips = pd.DataFrame(
        {
            "service_date": [day],
            "trip_id_performed": ["t"],
            "route_id": ["10"],
            "actual_trip_start": [start],
            "actual_trip_end": [end],
            "schedule_trip_start": [start],
            "schedule_trip_end": [end],
        }
    )
    visits = pd.DataFrame(
        {
            "service_date": day,
            "trip_id_performed": "t",
            "trip_stop_sequence": [1, 2, 3],
            "schedule_departure_time": [start, end, end],
            "actual_departure_time": pd.to_datetime([start, end, None]),
            "actual_arrival_time": pd.to_datetime(
                [None, end, end if missing == "skipped" else None]
            ),
            "schedule_relationship": [
                "Scheduled",
                "Scheduled",
                "Skipped" if missing == "skipped" else "Scheduled",
            ],
        }
    )
    joined = otp.add_parsed_timestamps(otp.join_trips(visits, trips))
    assert otp.compute_trip_runtimes(joined, require_complete_trips=True).empty
    assert route.compute_trip_runtimes(visits, verify_against=trips).empty
    assert len(route.compute_trip_runtimes(visits)) == 1
