"""Tests that the mock AVL/APC exports roll up the mock TIDES tables.

dev_tools/generate_mock_avl_apc_exports.py writes both workbooks in
tests/fixtures/avl_apc_exports/ from tests/fixtures/tides/ and
tests/fixtures/gtfs/mock_gtfs_dc.zip:

- mock_statistics_by_route_and_trip_dc.xlsx: one row per observed weekday trip, in the
  42-column vendor layout load_factor_monitor.py reads.
- mock_ridership_by_route_and_stop_dc.xlsx: one row per route, direction, stop and time
  period, in the 23-column vendor layout data_request_by_stop_processor.py reads. Its
  rows are ridership_from_tides.py's weekday route_direction_stop x time_period grain.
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
from scripts.ridership_tools import ridership_from_tides as rft

FIXTURES = Path(__file__).parent / "fixtures"
EXPORT = FIXTURES / "avl_apc_exports" / "mock_statistics_by_route_and_trip_dc.xlsx"
RIDERSHIP_EXPORT = FIXTURES / "avl_apc_exports" / "mock_ridership_by_route_and_stop_dc.xlsx"
TIDES = FIXTURES / "tides"
GTFS_ZIP = FIXTURES / "gtfs" / "mock_gtfs_dc.zip"
KEY = ["ROUTE_NAME", "TRIP_NUMBER"]
# ridership_from_tides.py's keys for one row of the ridership export.
GRAIN = ["route_id", "direction_id", "stop_id", "time_period"]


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


# ---------------------------------------------------------------------------
# Ridership by route and stop
# ---------------------------------------------------------------------------


def _read_ridership(source: Path | io.BytesIO) -> pd.DataFrame:
    return pd.read_excel(source, sheet_name=gen.RIDERSHIP_SHEET_NAME, dtype={"ROUTE_NAME": str})


@pytest.fixture(scope="module")
def ridership(weekday_trips: pd.DataFrame) -> pd.DataFrame:
    """The ridership export plus ridership_from_tides.py's GRAIN keys for each row."""
    frame = _read_ridership(RIDERSHIP_EXPORT)
    ids = pd.DataFrame(
        {
            "ROUTE_NAME": weekday_trips["route_short_name"],
            "DIRECTION_NAME": weekday_trips["trip_headsign"].str.upper(),
            "route_id": weekday_trips["route_id"],
            "direction_id": weekday_trips["direction_id"],
        }
    ).drop_duplicates()
    keyed = frame.merge(ids, on=["ROUTE_NAME", "DIRECTION_NAME"], validate="many_to_one")
    assert len(keyed) == len(frame)
    return keyed.assign(stop_id=keyed["STOP_ID"], time_period=keyed["TIME_PERIOD"])


@pytest.fixture(scope="module")
def tides_weekday(tmp_path_factory: pytest.TempPathFactory) -> dict[str, pd.DataFrame]:
    """ridership_from_tides.py's Weekday time_period tables, run with the export's periods."""
    settings = rft.RunSettings(
        stop_visits_path=TIDES / "stop_visits.csv",
        trips_performed_path=TIDES / "trips_performed.csv",
        output_dir=tmp_path_factory.mktemp("ridership_from_tides"),
        periods=rft.build_time_periods(rft.specs_from_mapping(gen.TIME_PERIODS), "mock export"),
        levels=["route_direction_stop", "trip_stop"],
        time_cuts=["time_period"],
        # The feed makes 2026-01-01 (holiday loop only) a holiday rather than a weekday.
        gtfs_paths=[str(GTFS_ZIP)],
        export_max_load=False,
        export_charts=False,
        export_service_cut_tables=False,
        # The mock TIDES export is sampled, so most GTFS trips have no record.
        max_unrecorded_share=1.0,
        max_trip_unrecorded_share=1.0,
    )
    result = rft.run(settings)
    tables = {}
    for level in ("route_direction_stop", "trip_stop"):
        table = result.ridership[(level, "time_period")]
        tables[level] = table.loc[table["day_type"] == "Weekday"].astype({"direction_id": str})
    return tables


def test_ridership_fixture_matches_the_generator_output() -> None:
    # Cell values, not bytes, as in test_fixture_matches_the_generator_output. If this
    # fails, regenerate with dev_tools/generate_mock_avl_apc_exports.py and copy the
    # workbook to tests/fixtures/avl_apc_exports/.
    rows = gen.build_ridership_rows()
    generated = gen.workbook_bytes(rows, gen.RIDERSHIP_COLUMNS, gen.RIDERSHIP_SHEET_NAME)
    actual = _read_ridership(io.BytesIO(generated))
    pd.testing.assert_frame_equal(actual, _read_ridership(RIDERSHIP_EXPORT))


def test_ridership_workbook_bytes_are_reproducible() -> None:
    rows = gen.build_ridership_rows()
    args = (gen.RIDERSHIP_COLUMNS, gen.RIDERSHIP_SHEET_NAME)
    assert gen.workbook_bytes(rows, *args) == gen.workbook_bytes(rows, *args)


def test_ridership_layout_follows_the_vendor_export(ridership: pd.DataFrame) -> None:
    assert list(ridership.columns[:23]) == gen.RIDERSHIP_COLUMNS
    assert len(gen.RIDERSHIP_COLUMNS) == 23
    assert (ridership["STOP_DISPLAY"] == ridership["STOP_ID"]).all()
    assert (ridership["STOP_KEY"] == ridership["STOP_ID"]).all()
    assert not ridership.duplicated(
        ["ROUTE_NAME", "DIRECTION_NAME", "SORT_ORDER", "TIME_PERIOD"]
    ).any()
    assert not ridership.duplicated(GRAIN).any()
    period_sort = {name: i for i, name in enumerate(gen.TIME_PERIODS, start=1)}
    assert (ridership["TIME_PERIOD"].map(period_sort) == ridership["TIME_PERIOD_SORT"]).all()
    assert set(ridership["TRAVEL_DIRECTION"]) <= set("NESW")
    assert (ridership["VEHICLE_SEATS_ALL"] == ridership["TRIPS_ALL"] * gen.BUS_CAPACITY).all()
    assert ridership["AVG_SERVICED"].between(0, 1).all()
    # MAX_LOAD_ALL is one trip's part of LOAD_ALL: all of it when one trip is behind the row.
    assert (ridership["MAX_LOAD_ALL"] <= ridership["LOAD_ALL"]).all()
    single = ridership["TRIPS_ALL"] == 1
    assert (ridership.loc[single, "MAX_LOAD_ALL"] == ridership.loc[single, "LOAD_ALL"]).all()
    assert (ridership["TRIPS_GROSS"] >= ridership["TRIPS_ALL"]).all()
    assert set(ridership["ROUTE_NAME"]) == {"10", "20", "30"}


def test_ridership_rows_are_the_ridership_from_tides_grain(
    ridership: pd.DataFrame, tides_weekday: dict[str, pd.DataFrame]
) -> None:
    """Each row is one Weekday row of route_direction_stop x time_period, and no row is missing."""
    table = tides_weekday["route_direction_stop"]
    assert set(table["days_observed"]) == {6}
    merged = ridership.merge(table, on=GRAIN, how="outer", indicator=True, validate="one_to_one")
    assert (merged["_merge"] == "both").all(), merged.loc[merged["_merge"] != "both", GRAIN]
    assert merged["BOARD_ALL"].to_numpy() == pytest.approx(merged["avg_daily_boardings"], abs=1e-9)
    assert merged["ALIGHT_ALL"].to_numpy() == pytest.approx(
        merged["avg_daily_alightings"], abs=1e-9
    )
    assert (merged["TRIPS_GROSS"] == merged["trips_observed"]).all()

    trips = tides_weekday["trip_stop"].groupby(GRAIN).size().rename("scheduled_trips")
    merged = ridership.join(trips, on=GRAIN)
    assert (merged["TRIPS_ALL"] == merged["scheduled_trips"]).all()


def test_ridership_loads_average_the_tides_visits(
    ridership: pd.DataFrame, visits: pd.DataFrame
) -> None:
    counted = visits.loc[visits["schedule_relationship"] != "Skipped"]
    days = counted["service_date"].nunique()
    expected = counted.groupby(["ROUTE_NAME", "stop_id"])["departure_load"].sum() / days
    grouped = ridership.groupby(["ROUTE_NAME", "STOP_ID"])["LOAD_ALL"]
    actual = grouped.sum().rename_axis(["ROUTE_NAME", "stop_id"])
    assert set(actual.index) == set(expected.index)
    # Each export row is rounded to 2 places.
    tolerance = grouped.size().to_numpy() * 0.005 + 1e-9
    gap = (actual - expected.loc[actual.index]).abs().to_numpy()
    assert (gap <= tolerance).all()


def test_ridership_sort_order_follows_the_gtfs_trips(
    ridership: pd.DataFrame, weekday_trips: pd.DataFrame
) -> None:
    stop_times = _gtfs("stop_times.txt")
    stop_times["seq"] = stop_times["stop_sequence"].astype(int)
    stop_times = stop_times.merge(weekday_trips[["trip_id", "route_id", "direction_id"]])
    for (route_id, direction_id), rows in ridership.groupby(["route_id", "direction_id"]):
        trips = stop_times.loc[
            (stop_times["route_id"] == route_id) & (stop_times["direction_id"] == direction_id)
        ]
        longest = trips["trip_id"].value_counts().idxmax()
        order = trips.loc[trips["trip_id"] == longest].sort_values("seq")["stop_id"].tolist()
        expected = {stop_id: (i + 1) * 10 for i, stop_id in enumerate(order)}
        assert (rows["STOP_ID"].map(expected) == rows["SORT_ORDER"]).all(), route_id


def test_compass_point_names_the_nearest_heading() -> None:
    assert gen.compass_point(38.90, -77.00, 38.91, -77.00) == "N"
    assert gen.compass_point(38.90, -77.00, 38.90, -76.99) == "E"
    assert gen.compass_point(38.90, -77.00, 38.89, -77.001) == "S"
    assert gen.compass_point(38.90, -77.00, 38.901, -77.01) == "W"


def test_period_lookup_requires_the_day_covered_once() -> None:
    lookup = gen.period_lookup()
    assert lookup[0] == "PM Nite"
    assert lookup[6 * 60] == "AM Peak"
    with pytest.raises(ValueError, match="overlap"):
        gen.period_lookup({"A": ("00:00", "13:00"), "B": ("12:00", "00:00")})
    with pytest.raises(ValueError, match="uncovered"):
        gen.period_lookup({"A": ("00:00", "12:00")})
