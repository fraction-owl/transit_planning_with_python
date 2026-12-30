"""Regression tests for running the schedule workflow from paired TIDES tables."""

import shutil
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import load_workbook

from scripts.operations_tools import runtime_workflow as workflow


def _tables(day: str = "2026-03-02") -> tuple[pd.DataFrame, pd.DataFrame]:
    """A 25-minute schedule with different trip, arrival and departure clocks."""
    trips = pd.DataFrame(
        {
            "service_date": [day],
            "trip_id_performed": ["001"],
            "route_id": ["R1"],
            "direction_id": ["0"],
            "trip_id_scheduled": ["T1"],
            "pattern_id": ["P01"],
            "schedule_trip_start": [day + "T07:00"],
            "schedule_trip_end": [day + "T07:25"],
            "actual_trip_start": [day + "T06:57"],
            "actual_trip_end": [day + "T07:33"],
            "trip_type": ["In service"],
            "schedule_relationship": ["Scheduled"],
        }
    )
    stops = pd.DataFrame(
        {
            "service_date": day,
            "trip_id_performed": "001",
            "trip_stop_sequence": range(1, 7),
            "scheduled_stop_sequence": range(1, 7),
            "stop_id": [f"S{i}" for i in range(1, 7)],
            "timepoint": True,
            "schedule_arrival_time": [f"{day}T07:{m:02d}" for m in range(0, 26, 5)],
            "schedule_departure_time": [f"{day}T07:{m:02d}" for m in range(0, 26, 5)],
            "actual_arrival_time": [f"{day}T07:{m:02d}" for m in (0, 5, 10, 16, 21, 28)],
            "actual_departure_time": [f"{day}T07:{m:02d}" for m in (1, 7, 11, 18, 22, 33)],
            "schedule_relationship": "Scheduled",
        }
    )
    return trips, stops


def _config(
    tmp_path: Path, trips: pd.DataFrame, stops: pd.DataFrame, ext: str = "csv"
) -> workflow.Settings:
    folder = tmp_path / "inputs"
    folder.mkdir(exist_ok=True)
    for name, frame in [("trips_performed", trips), ("stop_visits", stops)]:
        path = folder / f"{name}_2026-03.{ext}"
        if ext == "parquet":
            pytest.importorskip("pyarrow")
            frame.to_parquet(path, index=False)
        else:
            frame.to_csv(path, index=False)
    return workflow.Settings(
        trips_performed_path=folder,
        stop_visits_path=folder,
        output_dir=tmp_path / "out",
        stages=(2, 3),
        gtfs_path=tmp_path / "gtfs",
        gtfs_service_date="2026-03-02",
        min_observations=1,
        routes=("R1",),
    )


@pytest.mark.parametrize("ext", ["csv", "parquet"])
def test_tides_workflow_all_stages(tmp_path: Path, ext: str) -> None:
    """Both formats produce the same recommendation workbook and daily CSVs."""
    trips, stops = _tables()
    cfg = _config(tmp_path, trips, stops.iloc[::-1], ext)
    shutil.copytree("tests/fixtures/gtfs/gtfs_basic", cfg.gtfs_path)
    (cfg.gtfs_path / "frequencies.txt").unlink()
    result = workflow.run(replace(cfg, stages=(1, 2, 3, 4)))
    assert not result["failed"]
    assert result["trips"]["Median min"].tolist() == [27]
    assert result["observations"].actual.tolist() == [6, 4, 7, 4, 6]
    assert result["observations"].observed_dwell.iloc[0] == 2
    assert set(result["segments"].basis) == {"GTFS"}
    folder = result["output"] / "data"
    daily = pd.read_csv(folder / "2_observed_trips_by_date.csv", dtype=str)
    assert daily.trip_id.tolist() == ["001"]
    assert daily.runtime_status.tolist() == ["complete"]
    assert result["trips"]["N incomplete"].item() == 0
    observed = pd.read_csv(folder / "3_observed_segments.csv")
    assert observed.recommended_min.tolist() == [6, 4, 7, 4, 6]
    book = load_workbook(result["files"][0], read_only=True)
    assert any(name.startswith("Recommend_") for name in book.sheetnames)
    assert {"2_Observed_trips", "3_Observed_segments"}.issubset(book.sheetnames)
    book.close()


@pytest.mark.parametrize(
    "incomplete", ["missing_origin", "missing_end", "skipped", "invalid_clock", "blank_departure"]
)
def test_partial_trip_keeps_intact_segments(tmp_path: Path, incomplete: str) -> None:
    trips, stops = _tables()
    if incomplete == "missing_origin":
        stops = stops.iloc[1:]
    if incomplete == "missing_end":
        stops = stops.iloc[:-1]
    if incomplete == "skipped":
        stops.loc[5, "schedule_relationship"] = "Skipped"
    if incomplete == "invalid_clock":
        trips.loc[0, "actual_trip_end"] = "2026-03-02T06:56"
    if incomplete == "blank_departure":
        stops.loc[0, "actual_departure_time"] = ""
    cfg = _config(tmp_path, trips, stops)
    result = workflow.run(cfg)
    assert not result["failed"]
    assert result["trips"]["N before trim"].item() == 0
    assert result["trips"]["N listed"].item() == result["trips"]["N incomplete"].item() == 1
    daily = pd.read_csv(result["output"] / "data/2_observed_trips_by_date.csv")
    expected = {
        "missing_origin": "unverified_origin_departure",
        "blank_departure": "unverified_origin_departure",
        "missing_end": "unverified_terminal_arrival",
        "skipped": "unverified_terminal_arrival",
        "invalid_clock": "invalid_trip_clock",
    }
    assert daily.runtime_status.item() == expected[incomplete]
    obs = result["observations"]
    assert obs.loc[obs.from_id.eq("S4"), "actual"].item() == 4
    assert obs.actual.count() == (5 if incomplete == "invalid_clock" else 4)
    assert set(obs.basis) == {"TIDES"}


def test_missing_timepoint_is_never_bridged(tmp_path: Path) -> None:
    trips, stops = _tables()
    cfg = _config(tmp_path, trips, stops.drop(index=2))
    result = workflow.run(cfg)
    obs = result["observations"]
    assert list(zip(obs.from_id, obs.to_id)) == [("S1", "S2"), ("S4", "S5"), ("S5", "S6")]
    assert result["trips"]["Median min"].item() == 27
    shutil.copytree("tests/fixtures/gtfs/gtfs_basic", cfg.gtfs_path)
    (cfg.gtfs_path / "frequencies.txt").unlink()
    obs = workflow.run(cfg)["observations"]
    assert obs.actual.isna().tolist() == [False, True, True, False, False]


def test_join_filters_and_conflicting_exports(tmp_path: Path) -> None:
    trips, stops = _tables()
    other, observed = _tables("2026-03-03")
    other["schedule_relationship"] = "Canceled"
    third, extra = _tables("2026-03-04")
    third["trip_type"] = "Pullout"
    fourth, later = _tables("2026-03-05")
    later.loc[5, "actual_arrival_time"] = "2026-03-05T07:30"
    cfg = _config(
        tmp_path,
        pd.concat([trips, other, third, fourth]),
        pd.concat([stops, observed, extra, later]),
    )
    runtime, visits = workflow.load_tides(cfg, None)
    assert runtime.actual.tolist() == [27, 29]
    assert len(visits) == 12
    assert len(workflow.load_tides(replace(cfg, exclude_dates=("2026-03-05",)), None)[0]) == 1
    with pytest.raises(ValueError, match="both"):
        workflow.run(replace(cfg, stop_visits_path=None))
    with pytest.raises(ValueError, match="legacy"):
        workflow.run(replace(cfg, runtime_path=tmp_path / "raw.csv"))
    stops.loc[1, "stop_id"] = "Other"
    stops.to_csv(cfg.output_dir.parent / "inputs/stop_visits_copy.csv", index=False)
    with pytest.raises(ValueError, match="Conflicting stop_visits"):
        workflow.run(cfg)


def test_tides_cli_and_legacy_parity(tmp_path: Path) -> None:
    trips, stops = _tables()
    cfg = _config(tmp_path, trips, stops)
    assert (
        workflow.main(
            argv=[
                "--trips-performed",
                str(cfg.trips_performed_path),
                "--stop-visits",
                str(cfg.stop_visits_path),
                "--output",
                str(cfg.output_dir),
                "--stages",
                "2",
                "3",
            ]
        )
        == 0
    )
    out = next((cfg.output_dir / "runtime_workflow").iterdir()) / "data"
    runtime = tmp_path / "runtime.csv"
    points = tmp_path / "points.csv"
    runtime.write_text(
        "date,route,direction,trip_id,trip_scheduled_start_time_only,"
        "trip_scheduled_finish_time_only,trip_actual_start_time_only,trip_actual_finish_time_only\n"
        "2026-03-02,R1,0,001,07:00,07:25,07:01,07:28\n",
        encoding="utf-8",
    )
    stops.rename(
        columns={
            "service_date": "date",
            "trip_id_performed": "trip_id",
            "trip_stop_sequence": "timepoint_order",
            "stop_id": "timepoint_id",
            "schedule_departure_time": "timepoint_scheduled_time_only",
            "actual_departure_time": "timepoint_departure_time_raw",
            "actual_arrival_time": "timepoint_arrival_time_raw",
        }
    ).assign(route="R1", direction="0", timepoint_actual_time_only="").to_csv(points, index=False)
    legacy = workflow.run(
        replace(
            cfg,
            trips_performed_path=None,
            stop_visits_path=None,
            runtime_path=runtime,
            timepoint_path=points,
        )
    )
    assert not legacy["failed"]
    for table, fields in [
        ("2_observed_trips_by_date", ["scheduled_min", "actual_min"]),
        (
            "3_observed_segments_by_date",
            ["scheduled_interval_min", "observed_interval_min", "observed_dwell_min"],
        ),
    ]:
        expected = pd.read_csv(legacy["output"] / "data" / f"{table}.csv")[fields]
        pd.testing.assert_frame_equal(pd.read_csv(out / f"{table}.csv")[fields], expected)
