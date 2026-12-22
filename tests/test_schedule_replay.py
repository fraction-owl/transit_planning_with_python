"""Check reported fleet, cost, profile coverage and delay propagation with synthetic trips."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from openpyxl import load_workbook

from scripts.operations_tools import schedule_replay as replay

SAMPLE = Path(__file__).parent / "fixtures" / "schedule_replay"


def test_workbook(tmp_path: Path) -> None:
    """Exercise both date windows, coverage exclusions and three schedule choices."""
    workbook = tmp_path / "check.xlsx"
    inputs = {p: p.read_bytes() for p in SAMPLE.glob("*.csv")}
    args = ["--input", str(SAMPLE), "--output", str(workbook), "--fleet-limit", "1"]
    assert replay.main(args) == 0
    book = load_workbook(workbook)

    def rows(name: str) -> list[dict]:
        table = iter(book[name].values)
        header = next(table)
        return [dict(zip(header, row)) for row in table]

    periods = {r["option"]: r for r in rows("By period")}
    base = periods["current"]
    assert (base["pvr"], base["layover_min"], base["total_min"]) == (1, 5, 35)
    assert base["terminal_otp"] == 0.5
    assert base["timepoint_otp"] == pytest.approx(2 / 3)
    assert periods["extension"]["over_limit"] == 1
    assert periods["extension"]["change_total_min"] == 1
    assert periods["extension"]["change_run_min"] == 6
    assert periods["recovery"]["terminal_otp"] == 0.75
    trips = {(r["option"], r["slot"]): r for r in rows("By trip")}
    assert trips["current", "back"]["start_otp"] == 0.5
    # Three minutes of recovery beyond the turn converts +8 into exactly +5.
    assert trips["recovery", "back"]["start_otp"] == 1
    assert trips["extension", "out"]["modeled_median_min"] == 28
    assert trips["current", "out"]["modeled_p85_min"] == pytest.approx(26.8)
    segments = rows("By segment")
    assert segments[0]["scheduled_mph"] == 12
    for segment in segments:
        if segment["source"] == "assumed":
            assert segment["observed_n"] == 0
            assert segment["p85_min"] is None and segment["change_run_min"] is None
    coverage = {r["slot"]: r for r in rows("Coverage")}
    assert coverage["out"] == dict(
        slot="out", duplicate_days=1, unique_days=3, incomplete_days=1, profiles=2
    )
    assert '"fleet_limit": 1' in (tmp_path / "check_runlog.txt").read_text()
    assert all(f.read_bytes() == data for f, data in inputs.items())
    assert replay.main(args) == 2


def test_replay_preserves_joint_observations() -> None:
    """A fast first interval must not erase late running after an early hold."""
    a = ("1", "2", "departure")
    b = ("2", "3", "arrival")
    trip = replay.Trip(
        "test",
        0,
        [replay.Leg("A", "B", 600, a, 0, None, None), replay.Leg("B", "C", 600, b, 60, None, None)],
    )
    end, segments, results = replay.replay_trip(
        trip, [{a: 240, b: 960}, {a: 960, b: 240}], {0: 1.0}, 300
    )
    assert end == {420: 0.5, 60: 0.5}
    assert results["modeled_p85_min"] == 21
    assert segments[1]["median_min"] == 10
    assert results["terminal_otp"] == 0.5


def test_explicit_and_automatic_pairing() -> None:
    """One alternative can deliberately use an earlier bus for the same departure."""
    leg = replay.Leg("A", "B", 600, None, 0, 600, None)
    reverse = leg._replace(origin="B", destination="A")
    first = replay.Trip("1", 0, [leg])
    second = replay.Trip("2", 120, [leg])
    last = replay.Trip("3", 1200, [reverse])
    assert replay.pair_returns([first, second, last], 300) == {"2": ("3", 480)}
    first = first._replace(next_slot="3")
    assert replay.pair_returns([first, second, last], 300) == {"1": ("3", 600)}
    with pytest.raises(ValueError, match="duplicate"):
        replay.pair_returns([first, second._replace(next_slot="3"), last], 300)
    for bad in (last._replace(start=899), last._replace(legs=[leg])):
        with pytest.raises(ValueError, match="Infeasible"):
            replay.pair_returns([first, bad], 300)


def test_explicit_column(tmp_path: Path) -> None:
    """Blank links in an explicit pairing column end vehicle chains."""
    lines = (SAMPLE / "plans.csv").read_text().splitlines()
    path = tmp_path / "plans.csv"
    path.write_text(lines[0] + ",next_slot\n" + "".join(line + ",\n" for line in lines[1:]))
    plans = replay.read_plans(path, "current")
    assert not replay.pair_returns(plans["current", "AM"], 300)


@pytest.mark.parametrize(
    "file,before,after",
    [
        ("plans.csv", "360,B,C", "360,A,C"),
        ("plans.csv", "3,,,,,4,1", "3,,,,,,1"),
        ("plans.csv", "current,AM,back", "current,AM,other"),
        ("sources.csv", "out,X,101,2026-01-06", "out,X,001,2026-01-05"),
        ("stop_visits.csv", "2026-01-05,r2,2", "2026-01-05,r2,1"),
    ],
)
def test_bad_inputs(tmp_path: Path, file: str, before: str, after: str) -> None:
    source = tmp_path / "inputs"
    shutil.copytree(SAMPLE, source)
    path = source / file
    path.write_text(path.read_text().replace(before, after))
    if file == "stop_visits.csv":
        path.write_text(path.read_text().replace("2026-01-06,r2,2", "2026-01-06,r2,1"))
    output = tmp_path / "invalid.xlsx"
    assert replay.main(["--input", str(source), "--output", str(output)]) == 1
    assert not output.exists()
