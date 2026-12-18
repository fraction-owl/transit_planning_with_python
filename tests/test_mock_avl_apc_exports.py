"""Tests that the mock trip-statistics export rolls up the mock TIDES tables.

tests/fixtures/avl_apc_exports/mock_statistics_by_route_and_trip_dc.xlsx is written by
dev_tools/generate_mock_avl_apc_exports.py from tests/fixtures/tides/ and
tests/fixtures/gtfs/mock_gtfs_dc.zip: one row per observed weekday trip, in the
42-column vendor layout load_factor_monitor.py reads.
"""

from __future__ import annotations

import datetime as dt
import io
import re
import zipfile
from pathlib import Path

import pandas as pd
import pytest

import scripts.operations_tools.otp_runtime_from_tides as otp
from dev_tools import generate_mock_avl_apc_exports as gen
from scripts.ridership_tools import load_factor_monitor

FIXTURES = Path(__file__).parent / "fixtures"
EXPORT = FIXTURES / "avl_apc_exports" / "mock_statistics_by_route_and_trip_dc.xlsx"
TIDES = FIXTURES / "tides"
GTFS_ZIP = FIXTURES / "gtfs" / "mock_gtfs_dc.zip"
KEY = ["ROUTE_NAME", "TRIP_NUMBER"]


def _gtfs(name: str) -> pd.DataFrame:
    with zipfile.ZipFile(GTFS_ZIP) as archive:
        with archive.open(f"dc/{name}") as handle:
            return pd.read_csv(handle, dtype=str)


@pytest.fixture(scope="module")
def export() -> pd.DataFrame:
    frame = pd.read_excel(EXPORT, sheet_name=gen.SHEET_NAME)
    frame["ROUTE_NAME"] = frame["ROUTE_NAME"].astype(str)
    return frame


@pytest.fixture(scope="module")
def weekday_trips() -> pd.DataFrame:
    """GTFS weekday trips with the export's (ROUTE_NAME, TRIP_NUMBER) key."""
    trips = _gtfs("trips.txt").merge(_gtfs("routes.txt"), on="route_id")
    trips = trips.loc[trips["service_id"] == "weekday"].copy()
    trips["ROUTE_NAME"] = trips["route_short_name"]
    trips["TRIP_NUMBER"] = trips["trip_id"].map(lambda t: int(re.search(r"\d+$", t).group()))
    return trips


@pytest.fixture(scope="module")
def runs(weekday_trips: pd.DataFrame) -> pd.DataFrame:
    """Observed weekday In service runs, keyed like the export."""
    runs = pd.read_csv(TIDES / "trips_performed.csv", dtype=str)
    runs = runs.loc[
        (runs["trip_type"] == "In service")
        & (runs["schedule_relationship"] != "Canceled")
        & runs["trip_id_scheduled"].isin(weekday_trips["trip_id"])
    ]
    keys = weekday_trips[["trip_id", *KEY]]
    return runs.merge(keys, left_on="trip_id_scheduled", right_on="trip_id")


@pytest.fixture(scope="module")
def visits(runs: pd.DataFrame) -> pd.DataFrame:
    visits = pd.read_csv(TIDES / "stop_visits.csv", dtype={"scheduled_stop_sequence": str})
    return visits.merge(runs[["trip_id_performed", *KEY]], on="trip_id_performed")


def test_fixture_matches_the_generator_output() -> None:
    # Compares cell values, as test_mock_ntd_dc.py does, not bytes: openpyxl writes the
    # XML with lxml when it is installed and with the standard library otherwise, so the
    # bytes differ between environments. If this fails, regenerate with
    # dev_tools/generate_mock_avl_apc_exports.py and copy the workbook to
    # tests/fixtures/avl_apc_exports/.
    generated = gen.workbook_bytes(gen.build_rows())
    actual = pd.read_excel(io.BytesIO(generated), sheet_name=gen.SHEET_NAME)
    pd.testing.assert_frame_equal(actual, pd.read_excel(EXPORT, sheet_name=gen.SHEET_NAME))


def test_workbook_bytes_are_reproducible() -> None:
    rows = gen.build_rows()
    assert gen.workbook_bytes(rows) == gen.workbook_bytes(rows)


def test_layout_follows_the_vendor_export(export: pd.DataFrame) -> None:
    assert list(export.columns) == gen.COLUMNS
    assert len(gen.COLUMNS) == 42
    assert export["SERIAL_NUMBER"].is_unique
    assert set(export["SORTING"]) == {"Route and Trip"}
    assert set(export["TRIPS"]) == {1}
    for blank in ("SURVEY_DATE", "NSF", "VEHICLE_COUNT"):
        assert export[blank].isna().all(), blank


def test_one_row_per_observed_weekday_trip(export: pd.DataFrame, runs: pd.DataFrame) -> None:
    counts = runs.groupby(KEY).size().rename("expected")
    merged = export.set_index(KEY)[["TRIPS_COUNT"]].join(counts, how="outer")
    assert merged.notna().all().all(), merged
    assert (merged["TRIPS_COUNT"] == merged["expected"]).all()
    assert set(export["ROUTE_NAME"]) == {"10", "20", "30"}


def test_trip_fields_come_from_gtfs(export: pd.DataFrame, weekday_trips: pd.DataFrame) -> None:
    stop_times = _gtfs("stop_times.txt")
    stop_times["seq"] = stop_times["stop_sequence"].astype(int)
    first = stop_times.sort_values("seq").groupby("trip_id")["departure_time"].first()
    trips = weekday_trips.set_index(KEY)
    for _, row in export.iterrows():
        trip = trips.loc[(row["ROUTE_NAME"], row["TRIP_NUMBER"])]
        assert row["DIRECTION_NAME"] == trip["trip_headsign"].upper()
        hours, minutes, seconds = (int(p) for p in first[trip["trip_id"]].split(":"))
        assert row["TRIP_START_TIME"] == dt.time(hours % 24, minutes, seconds)


def test_passenger_columns_average_the_tides_visits(
    export: pd.DataFrame, visits: pd.DataFrame
) -> None:
    visits = visits.assign(on=visits["boarding_1"] + visits["boarding_2"])
    per_run = visits.groupby([*KEY, "trip_id_performed"]).agg(
        on=("on", "sum"), max_load=("departure_load", "max")
    )
    per_trip = per_run.groupby(KEY).agg(
        on=("on", "mean"), max_load=("max_load", "mean"), peak=("max_load", "max")
    )
    merged = export.set_index(KEY).join(per_trip)
    assert merged["PASSENGERS_ON"].to_numpy() == pytest.approx(merged["on"], abs=0.005)
    assert merged["MAX_LOAD"].to_numpy() == pytest.approx(merged["max_load"], abs=0.005)
    assert (merged["ALL_RECORDS_MAX_LOAD"] == merged["peak"]).all()


def test_ontime_matches_otp_runtime_from_tides(export: pd.DataFrame, visits: pd.DataFrame) -> None:
    scored, _ = otp.score_otp(otp.add_parsed_timestamps(visits), early_min=-1.0, late_min=5.0)
    share = scored.groupby(KEY)["otp_class"].apply(lambda s: (s == "on_time").mean())
    merged = export.set_index(KEY).join(share.rename("expected"))
    assert merged["ONTIME"].to_numpy() == pytest.approx(merged["expected"], abs=0.00005)


def test_derived_columns_follow_their_inputs(export: pd.DataFrame) -> None:
    hours = export["SCHEDULED_RUNNING_TIME"] / 60
    assert (export["REVENUE_MILES"] > 0).all()
    assert export["MAX_LOAD_P"].to_numpy() == pytest.approx(
        export["MAX_LOAD"] / gen.BUS_CAPACITY, abs=0.0002
    )
    assert export["SCHEDULED_SPEED"].to_numpy() == pytest.approx(
        export["REVENUE_MILES"] / hours, abs=0.02
    )
    assert export["PASS_PER_MILE"].to_numpy() == pytest.approx(
        export["PASSENGERS_ON"] / export["REVENUE_MILES"], abs=0.01
    )
    assert (export["MOVING_SPEED"] > export["ACTUAL_SPEED"]).all()


def test_load_factor_monitor_reads_the_export() -> None:
    data = load_factor_monitor.load_data(str(EXPORT))
    processed = load_factor_monitor.process_data(
        data, bus_capacity=39, filter_in_routes=[], filter_out_routes=[], decimals=4
    )
    assert len(processed) == 10
    assert set(processed["ROUTE_NAME"]) == {"10", "20", "30"}
    assert "UNKNOWN" not in set(processed["LOAD_FACTOR_VIOLATION"])
    # Route 30's loads pass 1.25 of a 39-seat bus; route 20's stay under 1.0.
    by_route = processed.groupby("ROUTE_NAME")["LOAD_FACTOR_VIOLATION"].agg(set)
    assert by_route["30"] == {"TRUE"}
    assert by_route["20"] == {"FALSE"}
