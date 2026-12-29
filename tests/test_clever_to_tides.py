"""Check nested exports, operating dates, coverage and verified trip IDs."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from scripts.conversion_tools import clever_to_tides as conversion
from scripts.conversion_tools import convert_to_tides_trips_performed as trips


@pytest.fixture
def feed(tmp_path: Path) -> Path:
    gtfs = tmp_path / "gtfs"
    gtfs.mkdir()
    data = {
        "feed_info": "feed_version\nF\n",
        "calendar_dates": "service_id,date,exception_type\nW,20260105,1\n",
        "trips": "route_id,trip_id,service_id,direction_id,shape_id,block_id\n"
        "A-1,001,W,1,road,b\nB,002,W,0,loop,c\n",
        "stop_times": "trip_id,stop_sequence,arrival_time,departure_time\n"
        "001,1,24:10:00,24:10:00\n001,2,24:20:00,24:20:00\n"
        "002,1,09:10:00,09:10:00\n002,2,09:20:00,09:20:00\n",
    }
    for name, text in data.items():
        (gtfs / (name + ".txt")).write_text(text, encoding="utf-8")
    return gtfs


def runtime() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Vehicle": ["01", "02"],
            "Route": ["A-1 - Terminal", "B - Loop"],
            "Direction": ["N", "S"],
            "TripID": ["100", "200"],
            "Block": ["b", "c"],
            "Trip Type": ["Revenue", "Revenue"],
            "Scheduled Start Time": ["1/6/2026 00:10", "1/5/2026 09:10"],
            "Scheduled Finish Time": ["1/6/2026 00:20", "1/5/2026 09:20"],
            "Actual Start Time": ["1/6/2026 00:11", "1/5/2026 09:11"],
            "Actual Finish Time": ["1/6/2026 00:21", "1/5/2026 09:21"],
        }
    )


def test_nested_overlap_runtime_only_route_and_actual_fallback(tmp_path: Path, feed: Path) -> None:
    raw = tmp_path / "raw"
    out = tmp_path / "out"
    for part in ("one", "two"):
        folder = raw / part / "csv"
        folder.mkdir(parents=True)
        runtime().to_csv(folder / "runtime.csv", index=False)
    (raw / "timepoints.csv").write_text(
        "Date,Trip,Route,Direction,Vehicle,Timepoint Order,Timepoint ID,Actual Time,"
        "Arrival Time,Departure Time,Scheduled Passing Time\n"
        "1/5/2026,00:10 100,A-1 - Terminal,N,01,1,X,1/6/2026 00:11,,,1/6/2026 00:10\n"
        ",,,,,,,,,,\n",
        encoding="utf-8",
    )
    args = [
        "--folder",
        str(raw),
        "--gtfs",
        str(feed),
        "--output",
        str(out),
        "--start",
        "2026-01-05",
        "--end",
        "2026-01-05",
    ]
    assert conversion.main(args) == 0
    actual = pd.read_csv(out / "trips_performed.csv", dtype=str)
    visits = pd.read_csv(out / "stop_visits.csv", dtype=str)
    assert list(actual.trip_id_scheduled) == ["001", "002"]
    assert set(actual.service_date) == {"2026-01-05"}
    assert list(visits.trip_id_performed) == [actual.trip_id_performed.iloc[0]]
    assert visits.actual_arrival_time.iloc[0].endswith("00:11:00")
    assert list(pd.read_csv(out / "route_coverage.csv").scope) == ["OTP + runtime", "Runtime only"]
    assert (out / "trips_performed_runlog.txt").exists()
    assert conversion.main(args) == 2


@pytest.mark.parametrize(
    "case", ["block", "time", "ambiguous", "removed", "wrong_version", "crosswalk"]
)
def test_reconciliation_evidence(tmp_path: Path, feed: Path, case: str) -> None:
    raw = runtime().iloc[[0]].copy()
    crosswalk = tmp_path / "lookup.csv"
    version = "old" if case == "wrong_version" else "F"
    crosswalk.write_text(
        "feed_version,route,tsde_trip_id,gtfs_service_id,gtfs_trip_id,gtfs_block_id\n"
        f"{version},A-1,100,W,001,b\n",
        encoding="utf-8",
    )
    if case == "block":
        raw["Block"] = "wrong"
    if case == "time":
        raw["TripID"] = "001"
        raw["Scheduled Start Time"] = "1/6/2026 00:09"
    if case == "removed":
        (feed / "calendar_dates.txt").write_text("service_id,date,exception_type\nW,20260105,2\n")
        (feed / "calendar.txt").write_text(
            "service_id,monday,start_date,end_date\nW,1,20260101,20260131\n"
        )
    if case in ("ambiguous", "wrong_version", "crosswalk"):
        with (feed / "trips.txt").open("a") as f:
            f.write("A-1,003,W,0,other,b\n")
        with (feed / "stop_times.txt").open("a") as f:
            f.write("003,1,24:10:00,24:10:00\n003,2,24:20:00,24:20:00\n")
    prior = trips.convert_to_tides(raw)
    matched = trips.convert_to_tides_with_gtfs(
        raw,
        gtfs_path=feed,
        audit_dir=tmp_path,
        crosswalk_path=crosswalk if case in ("wrong_version", "crosswalk") else None,
    )
    assert list(prior.trip_id_performed) == list(matched.trip_id_performed)
    assert matched.trip_id_scheduled.iloc[0] == ("001" if case == "crosswalk" else "")
    assert matched.direction_id.iloc[0] == ("1" if case == "crosswalk" else "")


def test_runtime_only_and_missing_vehicle(tmp_path: Path, feed: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    rows = runtime()
    rows.loc[1, "Vehicle"] = ""
    rows.to_csv(raw / "events.csv", index=False)
    dest = tmp_path / "runtime_only"
    args = ["--folder", str(raw), "--gtfs", str(feed), "--output", str(dest)]
    assert conversion.main(args) == 0
    assert pd.read_csv(dest / "source_files.csv").vehicle_blank_in_window.sum() == 1
    rejects = pd.read_csv(dest / "rejected_runtime.csv")
    assert rejects.reason.tolist() == ["missing_vehicle"]
    assert "Operator" not in rejects
    assert len(pd.read_csv(dest / "trips_performed.csv")) == 1
    assert not (dest / "stop_visits.csv").exists()


def test_zero_gtfs_matches_fails_with_audit(tmp_path: Path, feed: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    runtime().assign(Block="wrong").to_csv(raw / "events.csv", index=False)
    dest = tmp_path / "check"
    assert conversion.main(["--folder", str(raw), "--gtfs", str(feed), "--output", str(dest)]) == 1
    audit = pd.read_csv(dest / "trip_match_audit.csv")
    assert audit.gtfs_trip_id.isna().all()
    assert set(audit.method) == {"block_conflict"}


def test_reject_frequency_templates(tmp_path: Path, feed: Path) -> None:
    (feed / "frequencies.txt").write_text("trip_id,headway_secs\n001,1200\n")
    with pytest.raises(ValueError, match="frequencies"):
        trips.convert_to_tides_with_gtfs(runtime(), feed)


@pytest.mark.parametrize("with_id", [True, False])
def test_clock_second_matching_is_exact(
    feed: Path, tmp_path: Path, monkeypatch, with_id: bool
) -> None:
    """Exercise both ID and time joins under a float conversion that adds a tiny error."""

    def imprecise_seconds(accessor) -> pd.Series:
        return (accessor.days * 86400 + accessor.seconds) * 1_000_000_000 * 1e-9

    sample = pd.Series(pd.to_timedelta(["08:15:00", "25:00:00", None]))
    monkeypatch.setattr(type(sample.dt), "total_seconds", imprecise_seconds)
    assert sample.dt.total_seconds().iloc[0] != 29700
    clock = trips.service_seconds(sample)
    assert clock.iloc[0] == 29700 and clock.iloc[1] == 90000 and pd.isna(clock.iloc[2])
    path = feed / "stop_times.txt"
    path.write_text(path.read_text().replace("09:10:00", "08:15:00"))
    row = runtime().iloc[[1]].copy()
    row["Scheduled Start Time"] = "1/5/2026 08:15"
    if with_id:
        row["TripID"] = "002"
    result = trips.convert_to_tides_with_gtfs(row, feed, audit_dir=tmp_path)
    assert result.trip_id_scheduled.iloc[0] == "002"
    row["Scheduled Finish Time"] = "1/5/2026 09:19:52"
    result = trips.convert_to_tides_with_gtfs(row, feed, audit_dir=tmp_path)
    assert result.trip_id_scheduled.iloc[0] == ""
    if with_id:
        audit = pd.read_csv(tmp_path / "trip_match_audit.csv", dtype=str)
        assert audit.candidate_gtfs_trip_id.iloc[0] == "002"
        assert audit.end_delta_seconds.iloc[0] == "-8"
        assert audit.start_delta_seconds.iloc[0] == "0"
        assert audit.method.iloc[0] == "id_schedule_conflict"


def test_split_daytime_exports(tmp_path: Path, feed: Path) -> None:
    raw = tmp_path / "raw"
    runs = raw / "runtime" / "week1"
    events = raw / "stop_events" / "nested"
    runs.mkdir(parents=True)
    events.mkdir(parents=True)
    runtime().iloc[[1]].to_csv(runs / "trips.csv", index=False)
    runtime().to_csv(raw / "unrelated.csv", index=False)
    (events / "visits.csv").write_text(
        "Date,Trip,Route,Direction,Vehicle,Timepoint Order,Timepoint ID,Actual Time,"
        "Arrival Time,Departure Time,Scheduled Passing Time\n"
        "1/5/2026,200,B,S,02,1,X,9:11 AM,,bad,09:10\n"
        "1/5/2026,200,B,S,02,2,Y,1/5/2026 09:21,,,09:20:00\n",
        encoding="utf-8",
    )
    dest = tmp_path / "out"
    assert (
        conversion.main(
            [
                "--folder",
                str(raw),
                "--gtfs",
                str(feed),
                "--output",
                str(dest),
                "--split-folders",
                "--same-day-clocks",
            ]
        )
        == 0
    )
    visits = pd.read_csv(dest / "stop_visits.csv")
    assert visits.actual_arrival_time.tolist() == ["2026-01-05T09:11:00", "2026-01-05T09:21:00"]
    audit = pd.read_csv(dest / "source_files.csv").set_index("report")
    assert len(audit) == 2
    assert audit.loc["runtime", "rows"] == 1
    for col, supplied, parsed in [
        ("Actual Time", 2, 2),
        ("Departure Time", 1, 0),
        ("Arrival Time", 0, 0),
    ]:
        assert audit.loc["visits", conversion.clean(col) + "_supplied"] == supplied
        assert audit.loc["visits", conversion.clean(col) + "_parsed"] == parsed
    # Folder selection alone must never imply a calendar date.
    data = conversion.load(raw, tmp_path, [], split_folders=True)
    assert pd.isna(data["visits"]["Actual Time"].iloc[0])
    assert data["visits"]["Actual Time"].iloc[1] == "2026-01-05 09:21:00"


def test_excel_exports_are_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    raw = tmp_path / "raw"
    (raw / "nested").mkdir(parents=True)
    runtime().to_csv(raw / "runs.csv", index=False)
    args = ["--folder", str(raw), "--no-stop-visits", "--output"]
    assert conversion.main([*args, str(tmp_path / "csv_only")]) == 0
    assert "Excel" not in caplog.text

    for name in ("feb.xlsx", "nested/mar.XLS", "~$feb.xlsx"):
        (raw / name).write_bytes(b"not read")
    assert conversion.main([*args, str(tmp_path / "mixed")]) == 0
    assert "Skipped 2 Excel file(s)" in caplog.text
    assert "feb.xlsx" in caplog.text
    assert "mar.XLS" in caplog.text
    assert "~$feb.xlsx" not in caplog.text


@pytest.mark.parametrize("operator", ["Operator", "Driver ID"])
def test_drop_operator_removes_driver_ids_everywhere(
    tmp_path: Path, feed: Path, monkeypatch: pytest.MonkeyPatch, operator: str
) -> None:
    # Match the column list built at import when the agency edits the source mapping.
    monkeypatch.setitem(conversion.COLUMN_MAP, "operator", operator)
    monkeypatch.setitem(
        conversion.COLUMNS, "runtime", [c for c in conversion.COLUMN_MAP.values() if c]
    )
    raw = tmp_path / "raw"
    raw.mkdir()
    rows = pd.concat([runtime(), runtime().iloc[[1]]], ignore_index=True)
    rows[operator.upper()] = ["DRIVER1", "DRIVER2", "DRIVER3"]
    rejected = rows.iloc[[0]].assign(Vehicle="")
    rejected[operator.upper()] = "DRIVER4"
    pd.concat([rows, rejected]).to_csv(raw / "runs.csv", index=False)
    base = ["--folder", str(raw), "--gtfs", str(feed), "--output"]

    # Kept by default. The same trip under two drivers is a conflict.
    kept = tmp_path / "kept"
    assert conversion.main([*base, str(kept)]) == 1
    assert "DRIVER3" in (kept / "trips_conflicts.csv").read_text(encoding="utf-8")
    assert "DRIVER4" not in (kept / "rejected_runtime.csv").read_text(encoding="utf-8")

    dest = tmp_path / "dropped"
    assert conversion.main([*base, str(dest), "--drop-operator"]) == 0
    trips_out = pd.read_csv(dest / "trips_performed.csv", dtype=str)
    assert len(trips_out) == 2
    assert trips_out["operator_id"].isna().all()
    assert (dest / "rejected_runtime.csv").is_file()
    for path in dest.iterdir():
        assert "DRIVER" not in path.read_text(encoding="utf-8"), path

    # Conflicts other than the driver still stop the run, without exposing driver IDs.
    rows.loc[2, "Actual Finish Time"] = "1/5/2026 09:30"
    rows.to_csv(raw / "runs.csv", index=False)
    clash = tmp_path / "clash"
    assert conversion.main([*base, str(clash), "--drop-operator"]) == 1
    assert "DRIVER" not in (clash / "trips_conflicts.csv").read_text(encoding="utf-8")


def test_by_month_splits_tables_by_service_date(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    february = runtime().replace({"1/5/2026": "2/1/2026", "1/6/2026": "2/1/2026"}, regex=True)
    pd.concat([runtime(), february]).to_csv(raw / "runs.csv", index=False)
    base = ["--folder", str(raw), "--no-stop-visits", "--output"]
    whole, split = tmp_path / "whole", tmp_path / "split"
    assert conversion.main([*base, str(whole)]) == 0
    assert conversion.main([*base, str(split), "--by-month"]) == 0

    # The 00:10 trip on Feb 1 belongs to the Jan 31 service day, so it stays in January.
    files = sorted(split.glob("trips_performed*.csv"))
    assert [p.name for p in files] == ["trips_performed_2026-01.csv", "trips_performed_2026-02.csv"]
    parts = [pd.read_csv(p, dtype=str) for p in files]
    assert [len(p) for p in parts] == [3, 1]
    assert "2026-01-31" in set(parts[0]["service_date"])
    keys = ["service_date", "trip_id_performed"]
    joined = pd.concat(parts).sort_values(keys, ignore_index=True)
    expected = pd.read_csv(whole / "trips_performed.csv", dtype=str)
    pd.testing.assert_frame_equal(joined, expected.sort_values(keys, ignore_index=True))


def test_missing_split_directory(tmp_path: Path) -> None:
    (tmp_path / "runtime").mkdir()
    with pytest.raises(ValueError, match="stop_events"):
        conversion.load(tmp_path, tmp_path, [], split_folders=True)


@pytest.mark.parametrize("selection", ["both", "visits", "runtime"])
@pytest.mark.parametrize("formats", ["csv", "parquet", "both"])
@pytest.mark.parametrize("with_gtfs", [True, False])
def test_table_and_format_choices(
    tmp_path: Path, feed: Path, selection: str, formats: str, with_gtfs: bool
) -> None:
    if formats != "csv":
        pytest.importorskip("pyarrow")
    raw = tmp_path / "inputs"
    raw.mkdir()
    out = tmp_path / "outputs"
    args = ["--folder", str(raw), "--output", str(out), "--no-run-log", "--no-diagnostics"]
    if with_gtfs:
        args += ["--gtfs", str(feed)]
    if formats != "csv":
        args += ["--parquet"]
    if formats == "parquet":
        args += ["--no-csv"]
    names = []
    if selection != "visits":
        runtime().iloc[[1]].to_csv(raw / "runs.csv", index=False)
        names.append("trips_performed")
    else:
        args += ["--no-trips-performed"]
    if selection != "runtime":
        (raw / "visits.csv").write_text(
            "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,"
            "Scheduled Passing Time\n"
            "1/5/2026,09:10 200,B,02,1,005,1/5/2026 09:12,1/5/2026 09:10\n"
        )
        names.append("stop_visits")
    else:
        args += ["--no-stop-visits"]
    assert conversion.main(args) == 0
    suffixes = ["csv", "parquet"] if formats == "both" else [formats]
    assert {p.name for p in out.iterdir()} == {f"{n}.{ext}" for n in names for ext in suffixes}
    for path in out.iterdir():
        data = pd.read_csv(path, dtype=str) if path.suffix == ".csv" else pd.read_parquet(path)
        assert data.vehicle_id.tolist() == ["02"]
        assert data.trip_id_performed.tolist() == [
            "perf_" + conversion.stable_id("2026-01-05", "200", "02")
        ]
        if path.stem == "trips_performed":
            assert data.trip_id_scheduled.fillna("").tolist() == ["002" if with_gtfs else ""]
        else:
            assert data.stop_id.tolist() == ["005"]


def test_zip_directory_overlap(tmp_path: Path, feed: Path) -> None:
    from zipfile import ZipFile

    folder = tmp_path / "feeds"
    folder.mkdir()
    for name in ["one.zip", "two.ZIP"]:
        with ZipFile(folder / name, "w") as z:
            for f in feed.iterdir():
                z.write(f, f.name)
    days = {"2026-01-05", "2026-01-06"}
    first, second = conversion.active_schedules(folder, days, {"B"}, None)
    assert first[2].trip_id.tolist() == ["002"]
    assert second[2].empty
    with ZipFile(folder / "new.zip", "w") as z:
        for f in feed.iterdir():
            z.writestr(f.name, f.read_text().replace("loop", "other"))
    with pytest.raises(ValueError, match="Conflicting GTFS schedules"):
        list(conversion.active_schedules(folder, days, {"B"}, None))


def test_codec_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def write(self: pd.DataFrame, path: object, **kwargs: object) -> None:
        if kwargs["compression"] == "zstd":
            raise NotImplementedError("ZSTD codec support not built")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", write)
    assert conversion.parquet_compression() == "snappy"
