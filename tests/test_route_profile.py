"""Route profile regression tests with small local feeds and synthetic observations."""

from __future__ import annotations

import csv
import datetime as dt
import zipfile
from pathlib import Path

import pandas as pd
import pytest

import run_planning_tools as runner
from scripts.gtfs_exports import route_profile as rp

ROOT = Path(__file__).resolve().parents[1]


def test_profile_runner(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    feed = ROOT / "tests/fixtures/gtfs/mock_gtfs_dc.zip"
    ids = [r["route_id"] for r in runner.rows(feed, "routes.txt", "route_id")]
    inputs = tmp_path / "input_paths.txt"
    inputs.write_text(inputs.read_text().replace("gtfs = ", f"gtfs = {feed}", 1))
    (tmp_path / "non_revenue_routes.txt").write_text(ids[-1] + "\n")
    cfg = runner.settings_from(tmp_path)
    assert "route_profile" not in runner.selection(cfg)
    cfg["include"] = "route_profile"
    assert runner.selection(cfg)[-1] == "route_profile"
    out = tmp_path / "out"
    assert runner.run_batch(ROOT, tmp_path, cfg, ["route_profile"], out, False) == 0
    folder = next(out.glob("run_*/route_profile"))
    with (folder / "routes.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert [r["Route ID"] for r in rows] == ids
    assert rows[-1]["Type"] == "Non-revenue"
    assert all(r["OTP"] == r["Minority route"] == r["Weekday boardings"] == "" for r in rows)
    for output in [*folder.glob("*.csv"), folder / "route_profile.xlsx"]:
        assert output.with_name(output.stem + "_runlog.txt").is_file()
    with zipfile.ZipFile(folder / "route_profile.xlsx") as archive:
        assert archive.testzip() is None
        assert b"Typical service" in archive.read("xl/workbook.xml")


def test_source_grain_and_zero(tmp_path: Path) -> None:
    folder = tmp_path / "otp"
    folder.mkdir()
    path = folder / "scores.csv"
    path.write_text("route_id,day_type,on_time\n001,Saturday,7\n001,Weekday,0\n")
    notes = {}

    def read(status: str) -> dict:
        return rp.optional(tmp_path, {"otp": status}, "otp/scores.csv", notes, "OTP")

    assert not read("FAILED")
    record = read("SUCCESS")
    assert list(record) == ["001"]
    assert rp.number(record["001"], "on_time") == 0
    assert rp.number(record["001"], "missing") is None
    with path.open("a") as f:
        f.write("001,Weekday,4\n")
    assert not read("SUCCESS")
    assert "Unavailable" in notes["OTP"]


def test_representative_schedule() -> None:
    first = dt.date(2026, 12, 1)
    active = {"a": {first, first + dt.timedelta(days=1)}, "b": {first + dt.timedelta(days=2)}}
    legs = pd.DataFrame(
        {
            "route_id": ["a"] * 4,
            "direction_id": ["0"] * 4,
            "service_id": ["a", "a", "a", "b"],
            "start": [3600, 23 * 3600, 25 * 3600, 0],
            "end": [4200, 23 * 3600 + 600, 25 * 3600 + 600, 600],
        }
    )
    table = []
    result = rp.typical(
        legs, active, set(), {"Night": set(range(240)) | set(range(1320, 1440))}, {}, table
    )
    assert result["Weekday"]["a"]["Trips"] == 3
    assert "Saturday" not in result
    assert len(table) == 2
    assert table[0]["Headway min"] is None
    assert table[1]["Headway min"] == 120
    assert table[1]["Last departure"] > 1


@pytest.mark.parametrize("layover", [True, False])
def test_hour_ownership_and_calendar(layover: bool) -> None:
    bounds = rp.year_bounds(dt.date(2026, 12, 1), 7)
    assert bounds == (dt.date(2026, 7, 1), dt.date(2027, 6, 30))
    legs = pd.DataFrame(
        [
            ("p", "pull_out", "yard", 0, 600),
            ("1", "revenue", "A", 600, 4200),
            ("2", "revenue", "B", 4800, 6600),
            ("q", "pull_in", "yard", 6600, 7200),
        ],
        columns=["trip_id", "category", "route_id", "start", "end"],
    )
    legs = legs.assign(
        service_id="x",
        block_id="b",
        first_stop="s",
        last_stop="s",
        tods_trip_type=["pull-out", "", "", "pull-back"],
    )
    schedule = rp.hours.Schedule(legs, {"x": set(bounds)}, {}, True)
    cfg = dict(
        span=["20260701", "20270630"],
        excluded=[],
        operating=[],
        internal=[],
        confirmed=True,
        layover=layover,
    )
    data = rp.annual(schedule, cfg, bounds, {})
    assert set(data) == {"A", "B"}
    assert data["A"]["Revenue h"] == pytest.approx(2 + int(layover) / 3)
    assert data["B"]["Revenue h"] == 1
    assert data["A"]["Layover h"] == pytest.approx(1 / 3)
    assert data["B"]["Layover h"] == 0
    assert sum(r["Non-revenue h"] for r in data.values()) == pytest.approx((3 - int(layover)) / 3)
    cfg["confirmed"] = False
    assert rp.annual(schedule, cfg, bounds, {})["A"]["Non-revenue h"] is None
    cfg["span"] = ["20261201", "20261231"]
    assert not rp.annual(schedule, cfg, bounds, {})


def test_holiday_service() -> None:
    christmas = dt.date(2026, 12, 25)
    thanksgiving = dt.date(2026, 11, 26)
    dates = {
        "weekday": {christmas - dt.timedelta(days=1)},
        "sunday": {christmas, thanksgiving},
        "extra": {thanksgiving},
    }
    counts = rp.Counter(
        {("R1", "weekday"): 8, ("R1", "sunday"): 3, ("R1", "extra"): 2, ("R2", "weekday"): 4}
    )
    listed = rp.holiday_summary(counts, dates, {christmas, thanksgiving})
    assert listed["R1"] == {christmas: 3, thanksgiving: 5}
    assert sum(listed["R2"].values()) == 0
    assert not rp.holiday_summary(counts, dates, set())


def test_runner_entry_point() -> None:
    assert rp.main([]) == 2
    assert rp.main(["{}"]) == 2
    assert rp.main(["malformed"]) == 2


def test_observation_scope(tmp_path: Path) -> None:
    runner.templates(tmp_path, sample=True)
    cfg = runner.settings_from(tmp_path)
    cfg.update(
        gtfs=str(ROOT / "sample_data/gtfs/current/dc_2026.zip"),
        tods="",
        stop_visits=str(ROOT / "sample_data/tides/stop_visits.csv"),
        trips_performed=str(ROOT / "sample_data/tides/trips_performed.csv"),
        period_start="2026-01-01",
        period_end="2026-01-31",
    )
    jobs = ["tides_qaqc", "otp", "ridership", "route_profile"]
    out = tmp_path / "results"
    assert runner.run_batch(ROOT, tmp_path, cfg, jobs, out, False) == 0
    folder = next(out.glob("run_*/route_profile"))
    with (folder / "routes.csv").open(encoding="utf-8-sig") as stream:
        roster = {row["Route ID"]: row for row in csv.DictReader(stream)}
    row = roster["DC_R10"]
    assert float(row["Record coverage"]) == pytest.approx(0.0104)
    assert row["OTP QA"] == row["Ridership QA"] == "REVIEW"
    assert float(row["OTP"]) == pytest.approx(2 / 3)
    missing = roster["DC_R40"]
    assert missing["OTP"] == ""
    assert float(missing["Record coverage"]) == 0
    assert missing["OTP QA"] == "UNAVAILABLE"
