"""Tests for peak_vehicle_requirement (PVR from GTFS blocks plus optional TODS)."""

from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd
import pytest

import scripts.gtfs_exports.peak_vehicle_requirement as target

FIXTURES = Path(__file__).parent / "fixtures"
GTFS_ZIP = FIXTURES / "gtfs" / "mock_gtfs_dc.zip"
TODS_ZIP = FIXTURES / "tods" / "mock_tods_dc.zip"
BUS_EXAMPLE = FIXTURES / "tods" / "tods_bus_example"

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")
ALL_DAYS = (*WEEKDAYS, "saturday", "sunday")
TUESDAY = "20270105"


def write_feed(folder: Path, tables: dict[str, list[dict[str, str]]]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, rows in tables.items():
        fields = list(dict.fromkeys(k for row in rows for k in row))
        with (folder / name).open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
    return folder


def calendar_row(service: str, days: tuple[str, ...] = WEEKDAYS) -> dict[str, str]:
    return {
        "service_id": service,
        **{d: "1" if d in days else "0" for d in ALL_DAYS},
        "start_date": "20270101",
        "end_date": "20270131",
    }


def trip_rows(trips: list[tuple]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Expand (trip_id, route_id, service_id, block_id, [(stop, time), ...]) tuples."""
    trip_table, stop_times = [], []
    for trip_id, route_id, service_id, block_id, calls in trips:
        trip_table.append(
            {
                "route_id": route_id,
                "service_id": service_id,
                "trip_id": trip_id,
                "block_id": block_id,
            }
        )
        for seq, (stop, time) in enumerate(calls, start=1):
            stop_times.append(
                {
                    "trip_id": trip_id,
                    "arrival_time": time,
                    "departure_time": time,
                    "stop_id": stop,
                    "stop_sequence": str(seq),
                }
            )
    return trip_table, stop_times


def make_feed(
    folder: Path,
    trips: list[tuple],
    calendar: list[dict[str, str]] | None = None,
    calendar_dates: list[dict[str, str]] | None = None,
) -> Path:
    """Write a small GTFS feed: stops A and B, bus routes R1 and R2, streetcar R9."""
    trip_table, stop_times = trip_rows(trips)
    tables = {
        "routes.txt": [
            {"route_id": "R1", "route_short_name": "1", "route_type": "3"},
            {"route_id": "R2", "route_short_name": "2", "route_type": "3"},
            {"route_id": "R9", "route_short_name": "9", "route_type": "0"},
        ],
        "stops.txt": [
            {"stop_id": "A", "stop_name": "Alpha", "stop_lat": "38.90", "stop_lon": "-77.03"},
            {"stop_id": "B", "stop_name": "Bravo", "stop_lat": "38.95", "stop_lon": "-77.03"},
        ],
        "trips.txt": trip_table,
        "stop_times.txt": stop_times,
        "calendar.txt": calendar if calendar is not None else [calendar_row("WK")],
    }
    if calendar_dates:
        tables["calendar_dates.txt"] = calendar_dates
    return write_feed(folder, tables)


def trip(
    trip_id: str, block: str, start: str, end: str, route: str = "R1", svc: str = "WK"
) -> tuple:
    return (trip_id, route, svc, block, [("A", start), ("B", end)])


def run_pvr(tmp_path: Path, gtfs: Path, *extra: str) -> dict[str, pd.DataFrame]:
    """Run main() and return every output table, blanks kept as empty strings."""
    out = tmp_path / "out"
    args = ["--gtfs", str(gtfs), "--output-dir", str(out), *extra]
    if "--tods" not in extra:
        args.append("--no-tods")
    assert target.main(args) == 0
    names = {
        "day_type": target.DAY_TYPE_FILENAME,
        "service_set": target.SERVICE_SET_FILENAME,
        "route": target.ROUTE_FILENAME,
        "garage": target.GARAGE_FILENAME,
        "time_period": target.TIME_PERIOD_FILENAME,
        "profile": target.PROFILE_FILENAME,
        "vehicle": target.VEHICLE_FILENAME,
    }
    return {
        key: pd.read_csv(out / name, dtype=str, keep_default_na=False)
        for key, name in names.items()
    }


def only_set(tables: dict[str, pd.DataFrame]) -> pd.Series:
    assert len(tables["service_set"]) == 1
    return tables["service_set"].iloc[0]


# =============================================================================
# FORMATTING
# =============================================================================


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "00:00"), (3661, "01:01:01"), (90000, "25:00"), (-600, "-00:10")],
)
def test_format_clock(seconds: int, text: str) -> None:
    assert target.format_clock(seconds) == text


# =============================================================================
# COUNTING
# =============================================================================


def test_tods_bus_example_counts_pull_out_to_pull_in(tmp_path: Path) -> None:
    tables = run_pvr(
        tmp_path,
        BUS_EXAMPLE / "gtfs",
        "--tods",
        str(BUS_EXAMPLE / "tods"),
        "--service-date",
        "20260106",
    )
    summary = only_set(tables)
    assert summary["pvr"] == "1"
    assert summary["peak_windows"] == "09:45-15:00"
    vehicle = tables["vehicle"].iloc[0]
    assert (vehicle["garage_id"], vehicle["garage_name"]) == ("G", "Example Garage")
    assert (vehicle["start_basis"], vehicle["end_basis"]) == ("TODS pull-out", "TODS pull-in")
    assert vehicle["hours_out"] == "5.25"


def test_without_tods_a_vehicle_runs_first_trip_to_last_plus_allowances(tmp_path: Path) -> None:
    plain = run_pvr(tmp_path / "plain", BUS_EXAMPLE / "gtfs", "--service-date", "20260106")
    assert only_set(plain)["peak_windows"] == "10:00-14:50"
    assert plain["vehicle"].iloc[0]["garage_name"] == target.UNASSIGNED_GARAGE
    padded = run_pvr(
        tmp_path / "padded",
        BUS_EXAMPLE / "gtfs",
        "--service-date",
        "20260106",
        "--pull-out-allowance",
        "15",
        "--pull-in-allowance",
        "10",
    )
    assert only_set(padded)["peak_windows"] == "09:45-15:00"


def test_vehicles_meeting_at_one_instant_are_not_counted_twice(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [trip("T1", "B1", "07:00:00", "08:00:00"), trip("T2", "B2", "08:00:00", "09:00:00")],
    )
    summary = only_set(run_pvr(tmp_path, gtfs, "--service-date", TUESDAY))
    assert summary["pvr"] == "1"
    assert summary["peak_windows"] == "07:00-09:00"


def test_overlapping_blocks_set_the_peak(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [trip("T1", "B1", "07:00:00", "09:00:00"), trip("T2", "B2", "08:00:00", "10:00:00")],
    )
    tables = run_pvr(tmp_path, gtfs, "--service-date", TUESDAY)
    summary = only_set(tables)
    assert (summary["pvr"], summary["peak_windows"]) == ("2", "08:00-09:00")
    assert summary["peak_minutes"] == "60.0"
    assert tables["vehicle"]["out_at_system_peak"].tolist() == ["True", "True"]


def test_release_gap_returns_a_vehicle_to_the_garage(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [
            trip("AM", "B1", "06:00:00", "07:00:00"),
            trip("PM", "B1", "15:00:00", "16:00:00"),
            trip("MID", "B2", "10:00:00", "11:00:00"),
        ],
    )
    held = only_set(run_pvr(tmp_path / "held", gtfs, "--service-date", TUESDAY))
    assert (held["pvr"], held["vehicle_pieces"]) == ("2", "2")
    released = only_set(
        run_pvr(tmp_path / "released", gtfs, "--service-date", TUESDAY, "--release-gap", "120")
    )
    assert (released["pvr"], released["vehicle_pieces"]) == ("1", "3")


def test_tods_pull_in_and_pull_out_split_a_block(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [
            trip("AM", "B1", "06:00:00", "07:00:00"),
            trip("PM", "B1", "15:00:00", "16:00:00"),
            trip("MID", "B2", "10:00:00", "11:00:00"),
        ],
    )
    moves = [
        ("PO1", "pull-out", "G", "05:30:00", "A", "06:00:00"),
        ("PI1", "pull-in", "B", "07:00:00", "G", "07:30:00"),
        ("PO2", "pull-out", "G", "14:30:00", "A", "15:00:00"),
        ("PI2", "pull-back", "B", "16:00:00", "G", "16:30:00"),
    ]
    tods = write_feed(
        tmp_path / "tods",
        {
            "trips_supplement.txt": [
                {
                    "route_id": "R1",
                    "service_id": "WK",
                    "trip_id": t,
                    "block_id": "B1",
                    "TODS_trip_type": kind,
                }
                for t, kind, *_ in moves
            ],
            "stop_times_supplement.txt": [
                row
                for t, _kind, a, ta, b, tb in moves
                for row in (
                    {
                        "trip_id": t,
                        "arrival_time": ta,
                        "departure_time": ta,
                        "stop_id": a,
                        "stop_sequence": "1",
                    },
                    {
                        "trip_id": t,
                        "arrival_time": tb,
                        "departure_time": tb,
                        "stop_id": b,
                        "stop_sequence": "2",
                    },
                )
            ],
            "stops_supplement.txt": [
                {
                    "stop_id": "G",
                    "stop_name": "Garage",
                    "stop_lat": "38.8",
                    "stop_lon": "-77.0",
                    "TODS_location_type": "garage",
                }
            ],
        },
    )
    tables = run_pvr(tmp_path, gtfs, "--tods", str(tods), "--service-date", TUESDAY)
    summary = only_set(tables)
    assert (summary["pvr"], summary["vehicle_pieces"], summary["blocks_with_tods"]) == (
        "1",
        "3",
        "1",
    )
    b1 = tables["vehicle"].loc[tables["vehicle"]["block_id"] == "B1"]
    assert b1[["pull_out", "pull_in"]].to_numpy().tolist() == [
        ["05:30", "07:30"],
        ["14:30", "16:30"],
    ]
    assert set(b1["garage_name"]) == {"Garage"}


def test_overlapping_trips_in_one_block_need_two_vehicles(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [trip("T1", "B1", "07:00:00", "08:00:00"), trip("T2", "B1", "07:30:00", "08:30:00")],
    )
    summary = only_set(run_pvr(tmp_path, gtfs, "--service-date", TUESDAY))
    assert (summary["pvr"], summary["multi_vehicle_blocks"]) == ("2", "1")
    assert "overlap in time" in caplog.text


def test_terminal_dwell_at_a_hand_off_is_one_vehicle(tmp_path: Path) -> None:
    # T1 holds stop B until 08:05 and T2 arrives there at 08:03: the hold times
    # overlap, but the trips themselves (06:58-08:00 and 08:10-09:00) do not.
    gtfs = make_feed(tmp_path / "gtfs", [])
    write_feed(
        gtfs,
        {
            "trips.txt": [
                {"route_id": "R1", "service_id": "WK", "trip_id": t, "block_id": "B1"}
                for t in ("T1", "T2")
            ],
            "stop_times.txt": [
                {
                    "trip_id": "T1",
                    "arrival_time": "06:55:00",
                    "departure_time": "06:58:00",
                    "stop_id": "A",
                    "stop_sequence": "1",
                },
                {
                    "trip_id": "T1",
                    "arrival_time": "08:00:00",
                    "departure_time": "08:05:00",
                    "stop_id": "B",
                    "stop_sequence": "2",
                },
                {
                    "trip_id": "T2",
                    "arrival_time": "08:03:00",
                    "departure_time": "08:10:00",
                    "stop_id": "B",
                    "stop_sequence": "1",
                },
                {
                    "trip_id": "T2",
                    "arrival_time": "09:00:00",
                    "departure_time": "09:02:00",
                    "stop_id": "A",
                    "stop_sequence": "2",
                },
            ],
        },
    )
    summary = only_set(run_pvr(tmp_path, gtfs, "--service-date", TUESDAY))
    assert (summary["pvr"], summary["multi_vehicle_blocks"]) == ("1", "0")
    assert summary["peak_windows"] == "06:55-09:02"


def test_trips_without_block_id_each_count_as_a_vehicle(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [trip("T1", "", "07:00:00", "08:00:00"), trip("T2", "", "07:30:00", "09:00:00")],
    )
    summary = only_set(run_pvr(tmp_path, gtfs, "--service-date", TUESDAY))
    assert (summary["pvr"], summary["trips_without_block"]) == ("2", "2")


def test_layover_counts_toward_the_next_trip_route(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [
            trip("T1", "B1", "07:00:00", "07:50:00", route="R1"),
            trip("T2", "B1", "08:00:00", "08:50:00", route="R2"),
            trip("T3", "B2", "07:55:00", "08:30:00", route="R1"),
        ],
    )
    tables = run_pvr(tmp_path, gtfs, "--service-date", TUESDAY)
    summary = only_set(tables)
    assert (summary["pvr"], summary["system_peak_time"]) == ("2", "07:55")
    routes = tables["route"].set_index("route_id")
    # At 07:55 block B1 waits for its route 2 trip, so it counts toward route 2.
    assert routes.loc["R1", "vehicles_at_system_peak"] == "1"
    assert routes.loc["R2", "vehicles_at_system_peak"] == "1"
    assert routes.loc["R1", "interlined_blocks"] == "1"
    assert routes.loc["R1", "peak_vehicles"] == "1"


def test_profile_and_time_periods_keep_a_short_peak(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [trip("T1", "B1", "07:00:00", "09:00:00"), trip("T2", "B2", "07:05:00", "07:07:00")],
    )
    tables = run_pvr(tmp_path, gtfs, "--service-date", TUESDAY)
    profile = tables["profile"].set_index("bin_start")["vehicles"]
    assert profile["07:00"] == "2" and profile["07:15"] == "1"
    system = tables["time_period"].loc[tables["time_period"]["level"] == "system"].iloc[0]
    assert (system["AM Peak"], system["Midday"]) == ("2", "0")


# =============================================================================
# DAY TYPES, FILTERS AND GARAGES
# =============================================================================


def test_day_types_report_the_typical_and_highest_schedules(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [
            trip("BASE", "B1", "07:00:00", "08:00:00", svc="WK"),
            trip("SCHOOL", "B2", "07:30:00", "08:15:00", svc="SCH"),
            trip("HOLIDAY", "B3", "10:00:00", "11:00:00", svc="HOL"),
        ],
        calendar=[calendar_row("WK")],
        calendar_dates=[
            *(
                {"service_id": "SCH", "date": d, "exception_type": "1"}
                for d in ("20270105", "20270106", "20270107")
            ),
            {"service_id": "WK", "date": "20270118", "exception_type": "2"},
            {"service_id": "HOL", "date": "20270118", "exception_type": "1"},
        ],
    )
    tables = run_pvr(tmp_path, gtfs, "--start-date", "20270101", "--end-date", "20270129")
    days = tables["day_type"].set_index("day_type")
    weekday = days.loc["Weekday"]
    assert (weekday["typical_service_ids"], weekday["typical_pvr"]) == ("WK", "1")
    assert (weekday["highest_service_ids"], weekday["highest_pvr"]) == ("SCH|WK", "2")
    assert weekday["highest_days"] == "3"
    # New Year's Day runs the weekday schedule; that does not make it the holiday one.
    holiday = days.loc["Holiday"]
    assert (holiday["days_with_service"], holiday["typical_service_ids"]) == ("2", "HOL")
    assert len(tables["service_set"]) == 3


def test_route_filters_leave_routes_out(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [
            trip("T1", "B1", "07:00:00", "09:00:00", route="R1"),
            trip("T2", "B2", "07:00:00", "09:00:00", route="R2"),
            trip("T9", "B9", "07:00:00", "09:00:00", route="R9"),
        ],
    )
    assert only_set(run_pvr(tmp_path / "all", gtfs, "--service-date", TUESDAY))["pvr"] == "3"
    bus = run_pvr(tmp_path / "bus", gtfs, "--service-date", TUESDAY, "--route-type", "3")
    assert only_set(bus)["pvr"] == "2"
    one = run_pvr(
        tmp_path / "one",
        gtfs,
        "--service-date",
        TUESDAY,
        "--route-type",
        "3",
        "--exclude-route",
        "2",
    )
    assert only_set(one)["pvr"] == "1"


def test_unknown_route_filter_is_a_configuration_error(tmp_path: Path) -> None:
    gtfs = make_feed(tmp_path / "gtfs", [trip("T1", "B1", "07:00:00", "08:00:00")])
    args = ["--gtfs", str(gtfs), "--no-tods", "--output-dir", str(tmp_path / "out")]
    assert target.main([*args, "--exclude-route", "99"]) == 2


def test_garage_assignment_file_places_vehicles_without_tods(tmp_path: Path) -> None:
    gtfs = make_feed(
        tmp_path / "gtfs",
        [
            trip("T1", "B1", "07:00:00", "09:00:00", route="R1"),
            trip("T2", "B2", "08:00:00", "10:00:00", route="R2"),
        ],
    )
    garages = tmp_path / "garages.csv"
    garages.write_text("route_id,garage\nR1,North\n", encoding="utf-8")
    tables = run_pvr(tmp_path, gtfs, "--service-date", TUESDAY, "--garage-assignment", str(garages))
    by_garage = tables["garage"].set_index("garage_name")
    assert by_garage.loc["North", "garage_source"] == "assignment file"
    assert by_garage.loc["North", "vehicles_at_system_peak"] == "1"
    assert by_garage.loc[target.UNASSIGNED_GARAGE, "vehicles_at_system_peak"] == "1"
    assert only_set(tables)["pieces_without_garage"] == "1"


# =============================================================================
# CLI AND THE MOCK FEED
# =============================================================================


def test_main_returns_2_for_placeholders() -> None:
    assert target.main([]) == 2


def test_release_gap_shorter_than_the_allowances_is_rejected(tmp_path: Path) -> None:
    args = ["--gtfs", str(GTFS_ZIP), "--no-tods", "--output-dir", str(tmp_path)]
    assert (
        target.main(
            [
                *args,
                "--release-gap",
                "15",
                "--pull-out-allowance",
                "10",
                "--pull-in-allowance",
                "10",
            ]
        )
        == 2
    )


def test_frequency_based_trips_stop_the_run(tmp_path: Path) -> None:
    gtfs = make_feed(tmp_path / "gtfs", [trip("T1", "B1", "07:00:00", "08:00:00")])
    write_feed(
        gtfs,
        {
            "frequencies.txt": [
                {
                    "trip_id": "T1",
                    "start_time": "07:00:00",
                    "end_time": "09:00:00",
                    "headway_secs": "600",
                }
            ]
        },
    )
    args = ["--gtfs", str(gtfs), "--no-tods", "--output-dir", str(tmp_path / "out")]
    assert target.main(args) == 1


def test_mock_feed_pvr_by_day_type_and_breakdowns_add_up(tmp_path: Path) -> None:
    tables = run_pvr(tmp_path, GTFS_ZIP, "--tods", str(TODS_ZIP))
    days = tables["day_type"].set_index("day_type")
    # Counted independently from the fixture's block spans (pull-out to pull-in).
    assert days["typical_pvr"].to_dict() == {
        "Weekday": "32",
        "Saturday": "14",
        "Sunday": "13",
        "Holiday": "3",
    }
    for row in tables["service_set"].to_dict("records"):
        sid = row["service_ids"]
        pvr = int(row["pvr"])
        for key in ("route", "garage"):
            sub = tables[key].loc[tables[key]["service_ids"] == sid]
            assert sub["vehicles_at_system_peak"].astype(int).sum() == pvr
        vehicles = tables["vehicle"].loc[tables["vehicle"]["service_ids"] == sid]
        assert (vehicles["out_at_system_peak"] == "True").sum() == pvr
        assert vehicles["start_basis"].eq("TODS pull-out").all()
        profile = tables["profile"].loc[tables["profile"]["service_ids"] == sid]
        assert profile["vehicles"].astype(int).max() == pvr
    log = (tmp_path / "out" / target.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert "GARAGE_RELEASE_GAP_MIN: Optional[int] =" in log  # Verbatim CONFIGURATION block.
