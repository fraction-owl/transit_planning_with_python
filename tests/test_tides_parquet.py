"""Check optional TIDES Parquet inputs against the existing CSV path."""

from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd
import pytest

import run_planning_tools as runner
from scripts.operations_tools import otp_runtime as otp
from scripts.operations_tools import runtime_by_route as runtime
from scripts.operations_tools import tides_qaqc as qa
from scripts.operations_tools import trip_runtime_diagnostics as diag
from scripts.ridership_tools import ridership_from_tides as rider

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


def pair(root: Path, name: str, rows: list[list[str]]) -> tuple[Path, Path]:
    """Write equivalent files with a one-row Parquet group to exercise boundaries."""
    text, archive = root / (name + ".csv"), root / (name + ".parquet")
    with text.open("w", encoding="utf-8-sig", newline="") as file:
        csv.writer(file).writerows(rows)
    pq.write_table(pa.table(dict(zip(rows[0], zip(*rows[1:])))), str(archive), row_group_size=1)
    return text, archive


@pytest.mark.parametrize("keep", [True, False])
def test_text_rules(tmp_path: Path, keep: bool) -> None:
    """Preserve identifiers and match default and APC-specific placeholder handling."""
    files = pair(
        tmp_path,
        "stop_visits",
        [
            ["stop_id", "boarding_1", "time", "alighting_1"],
            ["0007", "", "25:01:00", "0"],
            ["RIBS4", "NA", "", "NULL"],
            ["05", "n/a", " ", "2"],
        ],
    )
    for module in (otp, rider):
        a, b = [module.load_tides_csv(f, "stop_visits", keep_text=keep) for f in files]
        pd.testing.assert_frame_equal(a, b)
    assert list(qa.read(files[0])) == list(qa.read(files[1]))


def test_native_nullable(tmp_path: Path) -> None:
    """A native nullable integer key cannot pass through a floating-point conversion."""
    file = tmp_path / "trips_performed.parquet"
    pq.write_table(
        pa.table({"vehicle_id": [9007199254740993, None], "active": [True, False]}), str(file)
    )
    data = otp.load_tides_csv(file, "trips_performed")
    assert data.vehicle_id[0] == "9007199254740993"
    assert pd.isna(data.vehicle_id[1])
    assert list(qa.read(file))[1]["vehicle_id"] == ""


def test_folder_and_collision(tmp_path: Path) -> None:
    """Refuse competing copies while keeping explicit file selection available."""
    text, archive = pair(tmp_path, "stop_visits", [["stop_id"], ["0007"]])
    with pytest.raises(otp.InputDataError, match="Both CSV"):
        otp.tides_input_files(tmp_path, otp.STOP_VISITS_PATTERN, "stop_visits")
    with pytest.raises(ValueError, match="Multiple"):
        qa._table_path(tmp_path, "stop_visits")
    text.unlink()
    assert otp.tides_input_files(tmp_path, otp.STOP_VISITS_PATTERN, "stop_visits") == [archive]


def test_runtime_and_discovery(tmp_path: Path) -> None:
    """Check projected reads, actual times, day keys and recursive route discovery."""
    folder = tmp_path / "nested"
    folder.mkdir()
    text, archive = pair(
        folder,
        "trips_performed",
        [
            [
                "route_id",
                "direction_id",
                "service_date",
                "trip_id_performed",
                "schedule_trip_start",
                "schedule_trip_end",
                "actual_trip_start",
                "actual_trip_end",
            ],
            [
                "301",
                "0",
                "2026-10-05",
                "001",
                "2026-10-05T05:00:00",
                "2026-10-05T06:00:00",
                "2026-10-05T05:02:00",
                "2026-10-05T06:02:00",
            ],
        ],
    )
    expected = diag.load_trip_files([text])
    pd.testing.assert_frame_equal(expected, diag.load_trip_files([archive]))
    with pytest.raises(ValueError, match="copies"):
        diag._discover_route_csvs(tmp_path)
    text.unlink()
    assert diag._discover_route_csvs(tmp_path) == {"301": [archive]}
    stops = pair(
        folder,
        "stop_visits",
        [
            [
                "service_date",
                "trip_id_performed",
                "trip_stop_sequence",
                "actual_arrival_time",
                "actual_departure_time",
                "unneeded",
            ],
            ["2026-10-05", "001", "1", "2026-10-05T05:01:00", "2026-10-05T05:02:00", "x"],
            ["2026-10-05", "001", "2", "2026-10-05T06:02:00", "2026-10-05T06:03:00", "y"],
        ],
    )
    frames = [runtime.compute_trip_runtimes(runtime.load_stop_visits(p)) for p in stops]
    pd.testing.assert_frame_equal(*frames)
    assert frames[0]["actual_runtime_min"].iloc[0] == 60


def test_preflight(tmp_path: Path) -> None:
    """Keep projection limited to requested columns in preflight."""
    _, p = pair(
        tmp_path,
        "trips_performed",
        [
            ["service_date", "trip_id_performed", "route_id", "other"],
            ["2026-01-05", "1", "007", "discard"],
        ],
    )
    fields = "service_date trip_id_performed"
    assert list(runner._inspect_rows(p, fields, "route_id")) == [
        dict(service_date="2026-01-05", trip_id_performed="1", route_id="007")
    ]
    with pytest.raises(ValueError, match="missing"):
        list(runner._inspect_rows(p, "missing", ""))


def test_pattern_output(tmp_path: Path) -> None:
    """CSV and Parquet TIDES pairs should produce identical ordered monthly CSVs."""
    trips = pair(
        tmp_path,
        "trips_performed",
        [
            ["service_date", "trip_id_performed", "route_id", "direction_id", "pattern_id"],
            ["2026-03-02", "001", "007", "0", ""],
        ],
    )
    visits = pair(
        tmp_path,
        "stop_visits",
        [
            [
                "service_date",
                "trip_id_performed",
                "pattern_id",
                "scheduled_stop_sequence",
                "stop_id",
                "timepoint",
                "schedule_departure_time",
                "actual_departure_time",
            ],
            [
                "2026-03-02",
                "001",
                "X",
                "1",
                "04",
                "True",
                "2026-03-02T08:00:00",
                "2026-03-02T08:00:00",
            ],
        ],
    )
    outputs = []
    for trip, visit in zip(trips, visits):
        dest = tmp_path / ("out" + trip.suffix)
        assert (
            otp.main(
                [
                    "--trips-performed",
                    str(trip),
                    "--stop-visits",
                    str(visit),
                    "--output-dir",
                    str(dest),
                    "--measures",
                    "otp",
                    "--levels",
                    "route_stop",
                    "--monthly-reports",
                    "--no-charts",
                    "--no-stop-flags",
                    "--rdt",
                    "007,0,1",
                ]
            )
            == 0
        )
        outputs.append((dest / "otp/monthly/patterns/monthly.csv").read_bytes())
    assert outputs[0] == outputs[1]
    assert b"007,0,X,2026-03,1,04," in outputs[0]


def test_corrupt_file(tmp_path: Path) -> None:
    """Report corrupt Parquet without trying to parse it as CSV."""
    p = tmp_path / "broken.parquet"
    p.write_bytes(b"broken")
    with pytest.raises(otp.InputDataError, match="broken.parquet"):
        otp.load_tides_csv(p, "stop_visits")
    with pytest.raises(ValueError, match="broken.parquet"):
        list(qa.read(p))


def test_qa_direct_pair(tmp_path: Path) -> None:
    """Write identical readiness reports using each source format."""
    trips = pair(
        tmp_path,
        "trips_performed",
        [
            ["service_date", "trip_id_performed", "route_id", "vehicle_id"],
            ["2026-01-05", "07", "007", "23"],
        ],
    )
    visits = pair(
        tmp_path,
        "stop_visits",
        [
            [
                "service_date",
                "trip_id_performed",
                "trip_stop_sequence",
                "actual_departure_time",
                "schedule_departure_time",
                "timepoint",
                "boarding_1",
                "alighting_1",
            ],
            ["2026-01-05", "07", "1", "08:00:00", "08:01:00", "true", "0", "1"],
        ],
    )
    results = []
    for tr, sv in zip(trips, visits):
        dest = tmp_path / ("out" + tr.suffix)
        assert (
            qa.main(
                ["--trips-performed", str(tr), "--stop-visits", str(sv), "--output-dir", str(dest)]
            )
            == 0
        )
        results.append((dest / "analysis_readiness.csv").read_bytes())
    assert results[0] == results[1]


@pytest.mark.parametrize("monthly", [False, True])
def test_runner_direct_archive(tmp_path: Path, monthly: bool) -> None:
    """Exercise real preflight and child processes with no CSVs in the data folder."""
    pytest.importorskip("matplotlib")
    from scripts.conversion_tools import tides_to_parquet

    root = Path(__file__).resolve().parents[1]
    source = root / "sample_data" / "tides"
    archive = tmp_path / "archive"
    assert tides_to_parquet.main(["--input-path", str(source), "--output-dir", str(archive)]) == 0
    config = tmp_path / "settings"
    runner.templates(config, True)
    paths = config / "input_paths.txt"
    text = paths.read_text(encoding="utf-8").replace(
        "../sample_data/", (root / "sample_data").as_posix() + "/"
    )
    for table in ("stop_visits", "trips_performed"):
        file = archive / (table + ".parquet")
        target = file
        if monthly:
            rows = pq.read_table(file).to_pylist()
            for month in sorted({qa.day(r["service_date"])[:7] for r in rows}):
                part = [r for r in rows if qa.day(r["service_date"]).startswith(month)]
                pq.write_table(pa.Table.from_pylist(part), archive / f"{table}_{month}.parquet")
            file.unlink()
            target = archive
        text = text.replace((source / (table + ".csv")).as_posix(), target.as_posix())
    paths.write_text(text, encoding="utf-8")
    settings = runner.settings_from(config)
    for name in ("stop_visits", "trips_performed"):
        assert Path(settings[name]).suffix == ("" if monthly else ".parquet")
    output = tmp_path / "out"
    assert (
        runner.main(
            [
                "--settings-dir",
                str(config),
                "--only",
                "tides_qaqc,otp,ridership",
                "--output-dir",
                str(output),
            ]
        )
        == 0
    )
    with next(output.glob("run_*/run_summary.csv")).open(encoding="utf-8-sig") as handle:
        assert {r["job"]: r["status"] for r in csv.DictReader(handle)} == {
            "tides_qaqc": "SUCCESS",
            "otp": "SUCCESS",
            "operations_trends": "SUCCESS",
            "ridership": "SUCCESS",
        }
    assert not list(output.rglob("trips_performed.csv"))
    assert not list(output.rglob("stop_visits.csv"))
