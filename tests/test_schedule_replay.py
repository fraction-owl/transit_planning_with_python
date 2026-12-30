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
    # An incomplete trip still contributes an 18-minute first interval.
    assert segments[0]["observed_n"] == 3
    assert segments[0]["coverage"] == pytest.approx(0.6)
    assert segments[0]["p85_min"] == pytest.approx(15.6)
    assert segments[1]["observed_n"] == 2
    # A separate record with endpoints but no visits contributes to trip stats only.
    outbound = trips["current", "out"]
    assert outbound["observed_n"] == 3
    assert outbound["observed_median_min"] == 28
    assert outbound["observed_p85_min"] == pytest.approx(30.8)
    assert outbound["profiles"] == 2
    assert outbound["modeled_median_min"] == 24
    for segment in segments:
        if segment["source"] == "assumed":
            assert segment["observed_n"] == 0
            assert segment["coverage"] is None and segment["low_coverage"] is None
            assert segment["p85_min"] is None and segment["change_run_min"] is None
    coverage = {r["slot"]: r for r in rows("Coverage")}
    assert coverage["out"] == dict(
        slot="out",
        period="AM",
        denominator="mapped",
        days=5,
        mapped_days=5,
        duplicate_days=1,
        unique_days=4,
        incomplete_days=2,
        profiles=2,
        observed_trips=3,
        trip_coverage=0.6,
        profile_coverage=0.4,
        low_trip_coverage=True,
        low_profile_coverage=True,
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
        ("stop_visits.csv", "actual_arrival_time", "wrong_field"),
    ],
)
def test_bad_inputs(tmp_path: Path, file: str, before: str, after: str) -> None:
    source = tmp_path / "inputs"
    shutil.copytree(SAMPLE, source)
    path = source / file
    path.write_text(path.read_text().replace(before, after))
    output = tmp_path / "invalid.xlsx"
    assert replay.main(["--input", str(source), "--output", str(output)]) == 1
    assert not output.exists()


def evaluate_folder(folder: Path, *flags: str) -> dict[str, list[dict]]:
    args = replay.build_arg_parser().parse_args(["--input", str(folder), *flags])
    return replay.evaluate(args)


def test_no_profile_preserves_data_and_propagates_unknown(tmp_path: Path) -> None:
    """Duplicate stop sequences remove affected legs without manufacturing on-time returns."""
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "stop_visits.csv"
    # Make sequence 1 ambiguous on both complete outbound days.
    path.write_text(path.read_text().replace(",r1,3,", ",r1,1,"))
    data = evaluate_folder(folder)
    trips = {(r["option"], r["slot"]): r for r in data["By trip"]}
    assert trips["current", "out"]["profiles"] == 0
    assert trips["current", "out"]["observed_n"] == 3
    assert trips["current", "out"]["modeled_p85_min"] is None
    assert trips["current", "back"]["start_otp"] is None
    assert trips["current", "back"]["terminal_otp"] is None
    assert trips["extension", "back"]["terminal_otp"] == 1
    assert data["By segment"][0]["observed_n"] == 1
    assert data["By segment"][0]["median_min"] == 18
    assert data["By segment"][0]["otp"] is None
    assert data["By period"][0]["terminal_otp"] is None
    assert data["By period"][0]["timepoint_otp"] is None
    assert data["By period"][0]["pvr"] == 1
    out = tmp_path / "limited.xlsx"
    assert replay.main(["--input", str(folder), "--output", str(out)]) == 0
    assert load_workbook(out)["Coverage"].max_row == 3


@pytest.mark.parametrize(
    "end",
    [
        "",
        "invalid",
        "2026-01-09",
        "2026-01-09T06:00:00",
        "2026-01-09T05:59:59",
        "2026-01-09T07:00:00+00:00",
    ],
)
def test_invalid_actuals_do_not_supply_runtime(tmp_path: Path, end: str) -> None:
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "trips_performed.csv"
    path.write_text(path.read_text().replace("2026-01-09T06:32:00", end))
    result = evaluate_folder(folder)
    assert result["By trip"][0]["observed_n"] == 2
    assert result["By segment"][0]["observed_n"] == 3
    assert result["By trip"][0]["profiles"] == 2


def test_missing_columns_and_overnight(tmp_path: Path) -> None:
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "trips_performed.csv"
    path.write_text(
        "".join(",".join(line.split(",")[:4]) + "\n" for line in path.read_text().splitlines())
    )
    data = evaluate_folder(folder)
    assert data["By trip"][0]["observed_n"] == 0
    assert data["By trip"][0]["observed_median_min"] is None
    assert data["By trip"][0]["profiles"] == 2
    assert (
        replay.elapsed(
            replay.timestamp("2026-01-05T23:57:00"), replay.timestamp("2026-01-06T00:07:00")
        )
        == 600
    )


def test_expected_coverage_and_warning_threshold(tmp_path: Path) -> None:
    expected = tmp_path / "expected.csv"
    expected.write_text(
        "slot,service_date\n"
        + "".join(f"out,2026-01-{i:02d}\n" for i in range(5, 11))
        + "back,2026-01-05\nback,2026-01-06\n"
    )
    data = evaluate_folder(SAMPLE, "--expected-days", str(expected), "--min-coverage", "0.5")
    row = next(r for r in data["Coverage"] if r["slot"] == "out")
    assert (row["denominator"], row["days"], row["mapped_days"]) == ("scheduled", 6, 5)
    assert row["trip_coverage"] == 0.5 and not row["low_trip_coverage"]
    assert row["profile_coverage"] == pytest.approx(2 / 6) and row["low_profile_coverage"]
    assert data["By segment"][0]["coverage"] == 0.5
    assert not data["By segment"][0]["low_coverage"]
    assert data["By period"] == evaluate_folder(SAMPLE)["By period"]
    for text in ("out,2026-01-05\n", "out,2026-02-01\n"):
        original = expected.read_text()
        expected.write_text(original + text)
        with pytest.raises(ValueError, match="Duplicate or unmapped"):
            evaluate_folder(SAMPLE, "--expected-days", str(expected))
        expected.write_text(original)
    expected.write_text("slot,service_date\nout,2026-01-05\n")
    with pytest.raises(ValueError, match="must cover"):
        evaluate_folder(SAMPLE, "--expected-days", str(expected))


def test_missing_slot_has_no_false_rate(tmp_path: Path) -> None:
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "trips_performed.csv"
    path.write_text(
        "".join(line for line in path.read_text().splitlines(True) if ",r2," not in line)
    )
    data = evaluate_folder(folder)
    row = next(r for r in data["Coverage"] if r["slot"] == "back")
    assert row["days"] == 0 and row["trip_coverage"] is None and row["profile_coverage"] is None
    assert row["low_profile_coverage"] and row["low_trip_coverage"]
    assert (
        replay.main(
            [
                "--input",
                str(folder),
                "--output",
                str(tmp_path / "bad.xlsx"),
                "--min-coverage",
                "1.1",
            ]
        )
        == 2
    )


def test_bad_timestamp_loses_only_its_segment(tmp_path: Path) -> None:
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "stop_visits.csv"
    path.write_text(path.read_text().replace("2026-01-05T06:20:00", "invalid"))
    data = evaluate_folder(folder)
    assert data["By segment"][0]["observed_n"] == 3
    assert data["By segment"][1]["observed_n"] == 1
    assert data["By trip"][0]["profiles"] == 1
    assert data["By trip"][0]["observed_n"] == 3


def test_no_cross_slot_visit_reuse(tmp_path: Path) -> None:
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "trips_performed.csv"
    with path.open("a") as stream:
        stream.write("2026-01-05,r2,X,001,,\n")
    with pytest.raises(ValueError, match="Nonunique TIDES"):
        evaluate_folder(folder)


def test_mixed_service_dates_join_and_count_once(tmp_path: Path) -> None:
    """Match equivalent dates across both TIDES tables and the optional schedule ledger."""
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    sources = folder / "sources.csv"
    sources.write_text(sources.read_text().replace("2026-01-06,2026-01-31", "1/6/2026,20260131"))
    trips = folder / "trips_performed.csv"
    trips.write_text(
        trips.read_text()
        .replace("2026-01-06,", "1/6/2026,")
        .replace("2026-01-08,r5", "20260108,r5")
    )
    visits = folder / "stop_visits.csv"
    visits.write_text(visits.read_text().replace("2026-01-05,", "1/5/2026,"))
    reference = evaluate_folder(SAMPLE)
    actual = evaluate_folder(folder)
    for sheet in ("Coverage", "By period", "By trip", "By segment"):
        assert actual[sheet] == reference[sheet]
    ledger = tmp_path / "expected.csv"
    ledger.write_text(
        "slot,service_date\n"
        + "".join(f"out,2026-01-{i:02d}\n" for i in range(5, 10))
        + "back,20260105\nback,1/6/2026\n"
    )
    data = evaluate_folder(folder, "--expected-days", str(ledger))
    assert data["By period"] == reference["By period"]
    assert sum(r["duplicate_days"] for r in data["Coverage"]) == 1
    ledger.write_text(ledger.read_text() + "back,2026-01-05\n")
    with pytest.raises(ValueError, match="Duplicate or unmapped"):
        evaluate_folder(folder, "--expected-days", str(ledger))
    visits.write_text(visits.read_text().replace("1/5/2026,", "1/32/2026,"))
    with pytest.raises(ValueError, match="Invalid service date.*1/32/2026"):
        evaluate_folder(folder)


@pytest.mark.parametrize("insert_assumption", [False, True])
def test_overlapping_source_intervals(tmp_path: Path, insert_assumption: bool) -> None:
    """An assumed leg cannot reset the historical sequence within an option."""
    path = tmp_path / "plans.csv"
    rows = (SAMPLE / "plans.csv").read_text().splitlines()
    rows[2] = rows[2].replace("10,2,3,arrival", "10,1,3,arrival")
    if insert_assumption:
        rows[2] = rows[2].replace("out,2,360,B,C", "out,3,360,D,C")
        rows.insert(2, "current,AM,out,2,360,B,D,3,,,,,4,1")
    path.write_text("\n".join(rows) + "\n")
    with pytest.raises(ValueError, match="Overlapping.*current.*out"):
        replay.read_plans(path, "current")


@pytest.mark.parametrize(
    "table, status, sequence, observed_trips, segment_counts",
    [
        ("trips_performed", "Canceled", "", 2, [2, 1]),
        ("trips_performed", " CANCELLED ", "", 2, [2, 1]),
        ("stop_visits", "Skipped", "2,", 3, [2, 1]),
        ("stop_visits", "Skipped", "3,", 3, [3, 1]),
        ("stop_visits", "cancelled", "2,", 3, [2, 1]),
    ],
)
def test_excluded_actuals_do_not_supply_profiles(
    tmp_path: Path,
    table: str,
    status: str,
    sequence: str,
    observed_trips: int,
    segment_counts: list[int],
) -> None:
    """Ignore stale timestamps but retain the mapped day and independent observations."""
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / f"{table}.csv"
    header, *rows = path.read_text().splitlines()
    prefix = "2026-01-06,r1," + sequence
    path.write_text(
        header
        + ",schedule_relationship\n"
        + "".join(
            row + "," + (status if row.startswith(prefix) else "Scheduled") + "\n" for row in rows
        )
    )
    data = evaluate_folder(folder)
    out = next(r for r in data["Coverage"] if r["slot"] == "out")
    assert (out["days"], out["observed_trips"], out["profiles"]) == (5, observed_trips, 1)
    assert [r["observed_n"] for r in data["By segment"][:2]] == segment_counts
    assert data["By trip"][0]["modeled_median_min"] == 20
    assert data["By trip"][1]["start_otp"] == 1


@pytest.mark.parametrize("unmapped_first", [False, True])
def test_unmapped_trip_cannot_share_performed_key(tmp_path: Path, unmapped_first: bool) -> None:
    """Validate a linked key against the whole trip table regardless of row order."""
    folder = tmp_path / "inputs"
    shutil.copytree(SAMPLE, folder)
    path = folder / "trips_performed.csv"
    rows = path.read_text().splitlines()
    rows.insert(1 if unmapped_first else len(rows), "1/5/2026,r1,OTHER,999,,")
    path.write_text("\n".join(rows) + "\n")
    with pytest.raises(ValueError, match="Nonunique TIDES.*r1"):
        evaluate_folder(folder)
