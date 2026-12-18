"""Regression coverage for the block-free GTFS direct bay preflight."""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path

import pandas as pd
import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts/facilities_tools/gtfs_direct_bay_conflict_checker.py"
)
_spec = importlib.util.spec_from_file_location("gtfs_direct_bay_conflict_checker", SCRIPT)
assert _spec is not None and _spec.loader is not None
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)


def _stop_time(trip: str, seq: int, stop: str, arrival: str, departure: str) -> dict[str, str]:
    return {
        "trip_id": trip,
        "stop_sequence": str(seq),
        "stop_id": stop,
        "arrival_time": arrival,
        "departure_time": departure,
    }


def _calendar(service_id: str, day: str) -> dict[str, str]:
    row = {
        "service_id": service_id,
        "start_date": "20270101",
        "end_date": "20271231",
    }
    for weekday in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
        row[weekday] = (
            "1"
            if weekday == day
            or (
                day == "weekday"
                and weekday in ("monday", "tuesday", "wednesday", "thursday", "friday")
            )
            else "0"
        )
    return row


def _tables() -> dict[str, pd.DataFrame]:
    return {
        "trips": pd.DataFrame(
            [
                {"trip_id": "A", "route_id": "r1", "service_id": "WK", "block_id": "untrusted"},
                {"trip_id": "B", "route_id": "r2", "service_id": "WK", "block_id": "untrusted"},
                {"trip_id": "C", "route_id": "r2", "service_id": "SAT", "block_id": "other"},
            ]
        ),
        "stop_times": pd.DataFrame(
            [
                _stop_time("A", 1, "1", "08:00:00", "08:00:00"),
                _stop_time("A", 2, "BAY", "08:30:00", "08:30:00"),
                _stop_time("B", 1, "BAY", "08:30:00", "08:30:59"),
                _stop_time("B", 2, "2", "09:00:00", "09:00:00"),
                _stop_time("C", 1, "BAY", "08:30:00", "08:30:00"),
                _stop_time("C", 2, "2", "09:00:00", "09:00:00"),
            ]
        ),
        "routes": pd.DataFrame(
            [
                {"route_id": "r1", "route_short_name": "101"},
                {"route_id": "r2", "route_short_name": "102"},
            ]
        ),
        "stops": pd.DataFrame(
            [
                {"stop_id": "1", "stop_code": "1001", "stop_name": "Origin"},
                {"stop_id": "2", "stop_code": "1002", "stop_name": "Destination"},
                {"stop_id": "BAY", "stop_code": "0003", "stop_name": "Bay C"},
            ]
        ),
        "calendar": pd.DataFrame(
            [
                _calendar("WK", "weekday"),
                _calendar("SAT", "saturday"),
            ]
        ),
    }


def test_direct_conflict_ignores_shared_block_and_uses_terminal_times() -> None:
    events, skipped = checker.stop_visit_events(_tables(), ["WK"])
    assert skipped == 0
    out = checker.detect_conflicts(events, "20270712")
    assert len(out) == 1
    assert out.iloc[0]["Stop Code"] == "0003"
    assert out.iloc[0]["Time"] == "08:30"
    assert {out.iloc[0]["Event 1"], out.iloc[0]["Event 2"]} == {"ARRIVAL/DEPARTURE"}
    assert {out.iloc[0]["Trip 1"], out.iloc[0]["Trip 2"]} == {"A", "B"}


def test_no_conflict_when_different_minute_or_bay() -> None:
    data = _tables()
    data["stop_times"].loc[
        (data["stop_times"]["trip_id"] == "B") & (data["stop_times"]["stop_sequence"] == "1"),
        "departure_time",
    ] = "08:31:00"
    data["stop_times"].loc[
        (data["stop_times"]["trip_id"] == "B") & (data["stop_times"]["stop_sequence"] == "1"),
        "arrival_time",
    ] = "08:31:00"
    assert checker.detect_conflicts(checker.stop_visit_events(data, ["WK"])[0], "date").empty


def test_intermediate_stop_arrival_and_departure_conflict() -> None:
    data = _tables()
    data["stop_times"] = pd.DataFrame(
        [
            _stop_time("A", 1, "1", "08:00:00", "08:00:00"),
            _stop_time("A", 2, "BAY", "08:30:00", "08:31:00"),
            _stop_time("A", 3, "2", "09:00:00", "09:00:00"),
            _stop_time("B", 1, "1", "08:00:00", "08:00:00"),
            _stop_time("B", 2, "BAY", "08:31:00", "08:31:00"),
            _stop_time("B", 3, "2", "09:00:00", "09:00:00"),
        ]
    )
    events, skipped = checker.stop_visit_events(data, ["WK"])
    assert skipped == 0
    out = checker.detect_conflicts(events, "date")
    intermediate = out[(out["Stop ID"] == "BAY") & (out["Time"] == "08:31")]
    assert len(intermediate) == 1
    assert intermediate.iloc[0]["Stop Sequence 1"] == "2"
    assert intermediate.iloc[0]["Stop Sequence 2"] == "2"


def test_scheduled_hold_counts_each_minute_not_just_endpoints() -> None:
    data = _tables()
    data["stop_times"] = pd.DataFrame(
        [
            _stop_time("A", 1, "1", "08:00:00", "08:00:00"),
            _stop_time("A", 2, "BAY", "08:30:00", "08:33:00"),
            _stop_time("A", 3, "2", "09:00:00", "09:00:00"),
            _stop_time("B", 1, "BAY", "08:32:00", "08:32:00"),
            _stop_time("B", 2, "2", "09:00:00", "09:00:00"),
        ]
    )
    events, _ = checker.stop_visit_events(data, ["WK"])
    out = checker.detect_conflicts(events, "date")
    assert len(out[(out["Stop ID"] == "BAY") & (out["Time"] == "08:32")]) == 1
    assert set(out.loc[out["Time"] == "08:32", ["Event 1", "Event 2"]].iloc[0]) == {
        "DWELL",
        "ARRIVAL/DEPARTURE",
    }


def test_different_minutes_without_explicit_hold_do_not_conflict() -> None:
    data = _tables()
    data["stop_times"].loc[
        (data["stop_times"]["trip_id"] == "B") & (data["stop_times"]["stop_sequence"] == "1"),
        ["arrival_time", "departure_time"],
    ] = "08:31:00"
    events, _ = checker.stop_visit_events(data, ["WK"])
    assert checker.detect_conflicts(events, "date").empty


def test_reject_departure_before_arrival() -> None:
    data = _tables()
    data["stop_times"].loc[
        (data["stop_times"]["trip_id"] == "B") & (data["stop_times"]["stop_sequence"] == "1"),
        ["arrival_time", "departure_time"],
    ] = ["08:33:00", "08:30:00"]
    with pytest.raises(ValueError, match="departs before it arrives"):
        checker.stop_visit_events(data, ["WK"])


def test_service_date_prevents_other_day_false_positive() -> None:
    data = _tables()
    assert checker.select_service_ids(data, "20270712", []) == ["WK"]
    assert checker.select_service_ids(data, "20270710", []) == ["SAT"]
    assert len(checker.detect_conflicts(checker.stop_visit_events(data, ["SAT"])[0], "date")) == 0


def test_calendar_dates_exception_and_calendar_dates_only() -> None:
    data = _tables()
    data["calendar_dates"] = pd.DataFrame(
        [
            {"service_id": "WK", "date": "20270712", "exception_type": "2"},
            {"service_id": "SAT", "date": "20270712", "exception_type": "1"},
        ]
    )
    assert checker.select_service_ids(data, "20270712", []) == ["SAT"]
    del data["calendar"]
    assert checker.select_service_ids(data, "20270712", []) == ["SAT"]


def test_filters_and_no_matches() -> None:
    data = _tables()
    assert len(checker.stop_visit_events(data, ["WK"], stop_codes=["0003"])[0]) == 2
    with pytest.raises(ValueError, match="No stop visits match"):
        checker.stop_visit_events(data, ["WK"], stop_ids=["nonexistent"])


def test_gtfs_times_over_24_hours_remain_distinct() -> None:
    assert checker.scheduled_minute("24:30:59") == 1470
    assert checker.scheduled_minute("00:30:01") == 30


def test_one_trip_never_conflicts_with_itself() -> None:
    data = _tables()
    data["trips"] = data["trips"][data["trips"]["trip_id"] == "A"].copy()
    data["stop_times"] = pd.DataFrame(
        [
            _stop_time("A", 1, "BAY", "08:30:00", "08:30:00"),
        ]
    )
    events, skipped = checker.stop_visit_events(data, ["WK"])
    assert len(events) == 1
    assert skipped == 0
    assert checker.detect_conflicts(events, "date").empty


def test_selected_frequency_template_is_rejected() -> None:
    data = _tables()
    data["frequencies"] = pd.DataFrame([{"trip_id": "A", "start_time": "08:00:00"}])
    with pytest.raises(ValueError, match="frequencies.txt"):
        checker.stop_visit_events(data, ["WK"])


def test_partially_timed_stop_visit_uses_known_arrival() -> None:
    data = _tables()
    data["stop_times"].loc[
        (data["stop_times"]["trip_id"] == "B") & (data["stop_times"]["stop_sequence"] == "1"),
        "departure_time",
    ] = ""
    events, skipped = checker.stop_visit_events(data, ["WK"])
    assert skipped == 0
    assert len(checker.detect_conflicts(events, "date")) == 1


def test_fully_untimed_visit_skipped_with_disclosure() -> None:
    data = _tables()
    data["stop_times"].loc[
        (data["stop_times"]["trip_id"] == "B") & (data["stop_times"]["stop_sequence"] == "1"),
        ["arrival_time", "departure_time"],
    ] = ""
    events, skipped = checker.stop_visit_events(data, ["WK"])
    assert skipped == 1
    assert checker.detect_conflicts(events, "date").empty


def test_requires_service_selection() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        checker.select_service_ids(_tables(), "", [])
    with pytest.raises(ValueError, match="exactly one"):
        checker.select_service_ids(_tables(), "20270712", ["WK"])


def test_zip_nested_folder_and_write_header_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _tables()
    data["trips"] = data["trips"].loc[lambda frame: frame["trip_id"] == "A"]
    feed = tmp_path / "gtfs.zip"
    with zipfile.ZipFile(feed, "w") as archive:
        for name, frame in data.items():
            archive.writestr(f"feed/{name}.txt", frame.to_csv(index=False))
    monkeypatch.setattr(checker, "GTFS_PATH", str(feed))
    monkeypatch.setattr(checker, "OUTPUT_FOLDER", str(tmp_path / "output"))
    monkeypatch.setattr(checker, "SERVICE_DATE", "20270712")
    monkeypatch.setattr(checker, "CALENDAR_SERVICE_IDS", [])
    monkeypatch.setattr(checker, "STOP_ID_FILTER", [])
    monkeypatch.setattr(checker, "STOP_CODE_FILTER", [])
    assert checker.run().empty
    report = tmp_path / "output" / checker.OUTPUT_FILENAME
    assert list(pd.read_csv(report).columns) == checker.OUTPUT_COLUMNS
    assert "CONFLICT_PAIRS=0" in (tmp_path / "output" / checker.RUN_LOG_FILENAME).read_text()
