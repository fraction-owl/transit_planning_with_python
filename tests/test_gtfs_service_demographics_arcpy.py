"""Tests for scripts/service_coverage/gtfs_service_demographics_arcpy.py.

Covers the demographics schema detection, the service-day selection, and where the
projected buffers are written. ArcPy is unavailable outside ArcGIS Pro, so a stand-in
module answers ``arcpy.ListFields`` from an in-memory field list and ``arcpy.Exists``
with True; no geoprocessing runs (the clip tests record the calls instead).
"""

from __future__ import annotations

import csv
import hashlib
import importlib
import logging
import os
import re
import sys
import types
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path

import pandas as pd
import pytest

MODULE = "scripts.service_coverage.gtfs_service_demographics_arcpy"

_BASE_FIELDS = [
    "POP_TOT",
    "HH_TOT",
    "HH_LOWINC",
    "PCT_LOWINC",
    "MINOR_CNT",
    "PCT_MINOR",
    "EMP_LO",
    "EMP_TOT",
]
_LAYERS = {
    "allocated.shp": [*_BASE_FIELDS, "CNT_ALLOC"],
    "legacy.shp": _BASE_FIELDS,
    "groups.shp": ["GEOID", "POP_TOT", "MINOR_CNT"],
}


@pytest.fixture()
def mod(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    """Import the script against a stand-in ``arcpy`` without leaking either module."""
    stub = types.ModuleType("arcpy")
    stub.ListFields = lambda dataset: [  # type: ignore[attr-defined]
        types.SimpleNamespace(name=name) for name in _LAYERS[dataset]
    ]
    stub.Exists = lambda path: True  # type: ignore[attr-defined]
    stub.ExecuteError = type("ExecuteError", (Exception,), {})  # type: ignore[attr-defined]
    stub.env = types.SimpleNamespace()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "arcpy", stub)
    sys.modules.pop(MODULE, None)
    yield importlib.import_module(MODULE)
    sys.modules.pop(MODULE, None)


def test_allocated_layer_uses_block_counts(mod: types.ModuleType) -> None:
    # Block-allocated counts are area-weighted directly, matching the GeoPandas
    # pipeline's count allocation.
    schema = mod.detect_demog_schema("allocated.shp")
    assert schema.counts_allocated
    assert schema.strategies["loinc_hh"] == ("count", "HH_LOWINC")
    assert schema.strategies["minor_pop"] == ("count", "MINOR_CNT")


def test_legacy_layer_falls_back_to_rate_times_total(
    mod: types.ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    # This older join repeats whole-tract counts on each block, so the
    # counts must not be area-weighted; the tract rate x block total is used instead.
    with caplog.at_level(logging.WARNING):
        schema = mod.detect_demog_schema("legacy.shp")
        mod.detect_demog_schema("legacy.shp")
    assert not schema.counts_allocated
    assert schema.strategies["loinc_hh"] == ("derived", ("PCT_LOWINC", "HH_TOT"))
    assert schema.strategies["all_jobs"] == ("count", "EMP_TOT")  # no rate: count
    assert caplog.text.count("Older block joins") == 1
    assert "PCT_LOWINC x HH_TOT in place of HH_LOWINC" in caplog.text
    assert "PCT_MINOR x POP_TOT in place of MINOR_CNT" in caplog.text


def test_direct_counts_do_not_claim_a_rate_fallback(
    mod: types.ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        schema = mod.detect_demog_schema("groups.shp")
        mod.detect_demog_schema("groups.shp")
    assert not schema.counts_allocated
    assert schema.strategies == {
        "minor_pop": ("count", "MINOR_CNT"),
        "total_pop": ("count", "POP_TOT"),
    }
    assert caplog.text.count("direct counts from MINOR_CNT, POP_TOT") == 1
    assert "PCT_" not in caplog.text
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


# ---------------------------------------------------------------------------
# Service-day selection
# ---------------------------------------------------------------------------

# Route 101 runs on weekday service "4" and Saturday service "5"; route 202 only on "5".
_FEED = {
    "routes.txt": "route_id,route_short_name\nR1,101\nR2,202\n",
    "trips.txt": "route_id,service_id,trip_id\nR1,4,T1\nR1,5,T2\nR2,5,T3\n",
    "stop_times.txt": "trip_id,stop_id,stop_sequence\nT1,S1,1\nT1,S2,2\nT2,S3,1\nT3,S4,1\n",
    "stops.txt": (
        "stop_id,stop_name,stop_lat,stop_lon\n"
        "S1,A,38.90,-77.03\nS2,B,38.91,-77.03\nS3,C,38.92,-77.03\nS4,D,38.93,-77.03\n"
    ),
    "calendar.txt": (
        "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\n"
        "4,1,1,1,1,1,0,0,20260101,20261231\n"
        "5,0,0,0,0,0,1,0,20260101,20261231\n"
    ),
}


@pytest.fixture()
def feed(tmp_path: Path) -> Path:
    for name, content in _FEED.items():
        (tmp_path / name).write_text(content)
    return tmp_path


def _stop_ids(
    mod: types.ModuleType, feed: Path, routes: list[str], service_ids: list[str]
) -> list[str]:
    gtfs = mod.load_gtfs_data(
        str(feed), files=("stops.txt", "routes.txt", "trips.txt", "stop_times.txt")
    )
    stops = mod._filter_gtfs_stops_by_route_short_name(gtfs, routes, service_ids)
    return sorted(stops["stop_id"])


def test_stop_filter_uses_service_day(mod: types.ModuleType, feed: Path) -> None:
    assert _stop_ids(mod, feed, ["101"], ["4"]) == ["S1", "S2"]
    assert _stop_ids(mod, feed, ["101"], ["5"]) == ["S3"]
    assert _stop_ids(mod, feed, [], ["5"]) == ["S3", "S4"]  # every route, Saturday
    assert _stop_ids(mod, feed, ["101"], []) == ["S1", "S2", "S3"]  # every day
    with pytest.raises(mod.RoutesNotInServiceError, match=r"\['202'\].*\['4'\]"):
        _stop_ids(mod, feed, ["202"], ["4"])


def test_check_service_selection_logs_calendar_and_default(
    mod: types.ModuleType, feed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        mod._check_service_selection(str(feed), ["4"])
    assert "calendar.txt (2 service_id row(s))" in caplog.text
    assert "still the default ['4']" in caplog.text

    caplog.clear()
    (feed / "calendar.txt").unlink()  # calendar_dates.txt-only feeds have none
    with caplog.at_level(logging.INFO):
        mod._check_service_selection(str(feed), ["5"])
    assert "calendar.txt is absent or empty" in caplog.text
    assert "still the default" not in caplog.text


def test_check_service_selection_rejects_missing_id(mod: types.ModuleType, feed: Path) -> None:
    with pytest.raises(mod.ServiceSelectionError, match=r"4 \(1 trips\), 5 \(2 trips\)"):
        mod._check_service_selection(str(feed), ["9"])


def _configure_main(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    feed: Path,
    routes: list[str],
    service_ids: list[str],
) -> None:
    monkeypatch.setattr(mod, "GTFS_PATH", str(feed))
    monkeypatch.setattr(mod, "GTFS_ROUTE_SHORT_NAMES", routes)
    monkeypatch.setattr(mod, "SERVICE_IDS_TO_INCLUDE", service_ids)


def test_main_exits_2_when_service_id_missing(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    feed: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure_main(mod, monkeypatch, feed, ["101"], ["9"])
    with caplog.at_level(logging.INFO):
        assert mod.main() == 2
    assert "calendar.txt (2 service_id row(s))" in caplog.text
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is None  # reported without a traceback


def test_main_exits_2_when_no_selected_route_runs_that_day(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    _configure_main(mod, monkeypatch, feed, ["202"], ["4"])
    assert mod.main() == 2


def test_run_by_route_skips_route_without_service(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    feed: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    built: list[list[str]] = []

    def fake_points_layer(stops_df: pd.DataFrame, layer_name: str = "") -> str:
        built.append(sorted(stops_df["stop_id"]))
        return layer_name

    monkeypatch.setattr(mod, "_points_layer_from_stops_df", fake_points_layer)
    monkeypatch.setattr(mod, "_process_service_area_from_stops_layer", lambda **kwargs: ({}, None))
    monkeypatch.setattr(mod, "resolved_clipped_fields", lambda fc: [])
    monkeypatch.setattr(mod, "BY_ROUTE_WRITE_CSV", False)

    with caplog.at_level(logging.WARNING):
        result = mod._run_by_route(str(feed), ["101", "202"], ["4"], demographics_fc="work")
    assert list(result["route_short_name"]) == ["101"]
    assert built == [["S1", "S2"]]
    assert "Skipping route 202" in caplog.text


def test_routes_to_run_defaults_to_every_named_route(
    mod: types.ModuleType, feed: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (feed / "routes.txt").write_text("route_id,route_short_name\nR2,202\nR1,101\nR3,\n")
    with caplog.at_level(logging.WARNING):
        assert mod._routes_to_run(str(feed), []) == ["101", "202"]
        assert mod._routes_to_run(str(feed), None) == ["101", "202"]
    assert "1 route(s) with no route_short_name" in caplog.text
    assert mod._routes_to_run(str(feed), ["202"]) == ["202"]

    (feed / "routes.txt").write_text("route_id,route_short_name\nR1,\n")
    with pytest.raises(ValueError, match="needs route_short_name"):
        mod._routes_to_run(str(feed), [])


def test_route_without_any_trips_is_skippable(mod: types.ModuleType, feed: Path) -> None:
    (feed / "routes.txt").write_text("route_id,route_short_name\nR1,101\nR9,909\n")
    with pytest.raises(mod.RoutesNotInServiceError, match="909"):
        _stop_ids(mod, feed, ["909"], [])


def test_main_runs_every_route_when_none_are_listed(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    log_path = _configure_full_run(mod, monkeypatch, feed)
    monkeypatch.setattr(mod, "GTFS_ROUTE_SHORT_NAMES", [])
    ran: list[list[str]] = []

    def fake_run(
        folder: str, routes: list[str], service_ids: list[str], **kwargs: object
    ) -> pd.DataFrame:
        ran.append(routes)
        return pd.DataFrame({"route_short_name": ["101"], "total_pop": [5]})

    monkeypatch.setattr(mod, "_run_by_route", fake_run)
    assert mod.main() == 0
    assert ran == [["101", "202"]]
    runlog = log_path.read_text(encoding="utf-8")
    assert re.search(r"^Routes:\s+all$", runlog, re.M)
    assert re.search(r"^Routes with results:\s+1 of 2$", runlog, re.M)
    assert re.search(r"^Routes skipped:\s+202$", runlog, re.M)


# ---------------------------------------------------------------------------
# Projected buffer location
# ---------------------------------------------------------------------------


def _stub_clip(mod: types.ModuleType, buffers_wkid: int = 4326) -> list[tuple[str, str]]:
    """Stand in for the geoprocessing the clip runs; return the calls it makes."""
    calls: list[tuple[str, str]] = []
    wkids = {"buffers": buffers_wkid, "demog.shp": 2248}
    arcpy = mod.arcpy
    arcpy.Describe = lambda path: types.SimpleNamespace(
        spatialReference=types.SimpleNamespace(factoryCode=wkids.get(path, 0), name="")
    )
    arcpy.CreateUniqueName = lambda base, folder: os.path.join(folder, base)
    arcpy.ListTransformations = lambda in_sr, out_sr: []
    arcpy.ExecuteError = type("ExecuteError", (Exception,), {})
    arcpy.management = types.SimpleNamespace(
        Project=lambda in_fc, out_fc, sr, transform: calls.append(("Project", out_fc)),
        AddSpatialIndex=lambda fc: None,
        Delete=lambda path: calls.append(("Delete", path)),
        GetCount=lambda path: types.SimpleNamespace(getOutput=lambda i: "1"),
    )
    arcpy.analysis = types.SimpleNamespace(
        PairwiseClip=lambda in_fc, clip_fc, out_fc: calls.append(("Clip", clip_fc)),
    )
    # The post-clip geometry check has its own tests below.
    mod.check_geometry = lambda fc, **kwargs: None
    return calls


def test_projected_buffers_go_to_scratch_and_are_deleted(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _stub_clip(mod)
    scratch = tmp_path / "scratch"
    mod.arcpy.env.scratchFolder = str(scratch)
    monkeypatch.chdir(tmp_path)

    mod.clip_demographics_to_buffers("demog.shp", "buffers", r"in_memory\clip")
    projected = str(scratch / "proj_buffers_for_clip.shp")
    assert calls == [("Project", projected), ("Clip", projected), ("Delete", projected)]
    assert [p.name for p in tmp_path.iterdir()] == ["scratch"]  # nothing under the cwd


def test_projected_buffers_kept_in_configured_dir(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _stub_clip(mod)
    keep = tmp_path / "keep"
    monkeypatch.setattr(mod, "PROJECTED_BUFFERS_DIR", str(keep))

    mod.clip_demographics_to_buffers("demog.shp", "buffers", r"in_memory\clip")
    projected = str(keep / "proj_buffers_for_clip.shp")
    assert calls == [("Project", projected), ("Clip", projected)]
    assert keep.is_dir()


def test_scratch_copy_deleted_when_clip_fails(mod: types.ModuleType, tmp_path: Path) -> None:
    calls = _stub_clip(mod)
    mod.arcpy.env.scratchFolder = str(tmp_path)

    def fail(*args: object) -> None:
        raise RuntimeError("clip failed")

    mod.arcpy.analysis.PairwiseClip = fail
    with pytest.raises(RuntimeError, match="clip failed"):
        mod.clip_demographics_to_buffers("demog.shp", "buffers", r"in_memory\clip")
    assert calls[-1] == ("Delete", str(tmp_path / "proj_buffers_for_clip.shp"))


def test_buffers_already_in_demographics_sr_are_not_copied_or_deleted(
    mod: types.ModuleType,
) -> None:
    calls = _stub_clip(mod, buffers_wkid=2248)
    mod.clip_demographics_to_buffers("demog.shp", "buffers", r"in_memory\clip")
    assert calls == [("Clip", "buffers")]


# ---------------------------------------------------------------------------
# Validation logic (stand-in cursors; native behaviour is covered by
# test_gtfs_service_demographics_arcpy_native.py, which needs ArcGIS Pro)
# ---------------------------------------------------------------------------


class _Geom:
    """Stand-in geometry: a perimeter, an area, and the stops it contains."""

    def __init__(self, perimeter_m: float = 0.0, area: float = 1.0, holds: tuple = ()) -> None:
        self.perimeter_m = perimeter_m
        self.area = area
        self.holds = set(holds)

    def getLength(self, method: str, units: str) -> float:  # noqa: N802 - ArcPy's name
        return self.perimeter_m

    def contains(self, other: object) -> bool:
        return other in self.holds


def _fake_cursors(mod: types.ModuleType, tables: dict[str, list[dict[str, object]]]) -> None:
    """Serve arcpy.da cursors from ``{dataset: [row dicts]}``; updates write back."""

    class _Search:
        def __init__(self, fc: str, fields: list[str]) -> None:
            self.rows, self.fields = tables[fc], list(fields)

        def __enter__(self) -> "_Search":
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def __iter__(self) -> Iterator[list[object]]:
            for row in self.rows:
                self.current = row
                yield [row.get(f) for f in self.fields]

    class _Update(_Search):
        def updateRow(self, values: list[object]) -> None:  # noqa: N802 - ArcPy's name
            self.current.update(zip(self.fields, values))

    mod.arcpy.da = types.SimpleNamespace(SearchCursor=_Search, UpdateCursor=_Update)


def test_parse_count_flags_values_that_are_not_counts(mod: types.ModuleType) -> None:
    assert mod._parse_count(12) == (12.0, None)
    assert mod._parse_count("7") == (7.0, None)
    assert mod._parse_count(None) == (None, "missing or blank")
    assert mod._parse_count("  ") == (None, "missing or blank")
    assert mod._parse_count("bad") == (None, "non-numeric")
    assert mod._parse_count(float("inf")) == (None, "non-finite")
    assert mod._parse_count(-1) == (None, "negative")


def test_fraction_slack_scales_with_clip_snapping(mod: types.ModuleType) -> None:
    acre = mod.SQ_METERS_PER_ACRE
    assert mod._fraction_slack(1.0, 0.0, 0.001) == mod.AREA_FRACTION_TOLERANCE
    # A 1-acre square (~254.5 m around) snapped by 1 mm may grow ~0.25 m².
    assert mod._fraction_slack(1.0, 254.5, 0.001) == pytest.approx(254.5 * 0.001 / acre)


def _area_fixture(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]]
) -> None:
    monkeypatch.setattr(mod, "safe_add_field", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "calc_field", lambda *args: None)  # area_ac_cl preset in rows
    monkeypatch.setattr(mod, "_xy_tolerance_m", lambda fc: (0.001, True))
    _fake_cursors(mod, {"clip": rows})


def test_area_percentage_divides_by_original_and_clamps_only_noise(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[dict[str, object]] = [
        {"OID@": 1, "area_ac_og": 2.0, "area_ac_cl": 1.0, "SHAPE@": _Geom()},
        {"OID@": 2, "area_ac_og": 1.0, "area_ac_cl": 1.0 + 1e-9, "SHAPE@": _Geom()},
    ]
    _area_fixture(mod, monkeypatch, rows)
    mod.add_clipped_area_and_percentage("clip")
    assert [r["area_perc"] for r in rows] == [0.5, 1.0]


@pytest.mark.parametrize(
    ("original", "clipped", "message"),
    [
        (None, 1.0, "missing or blank original area"),
        (0.0, 1.0, "zero original area"),
        (float("nan"), 1.0, "non-finite original area"),
        (0.5, 1.0, r"outside \[0, 1\]"),  # stale half-size area: once silently doubled
    ],
)
def test_area_percentage_rejects_unusable_denominators(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    original: object,
    clipped: float,
    message: str,
) -> None:
    rows: list[dict[str, object]] = [
        {"OID@": 1, "area_ac_og": original, "area_ac_cl": clipped, "SHAPE@": _Geom(4.0)}
    ]
    _area_fixture(mod, monkeypatch, rows)
    with pytest.raises(mod.AllocationInputError, match=message):
        mod.add_clipped_area_and_percentage("clip")
    assert "area_perc" not in rows[0]  # nothing written


def _synthetic_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "OID@": 1,
        "area_perc": 0.5,
        "POP_TOT": 100,
        "HH_TOT": 40,
        "HH_LOWINC": 10,
        "MINOR_CNT": 30,
        "PCT_LOWINC": 25,
        "PCT_MINOR": 30,
        "EMP_LO": 4,
        "EMP_TOT": 20,
        "CNT_ALLOC": 1,
    }
    row.update(overrides)
    return row


def test_synthetic_fields_allocate_validated_counts(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "safe_add_field", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "field_exists", lambda fc, name: True)  # area_perc
    rows = [_synthetic_row()]
    _fake_cursors(mod, {"allocated.shp": rows})
    mod.add_synthetic_fields("allocated.shp", demographics_fc_for_schema="allocated.shp")
    assert rows[0]["total_pop"] == 50.0
    assert rows[0]["minor_pop"] == 15.0


@pytest.mark.parametrize(
    ("value", "kind"),
    [(None, "missing or blank"), ("bad", "non-numeric"), (-3, "negative")],
)
def test_synthetic_fields_reject_unusable_required_counts(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, value: object, kind: str
) -> None:
    monkeypatch.setattr(mod, "safe_add_field", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "field_exists", lambda fc, name: True)  # area_perc
    rows = [_synthetic_row(POP_TOT=value)]
    _fake_cursors(mod, {"allocated.shp": rows})
    with pytest.raises(mod.AllocationInputError, match=f"{kind} 'POP_TOT'"):
        mod.add_synthetic_fields("allocated.shp", demographics_fc_for_schema="allocated.shp")
    assert "total_pop" not in rows[0]  # nothing written


def test_synthetic_fields_reject_rates_above_100(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "safe_add_field", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "field_exists", lambda fc, name: True)  # area_perc
    rows = [_synthetic_row(PCT_MINOR=150)]
    _fake_cursors(mod, {"legacy.shp": rows})
    with pytest.raises(mod.AllocationInputError, match="above 100% 'PCT_MINOR'"):
        mod.add_synthetic_fields("legacy.shp", demographics_fc_for_schema="legacy.shp")


def test_pipeline_refuses_a_layer_that_was_not_prepared(mod: types.ModuleType) -> None:
    with pytest.raises(ValueError, match="not a prepared working copy"):
        mod._process_service_area_from_stops_layer(
            stops_layer="stops",
            run_tag="t",
            export_final=False,
            final_export_target="out",
            demographics_fc="demog.shp",
        )


def test_prepare_working_demographics_never_writes_to_the_source(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, ...]] = []
    work = os.path.join(str(tmp_path), "demog_work_t")
    monkeypatch.setattr(mod, "_scratch_gdb", lambda: str(tmp_path))
    monkeypatch.setattr(mod, "field_exists", lambda fc, name: True)  # stale area_ac_og
    monkeypatch.setattr(mod, "check_geometry", lambda fc, **kw: calls.append(("check", fc)))
    monkeypatch.setattr(mod, "add_original_area_acres", lambda fc: calls.append(("area", fc)))
    monkeypatch.setattr(
        mod, "_copy_demographics", lambda src, tag: calls.append(("copy", src, work)) or work
    )
    _fake_cursors(mod, {work: [{"OID@": 1, "area_ac_og": 2.5}]})

    with caplog.at_level(logging.WARNING):
        result = mod.prepare_working_demographics("demog.shp", run_tag="t")
    assert result == work
    assert calls == [("copy", "demog.shp", work), ("check", work), ("area", work)]
    assert "already carries 'area_ac_og'" in caplog.text
    assert work in mod._PREPARED_WORKING_FCS


def test_prepare_working_demographics_rejects_polygons_without_area(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work = os.path.join(str(tmp_path), "demog_work_t")
    monkeypatch.setattr(mod, "_scratch_gdb", lambda: str(tmp_path))
    monkeypatch.setattr(mod, "field_exists", lambda fc, name: False)
    monkeypatch.setattr(mod, "check_geometry", lambda fc, **kw: None)
    monkeypatch.setattr(mod, "add_original_area_acres", lambda fc: None)
    monkeypatch.setattr(mod, "_copy_demographics", lambda src, tag: work)
    _fake_cursors(mod, {work: [{"OID@": 1, "area_ac_og": 0.0}, {"OID@": 2, "area_ac_og": None}]})
    with pytest.raises(mod.AllocationInputError, match="1 zero area.*1 missing or blank area"):
        mod.prepare_working_demographics("demog.shp", run_tag="t")
    assert work not in mod._PREPARED_WORKING_FCS


def test_check_buffers_contain_stops_rejects_misplaced_buffers(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "_count", lambda fc: 2)
    monkeypatch.setattr(mod, "check_geometry", lambda fc, **kw: None)
    monkeypatch.setattr(mod, "_resolve_field", lambda fc, name: "ORIG_FID")
    stops = {"OID@": 1, "SHAPE@": "p1"}, {"OID@": 2, "SHAPE@": "p2"}
    good = [{"ORIG_FID": 1, "SHAPE@": _Geom(holds=("p1",))}]
    _fake_cursors(
        mod,
        {
            "stops": list(stops),
            "ok": [*good, {"ORIG_FID": 2, "SHAPE@": _Geom(holds=("p2",))}],
            "bad": [*good, {"ORIG_FID": 2, "SHAPE@": _Geom(holds=("p1",))}],
        },
    )
    mod.check_buffers_contain_stops("stops", "ok", what="t")
    with pytest.raises(mod.ServiceAreaGeometryError, match="do not contain the stop"):
        mod.check_buffers_contain_stops("stops", "bad", what="t")


def test_check_buffers_contain_stops_rejects_dropped_buffers(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "_count", lambda fc: {"stops": 3, "buffers": 2}[fc])
    with pytest.raises(mod.ServiceAreaGeometryError, match="3 stop.*2 buffer"):
        mod.check_buffers_contain_stops("stops", "buffers", what="t")


class _Strip:
    """A one-metre-wide rectangle, split into intervals by successive differences."""

    def __init__(self, *parts: tuple[float, float]) -> None:
        self.parts = parts
        self.pointCount = 4 * len(parts)
        self.hasCurves = False

    @property
    def extent(self) -> types.SimpleNamespace:
        return types.SimpleNamespace(XMin=self.parts[0][0], YMin=0, XMax=self.parts[-1][1], YMax=1)

    def getArea(self, method: str, units: str) -> float:  # noqa: N802
        assert method == "PLANAR" and units == "SQUAREMETERS"
        return sum(right - left for left, right in self.parts)

    def getLength(self, method: str, units: str) -> float:  # noqa: N802
        assert method == "PLANAR" and units == "METERS"
        return sum(2 * (right - left + 1) for left, right in self.parts)

    def difference(self, other: _Strip) -> _Strip:
        parts = list(self.parts)
        for a, b in other.parts:
            remaining = []
            for left, right in parts:
                if a > left:
                    remaining.append((left, min(right, a)))
                if b < right:
                    remaining.append((max(left, b), right))
            parts = remaining
        return _Strip(*parts)


@pytest.mark.parametrize(
    ("gap", "status"), [(None, ""), (0, "COVERED"), (0.00001, "WITHIN_TOLERANCE"), (0.1, "LOSS")]
)
def test_check_dissolve_preserves_coverage(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    gap: float | None,
    status: str,
) -> None:
    selections: list[tuple[str, bool]] = []
    deleted = []
    monkeypatch.setattr(mod, "_count", lambda fc: 5)
    monkeypatch.setattr(mod, "check_geometry", lambda fc, **kw: None)
    monkeypatch.setattr(mod, "_resolve_field", lambda fc, name: name)
    monkeypatch.setattr(mod, "_xy_tolerance_m", lambda fc: (0.001, True))
    monkeypatch.setattr(mod, "FINAL_EXPORT_TARGET", str(tmp_path))
    mod.arcpy.management = types.SimpleNamespace(
        MakeFeatureLayer=lambda fc, name: name,
        SelectLayerByLocation=lambda lyr, rel, sel, invert_spatial_relationship: selections.append(
            (rel, invert_spatial_relationship)
        ),
        GetCount=lambda lyr: types.SimpleNamespace(getOutput=lambda i: "0" if gap is None else "1"),
        Delete=deleted.append,
    )
    _fake_cursors(
        mod,
        {
            "buffers_dissolve_check": [
                {"OID@": 17, "SHAPE@": _Strip((0, 10)), "stop_id": "0017", "ORIG_FID": 7}
            ],
            "dissolved": [{"SHAPE@": _Strip((0, 5))}, {"SHAPE@": _Strip((5 + (gap or 0), 10))}],
        },
    )
    if status == "LOSS":
        with pytest.raises(mod.ServiceAreaGeometryError, match="lost coverage: 1 of 5"):
            mod.check_dissolve_preserves_coverage("buffers", "dissolved", what="t")
    else:
        mod.check_dissolve_preserves_coverage("buffers", "dissolved", what="t")
    assert selections == [("WITHIN", True)]
    assert deleted == ["buffers_dissolve_check"]
    path = tmp_path / "t_dissolve_standard.csv"
    if gap is None:
        assert not path.exists()
        return
    with path.open(encoding="utf-8-sig", newline="") as handle:
        (row,) = csv.DictReader(handle)
    assert row["stop_id"] == "0017"
    assert row["status"] == status
    assert float(row["uncovered_m2"]) == pytest.approx(gap)
    assert float(row["limit_m2"]) == pytest.approx(0.0001)


def test_dissolve_tolerance_is_bounded_and_invalid_geometry_fails(mod: types.ModuleType) -> None:
    area, missing, limit = mod._remaining_area(
        _Strip((0, 10)), [_Strip((0, 8))], "PLANAR", 0.000001
    )
    assert area == 10 and missing == 2 and limit == pytest.approx(0.000022)
    with pytest.raises(mod.ServiceAreaGeometryError, match="Empty input"):
        mod._remaining_area(_Strip(), [], "PLANAR", 0.001)


def test_projected_audit_reuses_clips_and_flushes_progress(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Cross the cell edge at x=0. Each candidate needs the whole buffer checked.
    footprint = _Strip((-200, 200))
    extents = []

    def clip(bounds: tuple[float, float, float, float]) -> _Strip:
        left, bottom, right, top = bounds
        assert bottom < 0 and top > 1
        extents.append(bounds)
        return _Strip((left, right))

    monkeypatch.setattr(footprint, "clip", clip, raising=False)
    mod.arcpy.Extent = lambda *args: args
    monkeypatch.setattr(mod, "_xy_tolerance_m", lambda fc: (0.001, True))
    monkeypatch.setattr(mod, "_resolve_field", lambda fc, key: key)
    monkeypatch.setattr(mod, "FINAL_EXPORT_TARGET", str(tmp_path))
    path = tmp_path / "test_dissolve_standard.csv"
    rows = [
        {"OID@": i, "SHAPE@": _Strip((-4, 6) if i % 2 else (-6, 4)), "stop_id": f"{i:04d}"}
        for i in range(1, 52)
    ]
    _fake_cursors(mod, {"selected": rows, "network": [{"SHAPE@": footprint}]})
    original = mod._remaining_area
    # A slow first buffer should trigger progress before the first batch.
    clock = iter([0.0] + [61.0] * len(rows))
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))

    def measure(*args: object) -> tuple[float, float, float]:
        if args[0] is rows[-1]["SHAPE@"]:
            with path.open(encoding="utf-8-sig", newline="") as handle:
                assert len(list(csv.DictReader(handle))) == 50
        return original(*args)

    monkeypatch.setattr(mod, "_remaining_area", measure)
    with caplog.at_level(logging.INFO):
        mod._audit_remainders("selected", "buffers", "network", len(rows), "test", "standard")
    assert len(extents) == 2
    assert "checked 1/51 flagged buffers" in caplog.text
    assert "test (standard): checked 50/51 flagged buffers, 50 local" in caplog.text
    assert "checked 51/51 flagged buffers, 51 local" in caplog.text
    with path.open(encoding="utf-8-sig", newline="") as handle:
        audit = list(csv.DictReader(handle))
    assert [row["stop_id"] for row in audit] == [row["stop_id"] for row in rows]
    assert all(row["status"] == "COVERED" for row in audit)


@pytest.mark.parametrize(
    "mode", ["gap", "added", "dropped", "sliver", "empty", "error", "linearized"]
)
def test_local_clip_cannot_hide_or_invent_a_loss(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    # The full footprint has one real gap. The clip might fill it, create a
    # second one, lose curves or fail altogether.
    footprint = _Strip((0, 5), (6, 20))
    footprint.hasCurves = mode == "linearized"
    calls = []

    def clip(bounds: object) -> _Strip:
        calls.append(bounds)
        if mode == "error":
            raise RuntimeError("cannot clip")
        if mode == "empty":
            return _Strip()
        if mode == "added":
            return _Strip((0, 20))
        if mode == "dropped":
            return _Strip((0, 5), (6, 18))
        if mode == "sliver":
            return _Strip((0, 5), (6, 19.99999))
        return _Strip(*footprint.parts)

    monkeypatch.setattr(footprint, "clip", clip, raising=False)
    mod.arcpy.Extent = lambda *args: args
    monkeypatch.setattr(mod, "_xy_tolerance_m", lambda fc: (0.001, True))
    monkeypatch.setattr(mod, "_resolve_field", lambda fc, key: None)
    monkeypatch.setattr(mod, "_count", lambda fc: 50)
    monkeypatch.setattr(mod, "FINAL_EXPORT_TARGET", str(tmp_path))
    rows = [{"OID@": i, "SHAPE@": _Strip((0, 10) if i == 0 else (10, 20))} for i in range(50)]
    _fake_cursors(mod, {"selected": rows, "network": [{"SHAPE@": footprint}]})
    with pytest.raises(mod.DissolveCoverageLoss, match="1 of 50"):
        mod._audit_remainders("selected", "buffers", "network", 50, "test", "pairwise")
    assert len(calls) == 1
    with (tmp_path / "test_dissolve_pairwise.csv").open(encoding="utf-8-sig") as handle:
        audit = list(csv.DictReader(handle))
    assert float(audit[0]["uncovered_m2"]) == 1
    assert [row["status"] for row in audit] == ["LOSS"] + ["COVERED"] * 49


@pytest.mark.parametrize(
    ("projected", "parts", "candidates", "lookups"),
    [(False, 1, 51, 0), (True, 2, 51, 0), (True, 1, 49, 0), (True, 1, 51, 50)],
)
def test_full_audit_for_ineligible_or_unhelpful_clips(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    projected: bool,
    parts: int,
    candidates: int,
    lookups: int,
) -> None:
    calls = []
    monkeypatch.setattr(mod, "_local_footprint", lambda footprint: calls.append)
    monkeypatch.setattr(mod, "_xy_tolerance_m", lambda fc: (0.001, projected))
    monkeypatch.setattr(mod, "_resolve_field", lambda fc, key: None)
    monkeypatch.setattr(mod, "FINAL_EXPORT_TARGET", str(tmp_path))
    methods = []

    def measure(shape: object, pieces: list[object], method: str, tol: float) -> tuple:
        assert len(pieces) == parts
        methods.append(method)
        return 10, 0, 0.0001

    monkeypatch.setattr(mod, "_remaining_area", measure)
    rows = [{"OID@": i, "SHAPE@": _Strip((0, 10))} for i in range(candidates)]
    _fake_cursors(mod, {"selected": rows, "network": rows[:parts]})
    mod._audit_remainders("selected", "buffers", "network", candidates, "test", "standard")
    assert methods == ["PLANAR" if projected else "GEODESIC"] * candidates
    assert len(calls) == lookups


@pytest.mark.parametrize("outcome", ["pass", "loss", "invalid"])
def test_pairwise_retry_always_rechecks_original_buffers(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    attempts = []

    def check(src: str, result: str, *, what: str, attempt: str = "standard") -> None:
        assert src == "original" and result == "output"
        attempts.append(attempt)
        if outcome == "invalid":
            raise mod.ServiceAreaGeometryError("invalid geometry")
        if attempt == "standard" or outcome == "loss":
            raise mod.DissolveCoverageLoss("lost coverage")

    monkeypatch.setattr(mod, "check_dissolve_preserves_coverage", check)
    mod.arcpy.management = types.SimpleNamespace(Dissolve=lambda src, path, **opts: path)
    mod.arcpy.analysis = types.SimpleNamespace(PairwiseDissolve=lambda src, path: path)
    mod.arcpy.env = types.SimpleNamespace(overwriteOutput=True, maintainCurveSegments=False)
    mod.arcpy.EnvManager = lambda **opts: nullcontext()
    if outcome == "pass":
        assert mod.dissolve_buffers("original", "output") == "output"
    else:
        with pytest.raises(
            mod.ServiceAreaGeometryError,
            match="invalid geometry" if outcome == "invalid" else "lost coverage",
        ):
            mod.dissolve_buffers("original", "output")
    assert attempts == (["standard"] if outcome == "invalid" else ["standard", "pairwise"])


def test_check_geometry_reports_problems_by_type(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tables: dict[str, list[dict[str, object]]] = {}
    monkeypatch.setattr(mod, "_scratch_gdb", lambda: str(tmp_path))
    mod.arcpy.CreateUniqueName = lambda base, folder: os.path.join(folder, base)
    mod.arcpy.Exists = lambda path: path in tables

    def check(fc: str, out_table: str, method: str) -> None:
        assert method == "OGC"
        tables[out_table] = (
            [{"PROBLEM": "Self intersections", "FEATURE_ID": i} for i in (3, 9)]
            if fc == "bad"
            else []
        )

    mod.arcpy.management = types.SimpleNamespace(
        CheckGeometry=check, Delete=lambda path: tables.pop(path)
    )
    _fake_cursors(mod, tables)
    mod.check_geometry("good", what="t")
    with pytest.raises(mod.ServiceAreaGeometryError, match="2 self intersections"):
        mod.check_geometry("bad", what="t")
    assert tables == {}  # the problem table is cleaned up


# ---------------------------------------------------------------------------
# Run log
# ---------------------------------------------------------------------------


def test_sidecar_folder_is_the_export_folder_or_the_gdb_parent(mod: types.ModuleType) -> None:
    assert mod._sidecar_folder(os.path.join("out", "results.gdb")) == "out"
    assert mod._sidecar_folder(os.path.join("out", "shp")) == os.path.join("out", "shp")


def test_input_fingerprints_list_geodatabase_layers_without_a_digest(
    mod: types.ModuleType, tmp_path: Path
) -> None:
    stops = tmp_path / "stops.shp"
    stops.write_bytes(b"shp")
    gdb_fc = str(tmp_path / "census.gdb" / "blocks")
    assert mod.input_fingerprints("shapefile", str(stops), "", gdb_fc) == [
        f"Stops .shp: {stops}",
        f"  sha256: {hashlib.sha256(b'shp').hexdigest()}",
        f"Demographics: {gdb_fc}",
        "  sha256: not computed (geodatabase feature class)",
    ]
    zipped = mod.input_fingerprints("gtfs", "", str(tmp_path / "feed.zip"), gdb_fc)
    assert zipped[:2] == [f"GTFS input: {tmp_path / 'feed.zip'}", "  sha256: unreadable"]


def _configure_full_run(mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, feed: Path) -> Path:
    """Stub the geoprocessing so main() runs to the end; return the run-log path."""
    _configure_main(mod, monkeypatch, feed, ["101", "202"], ["4"])
    monkeypatch.setattr(mod, "DEMOGRAPHICS_FC", "allocated.shp")
    monkeypatch.setattr(mod, "FINAL_EXPORT_TARGET", str(feed / "out" / "results.gdb"))
    monkeypatch.setattr(mod, "RUN_TAG", "weekday")
    monkeypatch.setattr(mod, "make_stops_layer", lambda **kwargs: "stops")
    monkeypatch.setattr(mod, "_coverage_workspace", nullcontext)
    monkeypatch.setattr(mod, "prepare_working_demographics", lambda fc, run_tag: "work")
    # Route 202 has no trips on service_id 4, so per-route output skips it.
    monkeypatch.setattr(
        mod,
        "_run_by_route",
        lambda *args, **kwargs: pd.DataFrame({"route_short_name": ["101"], "total_pop": [5]}),
    )
    monkeypatch.setattr(
        mod.arcpy, "management", types.SimpleNamespace(Delete=lambda path: None), raising=False
    )
    return feed / "out" / "weekday_runlog.txt"


def test_main_writes_runlog_beside_the_by_route_csv(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, feed: Path
) -> None:
    log_path = _configure_full_run(mod, monkeypatch, feed)
    assert mod.main() == 0

    runlog = log_path.read_text(encoding="utf-8")
    assert "CONFIGURATION (verbatim from source)" in runlog
    assert 'OUTPUT_MODE: str = "by_route"' in runlog
    assert re.search(r"^Routes:\s+101, 202$", runlog, re.M)
    assert re.search(r"^Service IDs:\s+4$", runlog, re.M)
    assert re.search(r"^Routes with results:\s+1 of 2$", runlog, re.M)
    assert re.search(r"^Routes skipped:\s+202$", runlog, re.M)
    assert re.search(r"^Output fields:\s+.*\btotal_pop\b", runlog, re.M)
    stops_txt = feed / "stops.txt"
    digest = hashlib.sha256(stops_txt.read_bytes()).hexdigest()
    assert f"GTFS stops.txt: {stops_txt}\n  sha256: {digest}" in runlog


@pytest.mark.parametrize(("required", "exit_code"), [(True, 1), (False, 0)])
def test_main_exit_code_when_the_runlog_cannot_be_written(
    mod: types.ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    feed: Path,
    caplog: pytest.LogCaptureFixture,
    required: bool,
    exit_code: int,
) -> None:
    log_path = _configure_full_run(mod, monkeypatch, feed)
    monkeypatch.setattr(mod, "REQUIRE_RUN_LOG", required)
    log_path.mkdir(parents=True)  # a directory where the log file should go
    with caplog.at_level(logging.ERROR):
        assert mod.main() == exit_code
    assert "Error writing run log" in caplog.text
    assert ("no configuration record" in caplog.text) is required


@pytest.mark.parametrize(
    "failure", ["none", "delayed", "invisible", "partial", "fields", "redirect", "both"]
)
def test_copy_checks_before_accepting_working_layer(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    source = "allocated.shp"
    calls = []
    deleted = []
    attempts = 0

    def fields(path: str) -> list[types.SimpleNamespace]:
        nonlocal attempts
        names = _LAYERS[source]
        if "demog_copy_" in path:
            attempts += 1
            if failure == "invisible" or (failure == "delayed" and attempts == 1):
                raise OSError(f"{path} does not exist")
            if failure == "fields":
                names = [n for n in names if n != "POP_TOT"]
        return [types.SimpleNamespace(name=n) for n in names]

    def result(value: str) -> types.SimpleNamespace:
        return types.SimpleNamespace(getOutput=lambda index: value)

    def copy(src: str, dst: str) -> types.SimpleNamespace:
        assert src == source
        calls.append("copy")
        return result(source if failure == "redirect" else dst)

    def export(src: str, folder: str, name: str) -> types.SimpleNamespace:
        assert src == source
        calls.append("export")
        return result(os.path.join(folder, name))

    def count(path: str) -> types.SimpleNamespace:
        short = failure == "both" or (failure == "partial" and "demog_copy_" in path)
        return result("47567" if short and path != source else "47568")

    monkeypatch.setattr(mod, "_scratch_gdb", lambda: str(tmp_path))
    monkeypatch.setattr(mod.time, "sleep", lambda delay: None)
    mod.arcpy.CreateUniqueName = lambda name, folder: os.path.join(folder, name)
    mod.arcpy.management = types.SimpleNamespace(
        CopyFeatures=copy, GetCount=count, Delete=deleted.append
    )
    mod.arcpy.conversion = types.SimpleNamespace(FeatureClassToFeatureClass=export)
    mod.arcpy.ListFields = fields
    if failure == "both":
        with pytest.raises(mod.AllocationInputError, match="47,567 of 47,568"):
            mod.prepare_working_demographics(source)
        assert len(deleted) == 2
        assert not mod._PREPARED_WORKING_FCS
    else:
        path = mod._copy_demographics(source, "tag")
        assert Path(path).parent == tmp_path
        assert path not in deleted
    assert calls == (["copy"] if failure in ("none", "delayed") else ["copy", "export"])
    assert source not in deleted


def test_workspaces_are_private_and_restored_on_error(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "Temp").mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cache = []
    mod.arcpy.EnvManager = lambda **settings: nullcontext()
    mod.arcpy.management = types.SimpleNamespace(
        CreateFileGDB=lambda folder, name: types.SimpleNamespace(
            getOutput=lambda _: os.path.join(folder, name)
        ),
        ClearWorkspaceCache=cache.append,
    )
    with mod._coverage_workspace() as first:
        assert mod._scratch_gdb() == first
        assert Path(first).parent.is_dir()
        with pytest.raises(RuntimeError, match="failed"):
            with mod._coverage_workspace() as second:
                assert first != second and mod._scratch_gdb() == second
                raise RuntimeError("failed")
        assert mod._scratch_gdb() == first
    assert not Path(first).parent.exists() and not Path(second).parent.exists()
    assert cache == [second, first]
    assert mod._RUN_GDB.get() is None


def test_projection_uses_disk_and_releases_only_its_own_copy(
    mod: types.ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = []
    gdb = str(tmp_path / "private.gdb")
    monkeypatch.setattr(mod, "_scratch_gdb", lambda: gdb)
    monkeypatch.setattr(mod, "PROCESS_CRS_WKID", 2283)
    mod.arcpy.SpatialReference = lambda code: types.SimpleNamespace(factoryCode=code)
    mod.arcpy.Describe = lambda p: types.SimpleNamespace(
        spatialReference=mod.arcpy.SpatialReference(4326 if p == "stops" else 2283)
    )
    mod.arcpy.CreateUniqueName = lambda name, folder: os.path.join(folder, name)
    mod.arcpy.management = types.SimpleNamespace(
        Project=lambda src, out, sr: calls.append(("project", out)),
        Delete=lambda path: calls.append(("delete", path)),
    )
    with pytest.raises(RuntimeError, match="buffer failed"):
        with mod._processing_input("stops", "stops") as path:
            assert os.path.dirname(path) == gdb
            raise RuntimeError("buffer failed")
    with mod._processing_input("buffer", "buffer") as unchanged:
        assert unchanged == "buffer"
    assert calls == [("project", path), ("delete", path)]
