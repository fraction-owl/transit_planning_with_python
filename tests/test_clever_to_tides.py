"""Check nested exports, operating dates, coverage and verified trip IDs."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from scripts.conversion_tools import clever_to_tides as conversion
from scripts.conversion_tools import convert_to_tides_trips_performed as trips
from scripts.operations_tools import tides_qaqc

CSV = ["--csv", "--no-parquet"]
SINGLE_CSV = [*CSV, "--no-by-month"]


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
        *SINGLE_CSV,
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
    args = [*SINGLE_CSV, "--folder", str(raw), "--gtfs", str(feed), "--output", str(dest)]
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
    assert (
        conversion.main(
            [*SINGLE_CSV, "--folder", str(raw), "--gtfs", str(feed), "--output", str(dest)]
        )
        == 1
    )
    audit = pd.read_csv(dest / "trip_match_audit.csv")
    assert audit.gtfs_trip_id.isna().all()
    assert set(audit.method) == {"block_conflict"}
    # Even a failed match check should explain why re-exporting can be unnecessary.
    check = pd.read_csv(dest / "data_collection_checklist.csv").iloc[0]
    assert check.runtime_status == "REVIEW"
    assert check.runtime_unmatched_routes == "A-1 | B"
    assert pd.isna(check.runtime_missing_routes)
    assert check.visits_status == "MISSING"
    assert check.recommended_action == "Obtain stop events. Review runtime"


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
                *SINGLE_CSV,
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
    data = conversion.load(raw, tmp_path, [], split_folders=True).read()
    assert pd.isna(data["visits"]["Actual Time"].iloc[0])
    assert data["visits"]["Actual Time"].iloc[1] == "2026-01-05 09:21:00"


def test_excel_exports_are_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    raw = tmp_path / "raw"
    (raw / "nested").mkdir(parents=True)
    runtime().to_csv(raw / "runs.csv", index=False)
    args = [*CSV, "--folder", str(raw), "--no-stop-visits", "--output"]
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
    base = [*SINGLE_CSV, "--folder", str(raw), "--gtfs", str(feed), "--output"]

    # Kept only on request. The same trip under two drivers is then a conflict.
    kept = tmp_path / "kept"
    assert conversion.main([*base, str(kept), "--no-drop-operator"]) == 1
    assert "DRIVER3" in (kept / "trips_conflicts.csv").read_text(encoding="utf-8")
    assert "DRIVER4" not in (kept / "rejected_runtime.csv").read_text(encoding="utf-8")

    dest = tmp_path / "dropped"
    assert conversion.main([*base, str(dest)]) == 0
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
    assert conversion.main([*base, str(clash)]) == 1
    assert "DRIVER" not in (clash / "trips_conflicts.csv").read_text(encoding="utf-8")


def test_by_month_splits_tables_by_service_date(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    february = runtime().replace({"1/5/2026": "2/1/2026", "1/6/2026": "2/1/2026"}, regex=True)
    pd.concat([runtime(), february]).to_csv(raw / "runs.csv", index=False)
    base = [*CSV, "--folder", str(raw), "--no-stop-visits", "--output"]
    whole, split = tmp_path / "whole", tmp_path / "split"
    assert conversion.main([*base, str(whole), "--no-by-month"]) == 0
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
    args = [
        "--no-by-month",
        "--folder",
        str(raw),
        "--output",
        str(out),
        "--no-run-log",
        "--no-diagnostics",
    ]
    if with_gtfs:
        args += ["--gtfs", str(feed)]
    if formats == "csv":
        args += CSV
    elif formats == "both":
        args += ["--csv", "--parquet"]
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
    # Differences confined to excluded routes do not change passenger service.
    exclusions = conversion.RouteExclusions(["B"])
    first, second = conversion.active_schedules(folder, days, set(), None, exclusions)
    assert first[2].trip_id.tolist() == ["001"]
    assert second[2].empty


@pytest.mark.parametrize("notebook", [True, False])
def test_explicit_gtfs_folder(
    tmp_path: Path,
    feed: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    notebook: bool,
) -> None:
    """A gap between feeds differs from a covered day with no service or missing CLEVER."""
    from zipfile import ZipFile

    folder = tmp_path / "selected"
    folder.mkdir()
    for name, start, end in [
        ("winter.zip", "20260105", "20260106"),
        ("spring.ZIP", "20260108", "20260108"),
    ]:
        with ZipFile(folder / name, "w") as z:
            for source in feed.iterdir():
                if source.name == "feed_info.txt":
                    z.writestr(source.name, f"feed_start_date,feed_end_date\n{start},{end}\n")
                else:
                    z.writestr(source.name, source.read_text().replace("20260105", start))
    raw, dest = tmp_path / "raw", tmp_path / "dest"
    raw.mkdir()
    runtime().iloc[[1]].to_csv(raw / "runtime.csv", index=False)
    args = [*CSV, "--folder", str(raw), "--output", str(dest), "--routes", "B"]
    args += ["--start", "2026-01-05", "--end", "2026-01-08"]
    if notebook:
        monkeypatch.setattr(conversion, "GTFS_PATH", folder)
    else:
        args.extend(["--gtfs", str(folder)])
    assert conversion.main(args) == 0
    daily = pd.read_csv(dest / "schedule_by_date.csv")
    assert daily.service_date.tolist() == ["2026-01-05", "2026-01-08"]
    assert daily.signup.tolist() == ["winter.zip", "spring.ZIP"]
    assert daily.schedule_flag.tolist() == ["OK", "NO_RECORDS"]
    assert "dates outside all GTFS feed ranges: 2026-01-07" in caplog.text
    assert "No GTFS feed supplied" not in caplog.text
    check = pd.read_csv(dest / "data_collection_checklist.csv")
    assert check.schedule.tolist() == ["SCHEDULED", "NOT_SCHEDULED", "OUTSIDE_GTFS", "SCHEDULED"]
    assert check.recommended_action.tolist() == [
        "Obtain stop events",
        "No scheduled service",
        "Check GTFS dates",
        "Obtain both reports",
    ]
    assert check.scheduled_routes.isna().tolist() == [False, False, True, False]


@pytest.mark.parametrize("override", [False, True])
def test_no_gtfs_warns_once_and_ignores_nearby_feeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    override: bool,
) -> None:
    raw, dest = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    first = runtime().iloc[[1]]
    second = first.replace("1/5/2026", "2/5/2026", regex=True)
    pd.concat([first, first, second]).to_csv(raw / "runtime.csv", index=False)
    nearby = tmp_path / "GTFS"
    nearby.mkdir()
    (nearby / "unrequested.zip").write_text("unreadable")
    args = [*CSV, "--folder", str(raw), "--output", str(dest)]
    if override:
        monkeypatch.setattr(conversion, "GTFS_PATH", nearby)
        args.append("--no-gtfs")
    assert conversion.main(args) == 0
    assert caplog.text.count("No GTFS feed supplied") == 1
    assert "CLEVER input gaps for runtime" in caplog.text
    assert "1 duplicate source row removed" in caplog.text
    for month in ("01", "02"):
        data = pd.read_csv(dest / f"trips_performed_2026-{month}.csv")
        assert len(data) == 1 and data.trip_id_scheduled.isna().all()
    assert "GTFS checks skipped" in (dest / "conversion.json").read_text()
    assert not (dest / "schedule_by_date.csv").exists()
    assert not (dest / "coverage_by_service.csv").exists()


def test_codec_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def write(self: pd.DataFrame, path: object, **kwargs: object) -> None:
        if kwargs["compression"] == "zstd":
            raise NotImplementedError("ZSTD codec support not built")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", write)
    assert conversion.parquet_compression() == "snappy"


def test_sparse_months_default_parquet(
    tmp_path: Path, feed: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daily folder per month leaves absent service dates and entire routes visible."""
    pytest.importorskip("pyarrow")
    raw, dest = tmp_path / "raw", tmp_path / "monthly"
    (feed / "calendar_dates.txt").write_text(
        "service_id,date,exception_type\nW,20260105,1\nW,20260106,1\nW,20260202,1\nW,20260203,1\n"
    )
    for day, md in [("2026-01-05", "1/5"), ("2026-02-02", "2/2")]:
        folder = raw / day
        folder.mkdir(parents=True)
        rows = runtime().iloc[[1]].replace("1/5/2026", md + "/2026", regex=True)
        rows.to_csv(folder / "runtime.csv", index=False)
        (folder / "events.csv").write_text(
            "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,"
            "Scheduled Passing Time\n"
            f"{md}/2026,09:10 200,B,02,1,005,{md}/2026 09:12,{md}/2026 09:10\n"
        )
    seen = []
    convert = conversion.convert_to_tides

    def batch(df: pd.DataFrame) -> pd.DataFrame:
        seen.append(len(df))
        return convert(df)

    monkeypatch.setattr(conversion, "convert_to_tides", batch)
    args = [
        "--folder",
        str(raw),
        "--gtfs",
        str(feed),
        "--output",
        str(dest),
        "--start",
        "2026-01-01",
        "--end",
        "2026-02-28",
    ]
    assert conversion.main(args) == 0
    assert seen == [1, 1]
    assert {p.name for p in dest.glob("*.parquet")} == {
        f"{name}_2026-{m}.parquet"
        for name in ("stop_visits", "trips_performed")
        for m in ("01", "02")
    }
    assert not list(dest.glob("trips_performed*.csv"))
    assert pd.read_parquet(dest / "stop_visits_2026-02.parquet").stop_id.tolist() == ["005"]
    assert "6 scheduled route-days with 0% coverage" in caplog.text
    assert "runtime: Low coverage for matched trips" in caplog.text
    assert "visits: Low coverage for trips with linked visits" in caplog.text
    points = pd.read_csv(dest / "timepoints_by_date.csv")
    assert points.basis.eq("trips_with_visits").all()
    assert points.observed.sum() == 2
    totals = pd.read_csv(dest / "daily_coverage.csv")
    for report in ("runtime", "visits"):
        assert totals.loc[totals.report.eq(report), "coverage_pct"].tolist() == [50, 0, 50, 0]
    daily = pd.read_csv(dest / "schedule_by_date.csv")
    assert daily.schedule_flag.value_counts().to_dict() == {"NO_RECORDS": 6, "OK": 2}
    assert daily.loc[daily.route_id == "A-1", "coverage_pct"].eq(0).all()
    check = pd.read_csv(dest / "data_collection_checklist.csv")
    assert (
        check.service_date.tolist()
        == pd.date_range("2026-01-01", "2026-02-28").strftime("%Y-%m-%d").tolist()
    )
    active = check[check.schedule.eq("SCHEDULED")]
    assert active.visits_basis.eq("trips_with_visits").all()
    assert active.visits_coverage_pct.tolist() == [50, 0, 50, 0]
    assert active.runtime_status.tolist() == ["PARTIAL", "MISSING"] * 2
    assert active.visits_status.tolist() == ["PARTIAL", "MISSING"] * 2
    assert active.runtime_missing_routes.tolist() == ["A-1", "A-1 | B"] * 2
    assert active.visits_missing_routes.equals(active.runtime_missing_routes)
    assert active.recommended_action.eq("Obtain both reports").all()
    for name in ("coverage_by_date", "runtime_by_date", "trip_match_audit"):
        assert len(pd.read_csv(dest / f"{name}.csv")) == 2
    assert pd.read_csv(dest / "trip_match_summary.csv").records.tolist() == [2]
    assert pd.read_csv(dest / "route_coverage.csv").revenue_records.tolist() == [0, 2]
    assert (dest / "coverage_by_service_runlog.txt").is_file()
    service = pd.read_csv(dest / "coverage_by_service.csv").iloc[0]
    assert (service.service_group, service.scheduled_days, service.days_with_data) == ("W", 4, 2)
    assert (service.coverage_pct, service.coverage_on_data_days_pct) == (25, 50)


@pytest.mark.parametrize(("threshold", "flag"), [(50, "OK"), (80, "LOW_COVERAGE"), (0, "OK")])
def test_schedule_threshold_and_service_groups(
    tmp_path: Path, feed: Path, threshold: int, flag: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Two vehicles report one of two trips. Multiple active IDs share one labeled date."""
    raw, dest = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    r = runtime().iloc[[1]]
    pd.concat([r, r.assign(Vehicle="03")]).to_csv(raw / "runs.csv", index=False)
    with (feed / "trips.txt").open("a") as f:
        f.write("B,003,01,0,loop,c\n")
    with (feed / "stop_times.txt").open("a") as f:
        f.write("003,1,10:10:00,10:10:00\n003,2,10:20:00,10:20:00\n")
    (feed / "calendar.txt").write_text(
        "service_id,monday,tuesday,wednesday,start_date,end_date\nW,1,1,0,20260105,20260107\n"
    )
    (feed / "calendar_dates.txt").write_text(
        "service_id,date,exception_type\nW,20260106,2\n01,20260105,1\n01,20260107,1\n"
    )
    args = [
        *CSV,
        "--folder",
        str(raw),
        "--gtfs",
        str(feed),
        "--output",
        str(dest),
        "--routes",
        "B",
        "--start",
        "2026-01-05",
        "--end",
        "2026-01-07",
        "--min-coverage",
        str(threshold),
        "--no-stop-visits",
        "--service-group",
        "01=Weekday",
        "--service-group",
        "W=Weekday",
    ]
    assert conversion.main(args) == 0
    daily = pd.read_csv(dest / "schedule_by_date.csv")
    assert daily.service_date.tolist() == ["2026-01-05", "2026-01-07"]
    assert daily.runtime_records.tolist() == [2, 0]
    assert daily.coverage_pct.tolist() == [50, 0]
    assert daily.schedule_flag.tolist() == [flag, "NO_RECORDS"]
    check = pd.read_csv(dest / "data_collection_checklist.csv")
    assert check.runtime_status.tolist() == [
        "REVIEW" if threshold > 50 else "OK",
        "NOT_SCHEDULED",
        "MISSING",
    ]
    assert check.visits_status.eq("DISABLED").all()
    assert check.visits_coverage_pct.isna().all()
    assert check.recommended_action.iloc[-1] == "Obtain runtime"
    assert "2026-01-07 route B" in caplog.text
    assert ("positive coverage below" in caplog.text) == (flag == "LOW_COVERAGE")
    assert "CLEVER input gaps for visits" not in caplog.text
    assert not (dest / "timepoints_by_date.csv").exists()
    summary = pd.read_csv(dest / "coverage_by_service.csv")
    assert summary.service_group.tolist() == ["Weekday"]
    assert summary.service_ids.tolist() == ["01 | W"]
    row = summary.iloc[0]
    assert (row.scheduled_days, row.days_with_data, row.scheduled, row.matched) == (2, 1, 3, 1)
    assert (row.coverage_pct, row.coverage_on_data_days_pct) == (33.33, 50)


@pytest.mark.parametrize("visits_only", [False, True])
def test_route_files_keep_visit_schema_and_keys(tmp_path: Path, visits_only: bool) -> None:
    raw, dest = tmp_path / "raw", tmp_path / "route"
    raw.mkdir()
    runtime().replace("A-1 - Terminal", "A/1 - Terminal").to_csv(raw / "runtime.csv", index=False)
    (raw / "events.csv").write_text(
        "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,Scheduled Passing Time\n"
        "1/5/2026,100,A/1,01,1,005,1/6/2026 00:11,1/6/2026 00:10\n"
        "1/5/2026,200,B,02,1,006,1/5/2026 09:11,1/5/2026 09:10\n"
    )
    args = [*CSV, "--folder", str(raw), "--output", str(dest), "--by-route"]
    if visits_only:
        args.append("--no-trips-performed")
    assert conversion.main(args) == 0
    for suffix, route, stop in [("A%2F1", "A/1", "005"), ("B", "B", "006")]:
        visits = pd.read_csv(dest / f"stop_visits_route_{suffix}.csv", dtype=str)
        assert "route_id" not in visits and visits.stop_id.tolist() == [stop]
        path = dest / f"trips_performed_route_{suffix}.csv"
        if visits_only:
            assert not path.exists()
        else:
            trips_out = pd.read_csv(path, dtype=str)
            assert trips_out.route_id.tolist() == [route]
            assert visits.trip_id_performed.tolist() == trips_out.trip_id_performed.tolist()


@pytest.mark.parametrize("mode", ["month", "route", "single"])
def test_empty_outputs_fail_without_empty_tables(
    tmp_path: Path, feed: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    raw, dest = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    runtime().iloc[[1]].to_csv(raw / "one.csv", index=False)
    args = [
        *CSV,
        "--folder",
        str(raw),
        "--gtfs",
        str(feed),
        "--output",
        str(dest),
        "--output-grouping",
        mode,
    ]
    if mode == "month":
        args += ["--start", "2026-01-01", "--end", "2026-02-28"]
    if mode == "single":
        args += ["--routes", "A-1"]
    assert conversion.main(args) == 1
    assert any(r.levelname == "ERROR" for r in caplog.records)
    files = sorted(dest.glob("trips_performed*.csv"))
    if mode == "single":
        assert not files
    else:
        suffix = "2026-01" if mode == "month" else "route_B"
        assert files == [dest / f"trips_performed_{suffix}.csv"]
        assert len(pd.read_csv(files[0])) == 1
        assert ("month 2026-02" if mode == "month" else "route A-1") in caplog.text


@pytest.mark.parametrize(
    "bad",
    [
        ["--min-coverage", "nan"],
        ["--min-coverage", "101"],
        ["--min-coverage", "-1"],
        ["--service-group", "W="],
        ["--service-group", "W=X", "--service-group", "W=Y"],
    ],
)
def test_invalid_coverage_configuration(tmp_path: Path, bad: list[str]) -> None:
    assert (
        conversion.main(
            ["--folder", str(tmp_path / "raw"), "--output", str(tmp_path / "dest"), *bad]
        )
        == 2
    )
    assert not (tmp_path / "dest").exists()


@pytest.mark.parametrize("notebook", [True, False])
def test_feed_list_with_repeated_exports_and_date_gaps(
    tmp_path: Path,
    feed: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    notebook: bool,
) -> None:
    """Explicit feeds can agree on an overlap without duplicating any slot or observation."""
    from zipfile import ZipFile

    raw, dest = tmp_path / "raw", tmp_path / "out"
    paths = [tmp_path / "old.zip", tmp_path / "new.zip"]
    for path, dates in zip(paths, (["20260105", "20260106"], ["20260106", "20260108"])):
        with ZipFile(path, "w") as archive:
            for source in feed.iterdir():
                if source.name == "calendar_dates.txt":
                    archive.writestr(
                        source.name,
                        "service_id,date,exception_type\n"
                        + "".join(f"W,{day},1\n" for day in dates),
                    )
                else:
                    archive.write(source, source.name)
    for sub in ("original", "repeat"):
        folder = raw / sub
        folder.mkdir(parents=True)
        runtime().iloc[[1]].to_csv(folder / "runtime.csv", index=False)
        (folder / "visits.csv").write_text(
            "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,"
            "Scheduled Passing Time\n"
            "1/5/2026,200,B,02,1,005,1/5/2026 09:11,1/5/2026 09:10\n"
        )
    args = [
        *CSV,
        "--folder",
        str(raw),
        "--output",
        str(dest),
        "--routes",
        "B",
        "--start",
        "2026-01-05",
        "--end",
        "2026-01-08",
    ]
    if notebook:
        monkeypatch.setattr(conversion, "GTFS_PATH", paths)
    else:
        args.extend(["--gtfs", *map(str, paths)])
    assert conversion.main(args) == 0
    for table in ("trips_performed", "stop_visits"):
        assert len(pd.read_csv(dest / f"{table}_2026-01.csv")) == 1
    daily = pd.read_csv(dest / "schedule_by_date.csv")
    assert daily.service_date.tolist() == ["2026-01-05", "2026-01-06", "2026-01-08"]
    assert daily.scheduled.tolist() == [1, 1, 1]
    assert daily.distinct_matched_slots.tolist() == [1, 0, 0]
    assert "2026-01-06 through 2026-01-08" in caplog.text
    assert (
        "No matched trips on 2 GTFS service dates across all selected routes: "
        "2026-01-06, 2026-01-08" in caplog.text
    )
    for kind in ["runtime", "visits"]:
        assert f"{kind}: 2 files, 1 duplicate source row removed" in caplog.text
    log = (dest / "trips_performed_2026-01_runlog.txt").read_text()
    assert "Duplicate source rows removed runtime 1, visits 1" in log


def test_missing_gtfs_path_fails_before_source_scan(
    tmp_path: Path,
    feed: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    dest = tmp_path / "out"
    monkeypatch.setattr(conversion, "GTFS_PATH", [feed, tmp_path / "missing.zip"])
    assert conversion.main(["--folder", str(tmp_path / "raw"), "--output", str(dest)]) == 2
    assert "missing.zip" in caplog.text and not dest.exists()


def test_input_gaps_visible_before_overlap_failure(
    tmp_path: Path,
    feed: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from shutil import copytree

    other = copytree(feed, tmp_path / "other")
    trips_path = other / "trips.txt"
    trips_path.write_text(trips_path.read_text().replace("loop", "changed"))
    monkeypatch.setattr(conversion, "GTFS_PATH", [str(feed), str(other)])
    raw, dest = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    runtime().to_csv(raw / "runtime.csv", index=False)
    assert (
        conversion.main(
            [
                *CSV,
                "--folder",
                str(raw),
                "--output",
                str(dest),
                "--start",
                "2026-01-01",
                "--end",
                "2026-02-04",
            ]
        )
        == 1
    )
    assert "2026-01-01 through 2026-01-04" in caplog.text
    assert "2026-01-06 through 2026-01-31, 2026-02-01 through 2026-02-04" in caplog.text
    assert "Conflicting GTFS schedules on 2026-01-05" in caplog.text
    assert not list(dest.glob("trips_performed*.csv"))


def test_one_item_feed_list_keeps_signup_manifest(tmp_path: Path, feed: Path) -> None:
    manifest = tmp_path / "windows.csv"
    manifest.write_text("signup,start_date,end_date,gtfs\njanuary,2026-01-01,2026-01-31,gtfs\n")
    assert conversion.gtfs_input([str(manifest)]) == manifest
    assert conversion.gtfs_input([feed]) == feed
    with pytest.raises(ValueError, match="by itself"):
        conversion.gtfs_input([manifest, feed])


@pytest.fixture
def partial_timepoints(tmp_path: Path, feed: Path) -> Path:
    """Five scheduled calls a day, two vehicles sharing one trip on the first day."""
    raw = tmp_path / "raw"
    raw.mkdir()
    (feed / "calendar_dates.txt").write_text(
        "service_id,date,exception_type\n" + "".join(f"W,2026010{d},1\n" for d in range(5, 10))
    )
    clocks = ["09:10", "09:12", "09:14", "09:16", "09:20"]
    (feed / "stop_times.txt").write_text(
        "trip_id,stop_sequence,stop_id,arrival_time,departure_time,timepoint\n"
        "001,1,A,24:10:00,24:10:00,1\n001,2,Z,24:20:00,24:20:00,1\n"
        + "".join(
            f"002,{i * 2},S{i},{clock}:00,{clock}:00,1\n" for i, clock in enumerate(clocks, 1)
        )
    )
    base = runtime().iloc[[1]]
    pd.concat(
        [base, base.assign(Vehicle="03")]
        + [base.replace("1/5/2026", f"1/{day}/2026", regex=True) for day in (6, 7)]
    ).to_csv(raw / "runtime.csv", index=False)
    rows = [
        "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,Scheduled Passing Time"
    ]
    for day, vehicle, count in [(5, "02", 3), (5, "03", 3), (6, "02", 4), (9, "02", 5)]:
        for i, clock in enumerate(clocks, 1):
            date = f"1/{day}/2026"
            stamp = f"{date} {clock}"
            # A vendor ID requires unique scheduled time. Blank actuals cannot count.
            stop = "vendor" if i == 2 else f"S{i}"
            rows.append(f"{date},200,B,{vehicle},{i},{stop},{stamp if i <= count else ''},{stamp}")
    (raw / "visits.csv").write_text("\n".join([*rows, rows[-1]]) + "\n")
    return raw


@pytest.mark.parametrize("threshold", [80, 0])
def test_daily_timepoints_separate_from_runtime(
    tmp_path: Path,
    feed: Path,
    partial_timepoints: Path,
    caplog: pytest.LogCaptureFixture,
    threshold: int,
) -> None:
    out = tmp_path / "out"
    args = [*CSV, "--folder", str(partial_timepoints), "--output", str(out)]
    args += ["--gtfs", str(feed), "--routes", "B", "--min-coverage", str(threshold)]
    assert conversion.main(args) == 0
    assert "Inferred 2026-01-05 through 2026-01-09" in caplog.text
    daily = pd.read_csv(out / "daily_coverage.csv")
    trips = daily[daily.report.eq("runtime")]
    events = daily[daily.report.eq("visits")]
    assert trips.coverage_pct.tolist() == [100, 100, 100, 0, 0]
    assert events.coverage_pct.tolist() == [60, 80, 0, 0, 0]
    assert events.scheduled.tolist() == [5] * 5
    assert events.schedule_flag.tolist() == [
        "LOW_COVERAGE" if threshold else "OK",
        "OK",
        *["NO_RECORDS"] * 3,
    ]
    assert ("visits: Low coverage for linked timepoint calls" in caplog.text) == bool(threshold)
    assert "visits: No linked timepoint calls on 3 GTFS service dates" in caplog.text
    assert "2026-01-07 through 2026-01-09" in caplog.text
    visits = pd.read_csv(out / "timepoints_by_date.csv")
    assert visits.input_events.tolist() == [3, 4, 0, 0, 5]
    assert visits.observed.tolist() == [3, 4, 0, 0, 0]
    assert visits.comparison.eq("linked").all()
    check = pd.read_csv(out / "data_collection_checklist.csv")
    assert check.visits_status.tolist() == [
        "REVIEW" if threshold else "OK",
        "OK",
        "MISSING",
        "MISSING",
        "REVIEW",
    ]
    assert check.visits_routes_present.tolist() == [1, 1, 0, 0, 1]
    assert check.runtime_routes_present.tolist() == [1, 1, 1, 0, 0]
    assert check.visits_coverage_pct.tolist() == events.coverage_pct.tolist()
    assert check.runtime_coverage_pct.tolist() == trips.coverage_pct.tolist()
    assert check.visits_unmatched_routes.iloc[-1] == "B"
    assert pd.isna(check.visits_missing_routes.iloc[-1])
    assert check.recommended_action.tolist() == [
        "Review stop events" if threshold else "Accept",
        "Accept",
        "Obtain stop events",
        "Obtain both reports",
        "Obtain runtime. Review stop events",
    ]


@pytest.mark.parametrize("grouping", ["month", "route", "single"])
def test_collection_checklist_mixed_bases(tmp_path: Path, feed: Path, grouping: str) -> None:
    """A trip count and a call count must never be added into a single percentage."""
    raw, dest = tmp_path / "in", tmp_path / "out"
    raw.mkdir()
    runtime().to_csv(raw / "runs.csv", index=False)
    (raw / "visits.csv").write_text(
        "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,Scheduled Passing Time\n"
        "1/5/2026,100,A-1,01,1,X,1/6/2026 00:11,1/6/2026 00:10\n"
        "1/5/2026,200,B,02,1,Y,1/5/2026 09:11,1/5/2026 09:10\n"
    )
    path = feed / "stop_times.txt"
    times = pd.read_csv(path, dtype=str)
    times["timepoint"] = times.trip_id.eq("002").astype(int)
    times.to_csv(path, index=False)
    args = [*CSV, "--folder", str(raw), "--output", str(dest), "--gtfs", str(feed)]
    assert conversion.main([*args, "--output-grouping", grouping]) == 0
    check = pd.read_csv(dest / "data_collection_checklist.csv")
    assert len(check) == 1
    row = check.iloc[0]
    assert row.scheduled_routes == row.visits_routes_present == row.runtime_routes_present == 2
    assert row.visits_basis == "mixed" and pd.isna(row.visits_coverage_pct)
    assert row.runtime_coverage_pct == 100
    assert row.visits_status == "REVIEW" and row.recommended_action == "Review stop events"
    detail = pd.read_csv(dest / "daily_coverage.csv").set_index("basis")
    assert detail.loc["timepoint_calls", "coverage_pct"] == 50
    assert detail.loc["trips_with_visits", "coverage_pct"] == 100


def test_checklist_missing_route_even_when_daily_total_passes(
    tmp_path: Path, feed: Path, partial_timepoints: Path
) -> None:
    """A missing route and an unmatched route require different follow-up."""
    dest = tmp_path / "out"
    args = [*SINGLE_CSV, "--folder", str(partial_timepoints), "--output", str(dest)]
    assert conversion.main([*args, "--gtfs", str(feed), "--min-coverage", "40"]) == 0
    check = pd.read_csv(dest / "data_collection_checklist.csv")
    day = check.iloc[1]
    assert day.runtime_coverage_pct == 50 and day.visits_coverage_pct == 57.14
    assert day.runtime_status == day.visits_status == "PARTIAL"
    assert day.runtime_missing_routes == day.visits_missing_routes == "A-1"
    assert day.recommended_action == "Obtain both reports"
    last = check.iloc[-1]
    assert last.visits_missing_routes == "A-1"
    assert last.visits_unmatched_routes == "B"
    assert last.recommended_action == "Obtain both reports. Review stop events"


@pytest.mark.parametrize("source", ["manual", "path", "cli", "file"])
def test_non_revenue_exclusions(
    tmp_path: Path,
    feed: Path,
    partial_timepoints: Path,
    source: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An internal route can exist in just one of the two systems."""
    trips_file = feed / "trips.txt"
    trips_file.write_text(trips_file.read_text().replace("A-1", "9999A"))
    extra = runtime().iloc[[1]].assign(Route="STRGR - Test", TripID="300")
    extra.to_csv(partial_timepoints / "internal.csv", index=False)
    with (partial_timepoints / "visits.csv").open("a") as f:
        f.write("1/5/2026,300,STRGR,02,1,S1,1/5/2026 09:11,1/5/2026 09:10\n")
    args = [*CSV, "--by-route", "--folder", str(partial_timepoints), "--gtfs", str(feed)]
    dest = tmp_path / "out"
    rules = ["9999*", "STRG", "STRGR"]
    path = tmp_path / "non_revenue_routes.txt"
    path.write_text(
        "\ufeff# Internal routes\n\n9999* # training\n STRG \nSTRGR\nSTRGR\n", encoding="utf-8"
    )
    if source == "manual":
        failed = tmp_path / "failed"
        assert (
            conversion.main([*args, "--output", str(failed), "--non-revenue-routes", "STRG"]) == 1
        )
        assert (
            "No GTFS links for timepoints on ['STRGR']" in (failed / "conversion.json").read_text()
        )
        assert not list(failed.glob("trips_performed*.csv"))
        monkeypatch.setattr(conversion, "NON_REVENUE_ROUTES", rules)
    elif source == "path":
        monkeypatch.setattr(conversion, "NON_REVENUE_ROUTES", path)
    elif source == "cli":
        args += ["--non-revenue-routes", *rules, "--routes", "B", "STRGR", "9999A"]
    else:
        monkeypatch.setattr(conversion, "NON_REVENUE_ROUTES", ["B"])
        args += ["--non-revenue-routes-file", str(path)]
    assert conversion.main([*args, "--output", str(dest)]) == 0
    audit = pd.read_csv(dest / "excluded_routes.csv", index_col="route_id")
    assert audit.to_dict("index") == {
        "9999A": {"runtime_rows": 0, "visit_rows": 0, "gtfs_trips": 1},
        "STRGR": {"runtime_rows": 1, "visit_rows": 1, "gtfs_trips": 0},
    }
    assert pd.read_csv(dest / "source_files.csv").non_revenue_rows.sum() == 2
    check = pd.read_csv(dest / "data_collection_checklist.csv")
    assert check.scheduled_routes.eq(1).all()
    assert set(check.runtime_missing_routes.dropna()) == {"B"}
    assert set(check.visits_missing_routes.dropna()) == {"B"}
    assert sorted(p.name for p in dest.glob("*_route_*.csv")) == [
        "stop_visits_route_B.csv",
        "trips_performed_route_B.csv",
    ]
    daily = pd.read_csv(dest / "daily_coverage.csv")
    assert daily.groupby("report").scheduled.sum().to_dict() == {"runtime": 5, "visits": 25}
    assert daily[daily.report.eq("visits")].coverage_pct.tolist() == [60, 80, 0, 0, 0]


def test_exclude_before_date_range_without_gtfs(tmp_path: Path) -> None:
    raw, dest = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    rows = runtime()
    rows.loc[0, "Route"] = "9999C"
    rows.loc[0, "Scheduled Start Time"] = "12/1/2026 15:00"
    rows.loc[1, "Route"] = "09999C"
    rows.to_csv(raw / "trips.csv", index=False)
    args = [*CSV, "--folder", str(raw), "--non-revenue-routes", "9999*", "9999C"]
    assert conversion.main([*args, "--output", str(dest)]) == 0
    assert pd.read_csv(dest / "excluded_routes.csv").runtime_rows.tolist() == [1]
    table = pd.read_csv(dest / "trips_performed_2026-01.csv", dtype=str)
    assert table.route_id.tolist() == ["09999C"]
    # An empty allowlist after exclusions must never expand to all routes.
    out = tmp_path / "empty"
    assert conversion.main([*args, "--output", str(out), "--routes", "9999C"]) == 1
    assert not list(out.glob("trips_performed*.csv"))


@pytest.mark.parametrize("bad", [None, "*", "9*9", "99**"])
def test_invalid_non_revenue_lists(tmp_path: Path, bad: str | None) -> None:
    path = tmp_path / "ids.txt"
    if bad:
        path.write_text(bad)
    dest = tmp_path / "out"
    args = ["--folder", str(tmp_path / "raw"), "--output", str(dest)]
    assert conversion.main([*args, "--non-revenue-routes-file", str(path)]) == 2
    assert not dest.exists()


def test_visits_only_daily_volumes(
    tmp_path: Path, feed: Path, partial_timepoints: Path, caplog: pytest.LogCaptureFixture
) -> None:
    out = tmp_path / "out"
    args = [*CSV, "--folder", str(partial_timepoints), "--output", str(out)]
    args += ["--gtfs", str(feed), "--routes", "B", "--no-trips-performed"]
    assert conversion.main(args) == 0
    visits = pd.read_csv(out / "timepoints_by_date.csv")
    assert visits.comparison.eq("volume").all()
    assert visits.coverage_pct.tolist() == [60, 80, 0, 0, 100]
    assert "visits: Low coverage" in caplog.text
    assert "CLEVER input gaps for runtime" not in caplog.text
    assert not (out / "schedule_by_date.csv").exists()
    check = pd.read_csv(out / "data_collection_checklist.csv")
    assert check.runtime_status.eq("DISABLED").all()
    assert check.visits_comparison.eq("volume").all()
    assert check.visits_status.tolist() == ["REVIEW", "OK", "MISSING", "MISSING", "OK"]


@pytest.mark.parametrize("fourth_stop", ["S4", "S2"], ids=["normal", "loop"])
def test_timepoint_coverage_when_clever_order_overlaps_gtfs_sequence(
    tmp_path: Path, feed: Path, partial_timepoints: Path, fourth_stop: str
) -> None:
    """CLEVER order 4 at 09:16 is GTFS sequence 8, even on a second visit to S2."""
    for path in (feed / "stop_times.txt", partial_timepoints / "visits.csv"):
        text = path.read_text().replace(",vendor,", ",S2,")
        path.write_text(text.replace(",S4,", f",{fourth_stop},"))
    day = "2026-01-06"
    out, qa = tmp_path / "out", tmp_path / "qa"
    args = [*SINGLE_CSV, "--folder", str(partial_timepoints), "--output", str(out)]
    shared = ["--gtfs", str(feed), "--routes", "B", "--min-coverage", "80"]
    assert conversion.main([*args, *shared, "--start", day, "--end", day]) == 0
    audit = ["--data-folder", str(out), "--output-dir", str(qa), "--service-date", day]
    assert tides_qaqc.main([*audit, *shared]) == 0

    route = pd.read_csv(out / "timepoints_by_date.csv").iloc[0]
    daily = pd.read_csv(out / "daily_coverage.csv").set_index("report").loc["visits"]
    checklist = pd.read_csv(out / "data_collection_checklist.csv").iloc[0]
    avl = pd.read_csv(qa / "avl_coverage.csv").set_index("level").loc["route"]
    assert (route.input_events, route.scheduled) == (4, 5)
    assert (route.observed, avl.observed) == (4, 4)
    assert (
        route.coverage_pct
        == daily.coverage_pct
        == checklist.visits_coverage_pct
        == avl.coverage_pct
        == 80
    )
    assert (
        route.schedule_flag
        == daily.schedule_flag
        == checklist.visits_status
        == avl.avl_flag
        == "OK"
    )
    assert checklist.recommended_action == "Accept"


@pytest.mark.parametrize(
    ("stop", "order", "clock", "expected"),
    [
        ("loop", 4, 86400, 8),  # Unique scheduled time, including service after midnight.
        ("loop", 4, None, 4),  # No clock, so the known sequence can still help.
        ("loop", 6, 85800, 6),  # Two calls at that time, one matching sequence.
        ("loop", 8, 85800, None),  # Sequence points outside the tied calls.
        ("vendor", 4, 85800, None),  # Vendor order cannot break a clock tie.
        ("vendor", 4, 86400, 8),
        ("ordinary", 8, 86400, None),
    ],
)
def test_converter_and_qa_use_the_same_loop_fallbacks(
    stop: str, order: int, clock: int | None, expected: int | None
) -> None:
    points = tuple(
        tides_qaqc.Point(seq, "loop", stamp) for seq, stamp in [(4, 85800), (6, 85800), (8, 86400)]
    )
    slot = tides_qaqc.Slot("B", "W", "c", "0", "23:50:00", points, frozenset({"loop", "ordinary"}))
    observation = tides_qaqc.Point(order, stop, clock)
    result = tides_qaqc.match_point(slot, observation, check_stop_ids=False)
    assert (result.seq if result else None) == expected
    assert (
        conversion.match_timepoint(
            points,
            frozenset({"ordinary"}),
            stop,
            order,
            clock if clock is not None else float("nan"),
        )
        == expected
    )


def test_timepoint_clock_does_not_credit_known_ordinary_stop(
    tmp_path: Path, feed: Path, partial_timepoints: Path
) -> None:
    with (feed / "stop_times.txt").open("a") as f:
        f.write("002,3,ordinary,09:12:00,09:12:00,0\n")
    visits = partial_timepoints / "visits.csv"
    visits.write_text(visits.read_text().replace(",vendor,", ",ordinary,"))
    out = tmp_path / "out"
    args = [*CSV, "--folder", str(partial_timepoints), "--output", str(out)]
    assert conversion.main([*args, "--gtfs", str(feed), "--routes", "B"]) == 0
    daily = pd.read_csv(out / "timepoints_by_date.csv")
    assert daily.observed.tolist() == [2, 3, 0, 0, 0]
    assert daily.scheduled.tolist() == [5] * 5


@pytest.mark.parametrize("explicit", [True, False])
def test_no_feed_warns_only_for_missing_input_dates(
    tmp_path: Path, partial_timepoints: Path, caplog: pytest.LogCaptureFixture, explicit: bool
) -> None:
    out = tmp_path / "out"
    args = [*CSV, "--folder", str(partial_timepoints), "--output", str(out)]
    if explicit:
        args += ["--start", "2026-01-04", "--end", "2026-01-10"]
    assert conversion.main(args) == 0
    warnings = [r.getMessage() for r in caplog.records if "CLEVER input gaps" in r.getMessage()]
    assert len(warnings) == 2
    assert "runtime" in warnings[0] and "2026-01-08 through" in warnings[0]
    assert "visits" in warnings[1] and "2026-01-07 through 2026-01-08" in warnings[1]
    for message in warnings:
        assert ("2026-01-04" in message) == explicit
        assert ("2026-01-10" in message) == explicit
    assert "Low coverage" not in caplog.text and "0% coverage" not in caplog.text
    assert not (out / "daily_coverage.csv").exists()
    assert not (out / "timepoints_by_date.csv").exists()
    check = pd.read_csv(out / "data_collection_checklist.csv").set_index("service_date")
    assert len(check) == (7 if explicit else 5)
    assert check.schedule.eq("NO_GTFS").all()
    assert (
        check[["scheduled_routes", "runtime_coverage_pct", "visits_coverage_pct"]]
        .isna()
        .all()
        .all()
    )
    assert check.loc["2026-01-05", "recommended_action"] == "Input present"
    assert check.loc["2026-01-07", "recommended_action"] == "Check for stop events"
    assert check.loc["2026-01-08", "recommended_action"] == "Check for both reports"
    assert check.loc["2026-01-09", "recommended_action"] == "Check for runtime"


@pytest.mark.parametrize("grouping", ["month", "single", "route"])
def test_mixed_route_and_systemwide_overlaps(
    tmp_path: Path, feed: Path, grouping: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A conflicting trip cannot contribute visits or a GTFS hit, even if both copies match."""
    raw, out = tmp_path / "raw", tmp_path / "out"
    (raw / "route").mkdir(parents=True)
    (raw / "all").mkdir()
    runs = runtime().assign(Operator="REDACTED_DRIVER")
    runs.to_csv(raw / "all" / "trips.csv", index=False)
    runs.loc[1, "Actual Finish Time"] = "1/5/2026 09:22"
    runs.to_csv(raw / "route" / "trips.csv", index=False)
    header = (
        "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,Scheduled Passing Time"
    )
    (raw / "all" / "events.csv").write_text(
        header + "\n1/5/2026,100,A-1,01,1,X,1/6/2026 00:11,1/6/2026 00:10\n"
        "1/5/2026,200,B,02,1,Y,1/5/2026 09:11,1/5/2026 09:10\n"
    )
    args = [*CSV, "--folder", str(raw), "--output", str(out), "--gtfs", str(feed)]
    args += ["--conflict-policy", "quarantine", "--output-grouping", grouping]
    # Route B now has no publishable rows. The other group remains valid.
    assert conversion.main(args) == (1 if grouping == "route" else 0)
    conflicts = pd.read_csv(out / "trips_conflicts.csv", dtype=str)
    assert conflicts.differing_fields.tolist() == ["actual_trip_end"] * 2
    assert conflicts.clever_trip_id.tolist() == ["200"] * 2
    assert set(conflicts.source_file.map(Path)) == {Path("all/trips.csv"), Path("route/trips.csv")}
    assert len(pd.read_csv(out / "unmatched_visits.csv")) == 1
    assert "1 duplicate source row removed" in caplog.text
    assert "Quarantined trips: 2 conflicting rows for 1" in caplog.text
    assert "Quarantined conflicting keys trips 1" in (out / "conversion.json").read_text()
    for table in ("trips_performed", "stop_visits"):
        files = list(out.glob(f"{table}*.csv"))
        assert len(files) == 1
        data = pd.read_csv(files[0], dtype=str)
        assert data.vehicle_id.tolist() == ["01"]
        assert not any("source_file" in name for name in data)
    assert pd.read_csv(out / "trip_match_audit.csv").route_id.tolist() == ["A-1"]
    assert pd.read_csv(out / "schedule_by_date.csv").coverage_pct.tolist() == [100, 0]
    assert pd.read_csv(out / "timepoints_by_date.csv").coverage_pct.tolist() == [100, 0]
    assert all("REDACTED_DRIVER" not in path.read_text() for path in out.iterdir())


@pytest.mark.parametrize("reverse", [True, False])
def test_overlap_keeps_complete_record_without_splicing(tmp_path: Path, reverse: bool) -> None:
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    complete = runtime().iloc[[1]]
    incomplete = complete.copy()
    incomplete["Actual Finish Time"] = ""
    parts = [complete, incomplete]
    if reverse:
        parts.reverse()
    for i, part in enumerate(parts):
        part.to_csv(raw / f"{i}.csv", index=False)
    args = [*SINGLE_CSV, "--folder", str(raw), "--no-stop-visits", "--output"]
    assert conversion.main([*args, str(out)]) == 0
    trips_out = pd.read_csv(out / "trips_performed.csv")
    assert trips_out.actual_trip_end.tolist() == ["2026-01-05T09:21:00"]
    assert not (out / "trips_conflicts.csv").exists()

    complete["Actual Start Time"] = ""
    complete.to_csv(raw / f"{int(reverse)}.csv", index=False)
    other = tmp_path / "other"
    assert conversion.main([*args, str(other)]) == 1
    assert not (other / "trips_performed.csv").exists()
    assert len(pd.read_csv(other / "trips_conflicts.csv")) == 2


def test_quarantine_visits_by_sequence_across_months(tmp_path: Path, feed: Path) -> None:
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    (feed / "calendar_dates.txt").write_text(
        "service_id,date,exception_type\nW,20260105,1\nW,20260205,1\n"
    )
    for month in (1, 2):
        day = f"{month}/5/2026"
        header = (
            "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Actual Time,"
            "Scheduled Passing Time"
        )
        rows = [
            f"{day},200,B,02,{seq},X,{day} 09:{minute},{day} 09:10"
            for seq, minute in [(1, 11), (1, 12), (2, 21)]
        ]
        (raw / f"{month}.csv").write_text("\n".join([header, *rows]))
    args = [*CSV, "--folder", str(raw), "--output", str(out), "--gtfs", str(feed)]
    args += ["--conflict-policy", "quarantine", "--no-trips-performed", "--routes", "B"]
    assert conversion.main(args) == 0
    conflicts = pd.read_csv(out / "visits_conflicts.csv")
    assert conflicts.source_file.tolist() == ["1.csv", "1.csv", "2.csv", "2.csv"]
    assert conflicts.trip_stop_sequence.tolist() == [1] * 4
    assert conflicts.differing_fields.str.contains("actual_arrival_time").all()
    for month in (1, 2):
        visits = pd.read_csv(out / f"stop_visits_2026-0{month}.csv")
        assert visits.trip_stop_sequence.tolist() == [2]
    assert pd.read_csv(out / "timepoints_by_date.csv").input_events.tolist() == [1, 1]
    assert "Quarantined conflicting keys visits 2" in (out / "conversion.json").read_text()


def test_quarantine_requires_audit_and_rejects_empty_output(tmp_path: Path) -> None:
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    rows = runtime().iloc[[1, 1]].reset_index(drop=True)
    rows.loc[1, "Block"] = "conflicting"
    rows.to_csv(raw / "trips.csv", index=False)
    args = [*CSV, "--folder", str(raw), "--output", str(out), "--conflict-policy", "quarantine"]
    assert conversion.main([*args, "--no-diagnostics"]) == 2
    assert not out.exists()
    assert conversion.main(args) == 1
    assert pd.read_csv(out / "trips_conflicts.csv").differing_fields.eq("block_id").all()
    assert not list(out.glob("trips_performed*.csv"))


@pytest.mark.parametrize("reverse", [False, True])
def test_separate_intervals_preserve_trips_and_verified_visits(
    tmp_path: Path, feed: Path, reverse: bool
) -> None:
    """A pre-service interval and two periods within an overnight trip need different treatment."""
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    rows = runtime()
    extra = rows.copy()
    rows.loc[0, "Actual Finish Time"] = "1/6/2026 00:14"
    extra.loc[0, "Actual Start Time"] = "1/6/2026 00:16"
    extra.loc[1, ["Actual Start Time", "Actual Finish Time"]] = [
        "1/5/2026 09:00",
        "1/5/2026 09:01",
    ]
    for i, data in enumerate([extra, rows] if reverse else [rows, extra]):
        data.to_csv(raw / f"trips{i}.csv", index=False)
    (raw / "events.csv").write_text(
        "Date,Trip,Route,Vehicle,Timepoint Order,Timepoint ID,Scheduled Passing Time,"
        "Arrival Time,Departure Time\n"
        "1/5/2026,100,A-1,01,1,X,1/6/2026 00:10,,1/6/2026 00:12\n"
        "1/5/2026,100,A-1,01,2,Y,1/6/2026 00:20,1/6/2026 00:23,\n"
    )
    args = [*CSV, "--folder", str(raw), "--output", str(out), "--gtfs", str(feed)]
    assert conversion.main(args) == 0
    got = pd.read_csv(out / "trips_performed_2026-01.csv").set_index("route_id")
    assert len(got) == 2
    assert got.loc["B", "raw_actual_trip_start"] == "2026-01-05T09:11:00"
    assert got.loc["B", "raw_actual_trip_end"] == "2026-01-05T09:21:00"
    assert pd.isna(got.loc["A-1", "raw_actual_trip_start"])
    assert pd.isna(got.loc["A-1", "raw_actual_trip_end"])
    assert got.loc["A-1", "planning_runtime_min"] == 11
    intervals = pd.read_csv(out / "runtime_intervals.csv")
    assert len(intervals) == 4 and intervals.actual_trip_start.notna().all()
    assert set(intervals.source_file) == {"trips0.csv", "trips1.csv"}
    assert intervals.groupby("route_id").resolution.first().to_dict() == {
        "A-1": "multiple_intervals_in_schedule",
        "B": "single_interval_in_schedule",
    }
    assert not (out / "trips_conflicts.csv").exists()
    assert len(pd.read_csv(out / "trip_match_audit.csv")) == 2
    assert pd.read_csv(out / "schedule_by_date.csv").coverage_pct.tolist() == [100, 100]
    assert len(pd.read_csv(out / "stop_visits_2026-01.csv")) == 2


@pytest.mark.parametrize(
    ("start", "end", "block"),
    [("09:12", "09:23", "c"), ("09:01", "09:02", "other"), ("09:01", "09:00", "c")],
)
def test_overlapping_or_inconsistent_trip_intervals_still_fail(
    tmp_path: Path, start: str, end: str, block: str
) -> None:
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.mkdir()
    rows = runtime().iloc[[1, 1]].reset_index(drop=True)
    rows.loc[0, ["Actual Start Time", "Actual Finish Time", "Block"]] = [
        f"1/5/2026 {start}",
        f"1/5/2026 {end}",
        block,
    ]
    rows.to_csv(raw / "trips.csv", index=False)
    assert conversion.main([*CSV, "--folder", str(raw), "--output", str(out)]) == 1
    assert len(pd.read_csv(out / "trips_conflicts.csv")) == 2
    assert not (out / "runtime_intervals.csv").exists()
