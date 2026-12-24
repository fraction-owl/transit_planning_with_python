"""Tests for runtime_workflow's GTFS schedule loader."""

import shutil
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from scripts.operations_tools import runtime_workflow

GTFS_FIXTURE = Path("tests/fixtures/gtfs/gtfs_basic")


@pytest.mark.parametrize("short_names", ["absent", "blank"])
def test_load_schedule_selects_route_by_id_without_short_names(
    tmp_path: Path, short_names: str
) -> None:
    gtfs = tmp_path / "gtfs"
    shutil.copytree(GTFS_FIXTURE, gtfs)
    routes = pd.read_csv(gtfs / "routes.txt", dtype=str)
    if short_names == "absent":
        routes = routes.drop(columns="route_short_name")
    else:
        routes["route_short_name"] = ""
    routes.to_csv(gtfs / "routes.txt", index=False)

    cfg = runtime_workflow.Settings(
        gtfs_path=gtfs,
        gtfs_service_date="2026-03-02",
        routes=("R2",),
        output_dir=tmp_path / "out",
    )
    trips = runtime_workflow.load_schedule(cfg)["trips"]
    assert len(trips) == 3
    assert set(trips["route"]) == {"R2"}


@pytest.fixture()
def feed(tmp_path: Path) -> Path:
    """Copy the basic feed without frequencies.txt, so every route can be exported."""
    gtfs = tmp_path / "gtfs"
    shutil.copytree(GTFS_FIXTURE, gtfs)
    (gtfs / "frequencies.txt").unlink()
    return gtfs


def _settings(gtfs: Path, routes: tuple[str, ...] = (), **changes: object) -> Any:
    return runtime_workflow.Settings(
        gtfs_path=gtfs,
        gtfs_service_date="2026-03-02",
        routes=routes,
        output_dir=gtfs.parent / "out",
        **changes,
    )


def test_shipped_routes_are_empty() -> None:
    assert runtime_workflow.ROUTES == ()


def test_empty_routes_match_listing_every_route(feed: Path) -> None:
    every = runtime_workflow.load_schedule(_settings(feed))
    listed = runtime_workflow.load_schedule(_settings(feed, ("R1", "R2", "R3")))
    assert set(every["trips"]["route"]) == {"R1", "R2", "R3"}
    pd.testing.assert_frame_equal(every["trips"], listed["trips"])
    pd.testing.assert_frame_equal(every["points"], listed["points"])


def test_unusable_route_is_left_out_unless_listed(
    feed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    times = pd.read_csv(feed / "stop_times.txt", dtype=str)
    times.loc[times.index[times.trip_id.eq("T1")][-1], "arrival_time"] = "bad"
    times.to_csv(feed / "stop_times.txt", index=False)

    trips = runtime_workflow.load_schedule(_settings(feed))["trips"]
    assert set(trips["route"]) == {"R2", "R3"}
    assert "left out route(s) R1. Selected GTFS trips have invalid endpoints" in caplog.text
    with pytest.raises(ValueError, match="invalid endpoints"):
        runtime_workflow.load_schedule(_settings(feed, ("R1",)))


def test_routes_sharing_a_name_are_left_out_unless_listed(
    feed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    routes = pd.read_csv(feed / "routes.txt", dtype=str)
    routes.loc[routes.route_id.isin(["R1", "R2"]), "route_short_name"] = "10"
    routes.to_csv(feed / "routes.txt", index=False)

    assert set(runtime_workflow.load_schedule(_settings(feed))["trips"]["route"]) == {"R3"}
    assert "left out route(s) 10. Several route_ids share the name" in caplog.text
    assert len(runtime_workflow.load_schedule(_settings(feed, ("R2",)))["trips"]) == 3


def test_run_without_routes_writes_a_workbook_for_each(feed: Path) -> None:
    routes = pd.read_csv(feed / "routes.txt", dtype=str)
    routes.loc[routes.route_id.eq("R1"), "route_short_name"] = "Red Line"
    routes.to_csv(feed / "routes.txt", index=False)

    result = runtime_workflow.run(_settings(feed, stages=(1,)))
    assert not result["failed"]
    assert sorted(path.name for path in result["files"]) == [
        "route_R2_D0_runtime.xlsx",
        "route_R3_D0_runtime.xlsx",
        "route_RED_LINE_D0_runtime.xlsx",
    ]


def test_run_without_routes_takes_them_from_clever(feed: Path) -> None:
    runtime = feed.parent / "runtime.csv"
    runtime.write_text(
        "date,route,direction,trip_id,trip_scheduled_start_time_only,"
        "trip_scheduled_finish_time_only,trip_actual_start_time_only,"
        "trip_actual_finish_time_only\n"
        "2026-03-02,7,NORTHBOUND,A,07:00,07:30,07:01,07:33\n"
        "2026-03-02,8,NORTHBOUND,B,08:00,08:30,08:01,08:33\n"
        "2026-03-02,,NORTHBOUND,C,08:00,08:30,08:01,08:33\n"
    )
    result = runtime_workflow.run(_settings(feed, stages=(2,), runtime_path=runtime))
    assert not result["failed"]
    assert sorted(result["trips"]["route"]) == ["7", "8"]
    assert len(result["files"]) == 2


def test_run_without_any_routes_fails(feed: Path) -> None:
    runtime = feed.parent / "absent.csv"
    with pytest.raises(ValueError, match="found no routes"):
        runtime_workflow.run(_settings(feed, stages=(2,), runtime_path=runtime))


def test_file_labels_stay_distinct() -> None:
    assert runtime_workflow.file_labels(["A B", "A/B", "10"]) == {
        "A B": "A_B",
        "A/B": "A_B_2",
        "10": "10",
    }
