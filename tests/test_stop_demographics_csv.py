from __future__ import annotations

import csv
import hashlib
import logging
import re
import zipfile
from pathlib import Path

import geopandas as gpd
import matplotlib
import pandas as pd
import pytest
from shapely.geometry import box

matplotlib.use("Agg")

from scripts.service_coverage import gtfs_service_demographics_gpd as mod


def _sample(folder: Path) -> list[str]:
    feed = folder / "feed"
    feed.mkdir()
    # One repeated visit, a stop outside the block, and a weekend-only stop.
    files = {
        "calendar": "service_id,monday\nweekday,1\nweekend,0\n",
        "routes": "route_id,route_short_name\nr,Blue\n",
        "trips": "route_id,trip_id,service_id\nr,T,weekday\nr,W,weekend\n",
        "stop_times": "trip_id,stop_id,stop_sequence\nT,001,1\nT,002,2\nT,001,3\nW,003,1\n",
        "stops": (
            "stop_id,stop_code,stop_lat,stop_lon\n"
            '001,"02,3",38.9,-77.03\n'
            "002,,38.9,-77.06\n"
            "003,007,38.9,-77.03\n"
        ),
    }
    for name, data in files.items():
        (feed / f"{name}.txt").write_text(data, encoding="utf-8")
    blocks = folder / "blocks.shp"
    gpd.GeoDataFrame(
        {"total_pop": [93], "total_hh": [41]},
        geometry=[box(-77.0301, 38.8999, -77.0299, 38.9001)],
        crs="EPSG:4326",
    ).to_file(blocks)
    return [
        "--analysis-mode",
        "stop",
        "--gtfs-path",
        str(feed),
        "--demographics-shp",
        str(blocks),
        "--output-dir",
        str(folder / "out"),
        "--service-ids",
        "weekday",
    ]


def _inputs(folder: Path) -> dict[Path, tuple[bytes, int]]:
    return {
        p: (p.read_bytes(), p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file() and p.parent.name != "out"
    }


def _rows(folder: Path) -> list[list[str]]:
    with (folder / "out" / mod.STOP_CSV_FILENAME).open(encoding="utf-8", newline="") as f:
        return list(csv.reader(f))


def test_csv_matches_individual_totals_and_preserves_ids(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    args = _sample(tmp_path)
    originals = _inputs(tmp_path)
    with caplog.at_level(logging.INFO):
        assert mod.main([*args, "--stop-output", "csv"]) == 0
    assert _rows(tmp_path) == [
        ["stop_id", "stop_code", "status", "synthetic_total_pop", "synthetic_total_hh"],
        ["001", "02,3", "ok", "93", "41"],
        ["002", "", "no_intersection", "0", "0"],
    ]
    out = tmp_path / "out"
    assert {p.name for p in out.iterdir()} == {
        "stop_demographics.csv",
        "stop_demographics.progress",
        "stop_demographics_runlog.txt",
    }
    assert "Stops 2/2" in caplog.text
    assert "no_intersection" in caplog.text
    log = (out / "stop_demographics_runlog.txt").read_text(encoding="utf-8")
    assert mod.extract_config_block(Path(mod.__file__)) in log
    assert "Run timestamp:" in log and str(Path(mod.__file__).resolve()) in log
    assert "GTFS stops.txt" in log and "Stop output:" in log
    assert hashlib.sha256((out / mod.STOP_CSV_FILENAME).read_bytes()).hexdigest() in log
    assert _inputs(tmp_path) == originals

    # Without --stop-output the same stop still produces a workbook, GIS and plot.
    figures = mod.plt.get_fignums()
    assert mod.main([*args, "--stops-include", "001"]) == 0
    assert mod.plt.get_fignums() == figures
    assert (out / "stop_001_service_buffer_data.shp").is_file()
    book = pd.read_excel(out / "stop_001_service_buffer_data.xlsx")
    assert book.to_dict(orient="records") == [{"synthetic_total_pop": 93, "synthetic_total_hh": 41}]


def test_no_service_area_is_unavailable_instead_of_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _sample(tmp_path)
    monkeypatch.setattr(mod, "build_service_area_polygon", lambda *a, **kw: None)
    assert mod.main([*args, "--stop-output", "csv", "--stops-include", "001"]) == 0
    assert _rows(tmp_path)[1:] == [["001", "02,3", "no_service_area", "", ""]]


def test_restart_skips_complete_stops_and_recovers_a_torn_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _sample(tmp_path)
    fresh = [*args, "--stop-output", "csv"]
    resume = [*args, "--stop-output", "resume-csv"]
    out = tmp_path / "out"
    report = out / mod.STOP_CSV_FILENAME
    progress = out / "stop_demographics.progress"
    analyze = mod.build_service_area_polygon
    visits: list[str] = []

    def interrupt(points: gpd.GeoDataFrame, **kwargs: object) -> gpd.GeoDataFrame | None:
        visits.append(points["stop_id"].iloc[0])
        if len(visits) == 2:
            raise KeyboardInterrupt
        return analyze(points, **kwargs)

    monkeypatch.setattr(mod, "build_service_area_polygon", interrupt)
    with pytest.raises(KeyboardInterrupt):
        mod.main(fresh)
    assert not report.exists()
    with progress.open("ab") as f:
        f.write(b"partial second record")
    assert mod.main(resume) == 0
    assert visits == ["001", "002", "002"]
    resumed = report.read_bytes()
    assert mod.main(fresh) == 0
    assert visits[-2:] == ["001", "002"]
    assert report.read_bytes() == resumed

    # A damaged CSV is rebuilt from verified work without any new spatial calculations.
    report.write_bytes(b"incomplete")
    visits.clear()
    assert mod.main(resume) == 0
    assert not visits
    assert report.read_bytes() == resumed


@pytest.mark.parametrize("change", ["inputs", "settings", "corrupt", "reordered", "extra"])
def test_resume_refuses_mismatches_without_replacing_the_report(
    tmp_path: Path, change: str, caplog: pytest.LogCaptureFixture
) -> None:
    args = _sample(tmp_path)
    assert mod.main([*args, "--stop-output", "csv"]) == 0
    report = tmp_path / "out" / mod.STOP_CSV_FILENAME
    original = report.read_bytes()
    progress = report.with_suffix(".progress")
    header, first, second = progress.read_bytes().splitlines(keepends=True)
    if change == "inputs":
        stops = tmp_path / "feed" / "stops.txt"
        stops.write_bytes(stops.read_bytes().replace(b"38.9", b"38.8"))
    elif change == "settings":
        args += ["--buffer-distance", "1.75"]
    elif change == "corrupt":
        progress.write_bytes(header + first.replace(b"93", b"92") + second)
    elif change == "reordered":
        progress.write_bytes(header + second + first)
    else:
        progress.write_bytes(header + first + second + second)
    prior = progress.read_bytes()
    assert mod.main([*args, "--stop-output", "resume-csv"]) == 1
    assert "--stop-output csv" in caplog.text
    assert report.read_bytes() == original
    assert progress.read_bytes() == prior


def test_missing_and_duplicate_stop_ids_are_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    args = _sample(tmp_path)
    stops = tmp_path / "feed" / "stops.txt"
    stops.write_bytes(stops.read_bytes().replace(b"002,", b"001,"))
    assert mod.main([*args, "--stop-output", "csv"]) == 1
    assert "Missing: 002" in caplog.text and "Duplicate: 001" in caplog.text
    assert not (tmp_path / "out" / mod.STOP_CSV_FILENAME).exists()


def test_input_change_mid_export_leaves_no_reusable_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _sample(tmp_path)
    analyze = mod.build_service_area_polygon
    stops = tmp_path / "feed" / "stops.txt"
    original = stops.read_bytes()

    def change_input(points: gpd.GeoDataFrame, **kwargs: object) -> gpd.GeoDataFrame | None:
        if points["stop_id"].iloc[0] == "002":
            stops.write_bytes(original + b"\n")
        return analyze(points, **kwargs)

    monkeypatch.setattr(mod, "build_service_area_polygon", change_input)
    assert mod.main([*args, "--stop-output", "csv"]) == 1
    report = tmp_path / "out" / mod.STOP_CSV_FILENAME
    assert not report.exists()
    stops.write_bytes(original)
    assert mod.main([*args, "--stop-output", "resume-csv"]) == 1
    assert not report.exists()


def test_second_writer_cannot_truncate_progress(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    args = _sample(tmp_path)
    progress = tmp_path / "out" / "stop_demographics.progress"
    with mod._lock_stop_progress(progress, resume=False) as writer:
        writer.write(b"first writer")
        writer.flush()
        assert mod.main([*args, "--stop-output", "csv"]) == 1
        assert "Cannot lock" in caplog.text
    assert progress.read_bytes() == b"first writer"
    assert mod.main([*args, "--stop-output", "csv"]) == 0


def test_restart_after_sidecar_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _sample(tmp_path)
    assert mod.main([*args, "--stop-output", "csv"]) == 0
    report = tmp_path / "out" / mod.STOP_CSV_FILENAME
    original = report.read_bytes()
    replace = Path.replace

    def interrupt(path: Path, target: Path) -> Path:
        if target == report:
            raise KeyboardInterrupt
        return replace(path, target)

    args[-1] = "weekend"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            mod.main([*args, "--stop-output", "csv"])
    # A previous CSV must never appear under the newly published log.
    assert not report.exists()
    assert next(report.parent.glob("*.previous")).read_bytes() == original
    assert mod.main([*args, "--stop-output", "resume-csv"]) == 0
    assert _rows(tmp_path)[1:] == [["003", "007", "ok", "93", "41"]]
    log = (report.parent / "stop_demographics_runlog.txt").read_text(encoding="utf-8")
    assert hashlib.sha256(report.read_bytes()).hexdigest() in log


@pytest.mark.parametrize("zipped", [False, True])
def test_csv_keeps_literal_gtfs_values_and_records_stop_buffer_fallback(
    tmp_path: Path, zipped: bool, caplog: pytest.LogCaptureFixture
) -> None:
    args = _sample(tmp_path)
    feed = tmp_path / "feed"
    (feed / "stops.txt").write_text(
        "stop_id,stop_code,stop_lat,stop_lon\n"
        "NA,NA,38.9,-77.03\n"
        "NULL,,38.9,-77.06\n"
        "NaN,NULL,38.9,-77.03\n"
        "004,NaN,38.9,-77.03\n",
        encoding="utf-8",
    )
    (feed / "stop_times.txt").write_text(
        "trip_id,stop_id,stop_sequence\nT,NA,1\nT,NULL,2\nT,NaN,3\nT,004,4\nT,NA,5\n",
        encoding="utf-8",
    )
    # Per-stop analysis never needs route lines. Loading this file would fail.
    (feed / "shapes.txt").write_bytes(b"\xff")
    if zipped:
        archive = tmp_path / "feed.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for path in feed.iterdir():
                bundle.write(path, f"wrapper/{path.name}")
        args[args.index("--gtfs-path") + 1] = str(archive)
    args += ["--service-area-method", "route_buffer"]
    for mode in ("csv", "resume-csv"):
        with caplog.at_level(logging.INFO):
            assert mod.main([*args, "--stop-output", mode]) == 0
        assert [row[:2] for row in _rows(tmp_path)[1:]] == [
            ["NA", "NA"],
            ["NULL", ""],
            ["NaN", "NULL"],
            ["004", "NaN"],
        ]
        log = (tmp_path / "out" / "stop_demographics_runlog.txt").read_text(encoding="utf-8")
        assert re.search(r"^Service-area method:\s+stop_buffer$", log, re.M)
        assert re.search(r"^Requested service-area method:\s+route_buffer$", log, re.M)
        assert "Route geometry:" not in log and "GTFS shapes.txt:" not in log
    assert "4 reused" in caplog.text


@pytest.mark.parametrize(
    "name",
    ["nested/stops.csv", r"nested\stops.csv", "stops.progress", "EXPRESS_ORIGIN_CANDIDATES.CSV"],
)
def test_invalid_csv_name_rejected_before_opening_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    args = _sample(tmp_path)
    monkeypatch.setattr(mod, "STOP_CSV_FILENAME", name)
    assert mod.main([*args, "--stop-output", "csv"]) == 1
    assert not (tmp_path / "out").exists()
