"""Cross-report checks for combining independently exported TIDES tables."""

from pathlib import Path

import pandas as pd
import pytest

from scripts.operations_tools import otp_runtime_from_tides as otp
from scripts.operations_tools import runtime_by_route as runtime
from scripts.ridership_tools import ridership_from_tides as rider


@pytest.fixture(params=["csv", "parquet"])
def suffix(request: pytest.FixtureRequest) -> str:
    if request.param == "parquet":
        pytest.importorskip("pyarrow")
    return request.param


def _write(path: Path, frame: pd.DataFrame) -> None:
    if path.suffix == ".parquet":
        frame.to_parquet(path, index=False)
    else:
        frame.to_csv(path, index=False)


def _visits(day: str, start: str, end: str) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "service_date": [day, day],
            "trip_id_performed": ["001", "001"],
            "trip_stop_sequence": ["1", "2"],
            "actual_departure_time": [start, None],
            "actual_arrival_time": [None, end],
        }
    )


def test_mixed_monthly_dates_and_timestamps(tmp_path: Path, suffix: str) -> None:
    """Two valid months must survive a switch in date and timestamp conventions."""
    for month, day, iso, sep in (
        ("01", "2026-01-05", "2026-01-05", "T"),
        ("02", "2/2/2026", "2026-02-02", " "),
    ):
        trips = pd.DataFrame(
            {"service_date": [day], "trip_id_performed": ["001"], "route_id": [month]}
        )
        visits = _visits(day, f"{iso}{sep}09:00:00", f"{iso}{sep}09:15:00")
        _write(tmp_path / f"trips_performed_{month}.{suffix}", trips)
        _write(tmp_path / f"stop_visits_{month}.{suffix}", visits)

    for report in (rider, otp):
        visits, _ = report.load_tides_table(tmp_path, "stop_visits", report.STOP_VISITS_PATTERN)
        trips, _ = report.load_tides_table(
            tmp_path, "trips_performed", report.TRIPS_PERFORMED_PATTERN
        )
        joined = report.join_trips(visits, trips)
        assert joined["route_id"].tolist() == ["01", "01", "02", "02"]
    times = runtime.compute_trip_runtimes(runtime.load_stop_visits(tmp_path))
    joined = runtime.join_route_attributes(times, runtime.load_trips_performed(tmp_path))
    assert joined["route_id"].tolist() == ["01", "02"]
    assert joined["actual_runtime_min"].tolist() == [15.0, 15.0]


@pytest.mark.parametrize("table", ["trips_performed", "stop_visits"])
@pytest.mark.parametrize("missing", ["service_date", "trip_id_performed"])
def test_each_file_needs_join_columns(
    tmp_path: Path, suffix: str, table: str, missing: str
) -> None:
    """A valid month must not supply an absent column for the next month's join."""
    frame = _visits("2026-01-05", "2026-01-05T09:00:00", "2026-01-05T09:15:00")
    if table == "trips_performed":
        frame = frame.iloc[:1][runtime.TRIP_KEY].assign(route_id="01")
    _write(tmp_path / f"{table}_01.{suffix}", frame)
    bad = tmp_path / f"{table}_02.{suffix}"
    _write(bad, frame.drop(columns=missing))
    for report in (rider, otp):
        with pytest.raises(report.InputDataError, match=f"{bad.name}.*{missing}"):
            report.load_tides_table(tmp_path, table, f"*{table}*.csv")
    loader = runtime.load_stop_visits if table == "stop_visits" else runtime.load_trips_performed
    with pytest.raises(ValueError, match=f"{bad.name}.*{missing}"):
        loader(tmp_path)


def test_overlapping_exports_cannot_splice_trips(tmp_path: Path, suffix: str) -> None:
    """Two versions of one 15-minute trip must never turn into a 135-minute trip."""
    first = _visits("2026-01-05", "2026-01-05T09:00:00", "2026-01-05T09:15:00")
    second = _visits("1/5/2026", "2026-01-05 11:00:00", "2026-01-05 11:15:00")
    _write(tmp_path / f"stop_visits_a.{suffix}", first)
    _write(tmp_path / f"stop_visits_b.{suffix}", second)
    with pytest.raises(ValueError, match="Conflicting stop_visits.*2026-01-05.*001.*1"):
        runtime.load_stop_visits(tmp_path)


def test_equivalent_visits_merge_but_conflicting_routes_fail(tmp_path: Path, suffix: str) -> None:
    """Differences in formatting are harmless, but a trip cannot have two routes."""
    first = _visits("2026-01-05", "2026-01-05T09:00:00", "2026-01-05T09:15:00")
    second = _visits("1/5/2026", "2026-01-05 09:00:00", "2026-01-05 09:15:00")
    for route, visits in (("A", first), ("B", second)):
        _write(tmp_path / f"stop_visits_{route}.{suffix}", visits)
        trip = visits.iloc[:1][runtime.TRIP_KEY].assign(route_id=route)
        _write(tmp_path / f"trips_performed_{route}.{suffix}", trip)

    assert len(runtime.load_stop_visits(tmp_path)) == 2
    with pytest.raises(ValueError, match="Conflicting trips_performed.*2026-01-05.*001"):
        runtime.load_trips_performed(tmp_path)
