"""Test planning geography, native coverage contracts and workbook integration."""

from __future__ import annotations

import csv
import shutil
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

import planning_access as access
import run_planning_tools as runner
from scripts.gtfs_exports import route_profile as profile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/gtfs/gtfs_basic"
TRACT = "01001000100"
BLOCK = TRACT + "1001"


def counts(folder: Path) -> Path:
    path = folder / "employment.csv"
    path.write_text(
        f"GEOID20,C000,jobs_year\n{BLOCK},40000,2024\n{TRACT}1002,60000,2024\n{TRACT}2000,0,2024\n"
    )
    return path


@pytest.mark.parametrize(("width", "expected"), [(11, 100000), (12, 100000), (15, 40000)])
def test_match_population_geography(tmp_path: Path, width: int, expected: int) -> None:
    cfg = {"employment_csv": str(counts(tmp_path))}
    frame = pd.DataFrame({"GEOID": ["1500000US" + BLOCK[:width]], "FIPS": ["01001"]})
    access.join_jobs(frame, cfg)
    assert frame.tot_empl.tolist() == [expected]
    assert cfg["jobs_year"] == "2024"
    assert cfg["jobs_geography"] == access.LEVELS[width]
    with pytest.raises(ValueError, match="Both"):
        access.join_jobs(frame, cfg)


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (f"{BLOCK},-1,2024", "nonnegative"),
        (f"{BLOCK},,2024", "nonnegative"),
        (f"{BLOCK},1,2024\n{BLOCK},1,2024", "Duplicate"),
        (f"{BLOCK},1,2024\n{TRACT}1000,2,2023", "jobs_year"),
        (f"{TRACT},1,2024", "coarser"),
        (f"{BLOCK[1:]},1,2024", "leading zeros"),
        (f"{TRACT}1002,1,2024", "lacks 1 population"),
    ],
)
def test_reject_wrong_grain_or_incomplete_join(tmp_path: Path, data: str, error: str) -> None:
    path = tmp_path / "jobs.csv"
    path.write_text("w_geocode,C000,jobs_year\n" + data + "\n")
    with pytest.raises(ValueError, match=error):
        access.workplace_counts(path, [BLOCK], {})


def test_geo_counts_and_gaps() -> None:
    frame = access.canonical_fields(pd.DataFrame({"POP_TOT": [100], "EMP_TOT": [0]}))
    assert list(frame.columns) == ["total_pop", "tot_empl"]
    assert access.employment(0, 1)["jobs"] == 0
    assert access.employment()["jobs"] is None
    assert access.employment(100, 0.2)["jobs"] is None
    assert access.employment(100, 0.2)["jobs_status"] == "Partial"
    assert access.employment(100, 0)["jobs_status"] == "Unavailable"
    with pytest.raises(ValueError, match="overlapping"):
        access.measure(10, 1.1)


def test_read_only_network_uri() -> None:
    assert (
        runner.sqlite_read_uri("file://example/folder/A%20%231.gpkg")
        == "file:////example/folder/A%20%231.gpkg?mode=ro"
    )
    assert runner.sqlite_read_uri("file:///C:/a.gpkg") == "file:///C:/a.gpkg?mode=ro"


def test_native_job_join(tmp_path: Path) -> None:
    """ArcGIS cursors can yield a different order on update."""
    updated = {}
    rows = [[TRACT + "2", None], [TRACT + "1", None]]

    class Cursor:
        def __iter__(self) -> Iterator[list]:
            return iter(rows)

        def updateRow(self, row) -> None:
            updated[row[0]] = row[1]

    renamed = []
    arc = SimpleNamespace(
        ListFields=lambda _: [SimpleNamespace(name=k) for k in ("GEOID", "total_pop")],
        management=SimpleNamespace(
            AddField=lambda *a: None, AlterField=lambda *a: renamed.append(a)
        ),
        da=SimpleNamespace(
            SearchCursor=lambda *a: nullcontext(reversed(rows)),
            UpdateCursor=lambda *a: nullcontext(Cursor()),
        ),
    )
    config = {"employment_csv": str(counts(tmp_path))}
    access.prepare_arc_fields(arc, "working", config)
    assert renamed == [("working", "total_pop", "POP_TOT", "POP_TOT")]
    assert updated == {TRACT + "2": 0, TRACT + "1": 100000}


def test_ntd_source_checks(tmp_path: Path) -> None:
    folder = tmp_path / "ntd"
    folder.mkdir()
    source = folder / "ntd_by_day.csv"
    source.write_text(
        "Route ID,Day,Match,Daily boardings,PPH,PPT actual,PPM,Flags\n"
        "001,Weekday,Passenger,0,0,,0,ACTUAL_TRIPS\n"
        "002,Weekday,Overlapping keys,7,8,9,10,\n"
        "001,Saturday,Passenger,7,8,9,10,\n"
    )
    assert profile.monthly_tables(tmp_path, {"ntd": "FAILED"}, {}) == ({}, {})
    detail, weekday = profile.monthly_tables(tmp_path, {"ntd": "SUCCESS"}, {})
    assert len(detail["NTD by day"]) == 3 and list(weekday) == ["001"]
    assert weekday["001"]["PPH"] == 0 and weekday["001"]["PPT actual"] is None
    with source.open("a") as f:
        f.write("001,Weekday,Passenger,1,2,3,4,\n")
    assert profile.monthly_tables(tmp_path, {"ntd": "SUCCESS"}, {}) == ({}, {})
    assert profile.display_format("Record coverage") == profile.display_format("OTP") == "0.0%"
    assert profile.display_format("Radius mi") == "#,##0.00"


@pytest.mark.parametrize("backend", ["gpd", "gpd_shp", "arcpy"])
def test_join_to_workbook(tmp_path: Path, backend: str) -> None:
    """Check a full run from prepared polygons and NTD, without AVL or Title VI."""
    runner.templates(tmp_path)
    counts(tmp_path)
    feed = tmp_path / "feed"
    shutil.copytree(FIXTURE, feed, ignore=shutil.ignore_patterns("frequencies.txt"))
    if backend.startswith("gpd"):
        gpd = pytest.importorskip("geopandas")
        from shapely.geometry import box

        filename = "pop.gpkg" if backend == "gpd" else "pop.shp"
        layer = gpd.GeoDataFrame(
            {"GEOID": [TRACT + "1"], "POP_TOT": [100000]},
            geometry=[box(-77.2, 38.6, -76.9, 38.9)],
            crs=4326,
        )
        layer.to_file(tmp_path / filename, index=False)
    else:
        arc = pytest.importorskip("arcpy")
        filename = "pop.shp"
        src = str(tmp_path / filename)
        sr = arc.SpatialReference(4326)
        arc.management.CreateFeatureclass(str(tmp_path), filename, "POLYGON", spatial_reference=sr)
        arc.management.AddField(src, "GEOID", "TEXT", field_length=12)
        arc.management.AddField(src, "total_pop", "DOUBLE")
        shape = arc.FromWKT(
            "POLYGON ((-77.2 38.6,-77.2 38.9,-76.9 38.9,-76.9 38.6,-77.2 38.6))", sr
        )
        with arc.da.InsertCursor(src, ["GEOID", "total_pop", "SHAPE@"]) as cur:
            cur.insertRow([TRACT + "1", 100000, shape])
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(
        [
            "MTH_YR",
            "ROUTE_NAME",
            "SERVICE_PERIOD",
            "SCHEDULE_NAME",
            "MTH_BOARD",
            "DAYS",
            "MTH_REV_HOURS",
            "ACTUAL_TRIPS",
            "ASCH_TRIPS",
            "REV_MILES",
            "MTH_PASS_MILES",
        ]
    )
    sheet.append(["Oct-26", "R1", "Weekday", "A", 1234, 20, 200, 10, 15, 100, 4936])
    book.save(tmp_path / "ntd.xlsx")
    inputs = tmp_path / "input_paths.txt"
    inputs.write_text(
        inputs.read_text()
        .replace("gtfs = ", f"gtfs = {feed}", 1)
        .replace("demographics = ", f"demographics = {filename}", 1)
        .replace('employment_csv = ""', "employment_csv = employment.csv")
        .replace('ntd_workbook = ""', "ntd_workbook = ntd.xlsx")
    )
    cfg = runner.settings_from(tmp_path)
    cfg.update(
        gis_backend=backend.split("_")[0], period_start="2026-10-01", period_end="2026-10-31"
    )
    out = tmp_path / "results"
    assert (
        runner.run_batch(ROOT, tmp_path, cfg, ["ntd", "coverage", "route_profile"], out, False) == 0
    )
    folder = next(out.glob("run_*"))
    assert (folder / "coverage/route_coverage_runlog.txt").exists()
    wb = load_workbook(folder / "route_profile/route_profile.xlsx")
    try:
        routes = wb["Routes"]
        head = [c.value for c in routes[1]]
        assert head[head.index("Population coverage") + 1] == "Jobs served"
        values = dict(zip(head, routes[2]))
        assert values["Route ID"].value == "R1"
        assert values["Jobs served"].value == values["Residents served"].value > 0
        assert values["Weekday boardings"].value is None
        assert values["NTD avg weekday boardings"].value == 61.7
        assert values["NTD weekday PPT actual"].value == 6.17
        assert values["NTD weekday PPT actual"].number_format == "#,##0.0"
        assert values["NTD weekday PPM"].number_format == "#,##0.00"
        net = dict(zip([c.value for c in wb["Network"][1]], [c.value for c in wb["Network"][2]]))
        assert net["Jobs geography"] == "block group" and net["Jobs year"] == "2024"
        assert net["Jobs served"] == net["Residents served"] > 0
        assert net["Jobs served"] < sum(
            row[head.index("Jobs served")].value or 0 for row in list(routes.rows)[1:]
        )
        assert values["NTD weekday avg trip length mi"].value == 4
        assert values["NTD weekday avg onboard load"].value == 2.468
        for name in ("NTD weekday avg trip length mi", "NTD weekday avg onboard load"):
            assert values[name].number_format == "#,##0.0"
        for name in ("NTD by day", "NTD totals"):
            sheet = wb[name]
            row = dict(zip([c.value for c in sheet[1]], [c.value for c in sheet[2]]))
            assert row["Passenger mi"] == 4936 and row["Revenue mi"] == 2000
            assert row["Avg trip length mi"] == 4 and row["Avg onboard load"] == 2.468
    finally:
        wb.close()
    with (folder / "route_profile/routes.csv").open(encoding="utf-8-sig") as f:
        assert float(next(csv.DictReader(f))["NTD weekday PPT actual"]) == 6.17
