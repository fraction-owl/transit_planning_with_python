from __future__ import annotations

import logging
import shutil
import sys
import types
import zipfile
from pathlib import Path

import pandas as pd
import pytest

import scripts.gtfs_exports.route_stops_exporter as target


def _write_feed(parent: Path, name: str = "feed", zipped: bool = False) -> Path:
    """Write a tiny two-route feed.

    Route 10 (route_id R10, weekday WKD + Saturday SAT) runs A-B-C outbound
    (direction 0) and C-B-A inbound (direction 1); one weekday short-turn runs
    A-B only. Route 20 (route_id R20, weekday only) runs B-D-STN, where STN is
    a station (location_type 1). Route 30 (R30) never runs on weekdays and
    serves only stop D.
    """
    feed_dir = parent / name
    feed_dir.mkdir(parents=True)
    (feed_dir / "routes.txt").write_text(
        "route_id,route_short_name,route_long_name,route_type\n"
        "R10,10,Main Street,3\n"
        "R20,20,Crosstown,3\n"
        "R30,30,Sunday Loop,3\n",
        encoding="utf-8",
    )
    (feed_dir / "trips.txt").write_text(
        "route_id,service_id,trip_id,direction_id\n"
        "R10,WKD,T1,0\n"
        "R10,WKD,T2,0\n"
        "R10,WKD,T3,1\n"
        "R10,SAT,T4,0\n"
        "R20,WKD,T5,0\n"
        "R30,SUN,T6,0\n",
        encoding="utf-8",
    )
    (feed_dir / "stop_times.txt").write_text(
        "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
        "T1,08:00:00,08:00:00,A,1\n"
        "T1,08:05:00,08:05:00,B,2\n"
        "T1,08:10:00,08:10:00,C,3\n"
        "T2,09:00:00,09:00:00,A,1\n"
        "T2,09:05:00,09:05:00,B,2\n"
        "T3,10:00:00,10:00:00,C,1\n"
        "T3,10:05:00,10:05:00,B,2\n"
        "T3,10:10:00,10:10:00,A,3\n"
        "T4,11:00:00,11:00:00,A,1\n"
        "T4,11:05:00,11:05:00,B,2\n"
        "T4,11:10:00,11:10:00,C,3\n"
        "T5,12:00:00,12:00:00,B,1\n"
        "T5,12:05:00,12:05:00,D,2\n"
        "T5,12:10:00,12:10:00,STN,3\n"
        "T6,13:00:00,13:00:00,D,1\n",
        encoding="utf-8",
    )
    (feed_dir / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type\n"
        "A,1001,Alpha St,38.90,-77.03,0\n"
        "B,1002,Bravo Ave,38.91,-77.02,\n"
        "C,1003,Charlie Rd,38.92,-77.01,0\n"
        "D,1004,Delta Blvd,38.93,-77.00,0\n"
        "STN,1005,Echo Station,38.94,-76.99,1\n",
        encoding="utf-8",
    )
    if zipped:
        zip_path = parent / f"{name}.zip"
        with zipfile.ZipFile(zip_path, "w") as archive:
            for member in sorted(feed_dir.iterdir()):
                archive.write(member, arcname=member.name)
        shutil.rmtree(feed_dir)
        return zip_path
    return feed_dir


def test_detail_and_unique_tables_for_one_route(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    out = tmp_path / "out"
    detail, unique = target.run(gtfs_dir=feed, output_dir=out, route_names=["10"])

    # One row per (direction, stop): 3 outbound + 3 inbound.
    assert len(detail) == 6
    assert set(detail["route_id"]) == {"R10"}
    outbound = detail[detail["direction_id"] == "0"]
    assert list(outbound["stop_id"]) == ["A", "B", "C"]
    assert list(outbound["typical_stop_sequence"]) == [1.0, 2.0, 3.0]
    # A and B are served by all three outbound trips; C only by the two full-length ones.
    assert dict(zip(outbound["stop_id"], outbound["n_trips"])) == {"A": 3, "B": 3, "C": 2}
    inbound = detail[detail["direction_id"] == "1"]
    assert list(inbound["stop_id"]) == ["C", "B", "A"]
    assert set(detail.columns) >= {
        "route_short_name",
        "route_long_name",
        "stop_code",
        "stop_name",
        "stop_lat",
        "stop_lon",
    }

    assert list(unique["stop_id"]) == ["A", "B", "C"]  # sorted by stop_name
    by_stop = unique.set_index("stop_id")
    assert by_stop.loc["B", "other_routes"] == "20"
    assert by_stop.loc["A", "other_routes"] == ""
    assert (by_stop["selected_routes"] == "10").all()
    assert (by_stop["n_selected_routes"] == 1).all()

    assert (out / target.DETAIL_FILENAME).exists()
    assert (out / target.UNIQUE_FILENAME).exists()
    assert not (out / target.INVENTORY_FILENAME).exists()
    runlog = out / target.RUN_LOG_FILENAME
    assert runlog.exists()
    text = runlog.read_text(encoding="utf-8")
    assert "# === BEGIN CONFIG ===" in text
    assert "Route names:        10" in text


def test_multiple_routes_platform_filter_and_route_id_names(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    detail, unique = target.run(
        gtfs_dir=feed, output_dir=tmp_path / "out", route_names=["10", "R20"]
    )
    # Station STN is dropped by the platform filter.
    assert "STN" not in set(detail["stop_id"])
    assert set(unique["stop_id"]) == {"A", "B", "C", "D"}
    by_stop = unique.set_index("stop_id")
    assert by_stop.loc["B", "selected_routes"] == "10, 20"
    assert by_stop.loc["B", "n_selected_routes"] == 2
    assert by_stop.loc["B", "other_routes"] == ""
    assert by_stop.loc["D", "other_routes"] == "30"


def test_non_platform_stops_kept_when_filter_off(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    detail, _ = target.run(
        gtfs_dir=feed,
        output_dir=tmp_path / "out",
        route_names=["20"],
        platform_stops_only=False,
    )
    assert list(detail["stop_id"]) == ["B", "D", "STN"]


def test_service_id_filter_limits_trips_and_other_routes(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    detail, unique = target.run(
        gtfs_dir=feed, output_dir=tmp_path / "out", route_names=["20"], service_ids=["WKD"]
    )
    assert set(detail["stop_id"]) == {"B", "D"}
    by_stop = unique.set_index("stop_id")
    # Route 30 only runs on SUN, so it no longer counts as another route at D.
    assert by_stop.loc["D", "other_routes"] == ""
    assert by_stop.loc["B", "other_routes"] == "10"

    with pytest.raises(ValueError, match="SERVICE_IDS"):
        target.run(
            gtfs_dir=feed,
            output_dir=tmp_path / "out2",
            route_names=["10"],
            service_ids=["NOPE"],
        )


def test_routes_file_and_unmatched_names_warning(tmp_path: Path, caplog) -> None:
    feed = _write_feed(tmp_path, zipped=True)
    names_file = tmp_path / "routes.txt"
    names_file.write_text("# my routes\n10  # main street\n\n999\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        detail, _ = target.run(
            gtfs_dir=feed,
            output_dir=tmp_path / "out",
            route_names=[],
            route_names_file=str(names_file),
        )
    assert set(detail["route_id"]) == {"R10"}
    assert "999" in caplog.text


def test_no_matching_route_raises(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    with pytest.raises(ValueError, match="matched"):
        target.run(gtfs_dir=feed, output_dir=tmp_path / "out", route_names=["999"])


def test_identify_target_route_ids_matches_short_name_then_id() -> None:
    routes = pd.DataFrame(
        {
            "route_id": ["R10-WKD", "R10-SAT", "R20"],
            "route_short_name": ["10", "10", "20"],
        }
    )
    matched, unmatched = target.identify_target_route_ids(routes, {"10", "R20", "77"})
    assert matched == {"R10-WKD", "R10-SAT", "R20"}
    assert unmatched == {"77"}


def test_main_returns_2_on_placeholder_paths() -> None:
    assert target.main([]) == 2


def test_main_returns_2_when_no_routes_selected(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    rc = target.main(["--gtfs-path", str(feed), "--output-dir", str(tmp_path / "out")])
    assert rc == 2
    assert not (tmp_path / "out").exists()


def test_main_cli_flags_run_end_to_end(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    out = tmp_path / "out"
    rc = target.main(
        [
            "--gtfs-path",
            str(feed),
            "--output-dir",
            str(out),
            "--routes",
            "10",
            "20",
            "--no-platform-stops-only",
        ]
    )
    assert rc == 0
    unique = pd.read_csv(out / target.UNIQUE_FILENAME, dtype=str)
    assert set(unique["stop_id"]) == {"A", "B", "C", "D", "STN"}


def test_main_returns_1_on_bad_feed(tmp_path: Path) -> None:
    rc = target.main(
        [
            "--gtfs-path",
            str(tmp_path / "missing"),
            "--output-dir",
            str(tmp_path / "out"),
            "--routes",
            "10",
        ]
    )
    assert rc == 1


def test_all_routes_inventory_uses_actual_calls_and_keeps_unserved(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    trips = feed / "trips.txt"
    trips.write_text(
        "route_id,service_id,trip_id,direction_id,trip_headsign\n"
        "R10,WKD,T1,0,10 Center\nR10,WKD,T2,0,10 Center Annex\n"
        "R10,WKD,T3,1,Airport\nR10,SAT,T4,0,10 Center\n"
        "R20,WKD,T5,0,20 East\nR30,SUN,T6,0,Not In Service\n"
    )
    stops = feed / "stops.txt"
    stops.write_text(stops.read_text().replace("1001", "007") + "E,1010,Unused,38.95,-77.01,0\n")
    out = tmp_path / "out"
    args = ["--gtfs-path", str(feed), "--output-dir", str(out), "--all-routes"]
    assert target.main([*args, "--stop-inventory", "all"]) == 0
    data = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str)
    assert data.columns.tolist() == [
        "stop_code",
        "stop_name",
        "Routes and directions",
        "X (longitude)",
        "Y (latitude)",
    ]
    assert data.stop_code.tolist() == ["007", "1002", "1003", "1004", "1010"]
    assert data.iloc[0].tolist() == [
        "007",
        "Alpha St",
        "10 (0) Center | 10 (0) Center Annex | 10 (1) Airport",
        "-77.03",
        "38.90",
    ]
    assert data["Routes and directions"].tolist()[1:] == [
        "10 (0) Center | 10 (0) Center Annex | 10 (1) Airport | 20 (0) East",
        "10 (0) Center | 10 (1) Airport",
        "20 (0) East",
        "No scheduled trips",
    ]
    log = (out / target.RUN_LOG_FILENAME).read_text()
    assert "all routes" in log and "Primary stop key:   stop_code" in log
    assert "Inventory rows:     5" in log
    assert target.main([*args, "--stop-inventory", "served", "--service-ids", "SAT"]) == 0
    data = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str)
    assert data.stop_code.tolist() == ["007", "1002", "1003"]
    assert set(data["Routes and directions"]) == {"10 (0) Center"}


@pytest.mark.parametrize("key, expected", [("stop_code", "0012"), ("stop_id", "E")])
def test_inventory_warns_only_for_platforms_without_any_stop_times(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, key: str, expected: str
) -> None:
    caplog.set_level(logging.WARNING)
    feed = _write_feed(tmp_path)
    with (feed / "stops.txt").open("a", encoding="utf-8") as stops:
        stops.write("E,0012,Event Park,38.95,-77.01,0\nF,1011,Park Station,38.95,-77.01,1\n")
    out = tmp_path / "out"
    # D has trips, but none on route 10 or on Saturday. F is a parent station.
    target.run(
        feed,
        out,
        route_names=["10"],
        service_ids=["SAT"],
        platform_stops_only=False,
        stop_inventory="all",
        primary_stop_key=key,
    )
    inventory = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str).set_index(key)
    assert inventory.loc[expected, "Routes and directions"] == "No scheduled trips"
    assert len(caplog.messages) == 1
    assert caplog.records[0].levelno == logging.WARNING
    warning = caplog.messages[0]
    assert "No scheduled trips in this feed for 1 boarding stop" in warning
    assert f"{key}: {expected} (Event Park)" in warning
    assert f"WARNING: {warning}" in (out / target.RUN_LOG_FILENAME).read_text()
    caplog.clear()
    target.run(feed, out, route_names=["10"], stop_inventory="served")
    assert not caplog.messages
    assert "WARNING:" not in (out / target.RUN_LOG_FILENAME).read_text()


def test_inventory_excludes_non_revenue_and_unselected_routes(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    routes = feed / "routes.txt"
    routes.write_text(routes.read_text().replace("Sunday Loop", "Garage Test"))
    trips = feed / "trips.txt"
    trips.write_text(
        "route_id,service_id,trip_id,trip_headsign\n"
        "R10,WKD,T1,10 West\nR20,WKD,T5,20 East\nR30,SUN,T6,Not In Service\n"
    )
    out = tmp_path / "out"
    target.run(
        feed,
        out,
        route_names=["10", "30"],
        stop_inventory="all",
        primary_stop_key="stop_id",
        platform_stops_only=False,
    )
    data = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str).set_index("stop_id")
    assert data["Routes and directions"].to_dict() == {
        "A": "10 West",
        "B": "10 West",
        "C": "10 West",
        "D": "Test trips only",
        "STN": "No selected service",
    }
    target.run(feed, out, all_routes=True, stop_inventory="served")
    data = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str)
    assert data["Routes and directions"].tolist() == [
        "10 West",
        "10 West | 20 East",
        "10 West",
        "20 East",
    ]


@pytest.mark.parametrize("replacement", ["", "1002"])
def test_inventory_rejects_bad_codes_before_writing(tmp_path: Path, replacement: str) -> None:
    feed = _write_feed(tmp_path)
    stops = feed / "stops.txt"
    stops.write_text(stops.read_text().replace("1001", replacement))
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="stop_code must be populated and unique"):
        target.run(feed, out, all_routes=True, stop_inventory="all")
    assert not out.exists()
    target.run(feed, out, all_routes=True, stop_inventory="all", primary_stop_key="stop_id")
    assert pd.read_csv(out / target.INVENTORY_FILENAME).stop_id.tolist() == ["A", "B", "C", "D"]


def test_inventory_non_revenue_ids_use_full_feed_before_service_filter(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    out = tmp_path / "out"
    # Route 20 is internal. D also has Sunday service on 30, hidden on weekdays.
    # STN has only 20. The original route reports still show all selected trips.
    detail, _ = target.run(
        feed,
        out,
        all_routes=True,
        stop_inventory="all",
        service_ids=["WKD"],
        platform_stops_only=False,
        inventory_non_revenue_ids=["R20"],
    )
    assert "STN" in set(detail.stop_id)
    data = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str).set_index("stop_code")
    assert data.index.tolist() == ["1001", "1002", "1003", "1004"]
    assert data.loc["1002", "Routes and directions"] == "10 (0) | 10 (1)"
    assert data.loc["1004", "Routes and directions"] == "No selected service"
    with pytest.raises(ValueError, match="Unknown non-revenue route_id"):
        target.run(
            feed, out, all_routes=True, stop_inventory="all", inventory_non_revenue_ids=["20"]
        )


def test_inventory_zip_and_route_scope(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path, zipped=True)
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="--all-routes"):
        target.run(feed, out, route_names=["10"], all_routes=True)
    target.run(feed, out, route_names=["10"], stop_inventory="served")
    data = pd.read_csv(out / target.INVENTORY_FILENAME, dtype=str)
    assert data.stop_code.tolist() == ["1001", "1002", "1003"]
    assert set(data["Routes and directions"]) == {"10 (0) | 10 (1)"}


class _FakeIPython:
    def __init__(self, cells: list[str], **user_ns: str) -> None:
        self.user_ns: dict[str, object] = {"In": cells, **user_ns}


def _fake_ipython_module(ip: _FakeIPython | None) -> types.ModuleType:
    module = types.ModuleType("IPython")
    module.get_ipython = lambda: ip  # type: ignore[attr-defined]
    return module


def test_run_log_reads_config_from_notebook_cell_without_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = _write_feed(tmp_path)
    source = Path(target.__file__).read_text(encoding="utf-8")
    cell = source.replace("ROUTE_NAMES: List[str] = []", 'ROUTE_NAMES: List[str] = ["from-cell"]')
    assert cell != source
    ip = _FakeIPython(["print(1)", cell, "run()"], __session__="C:/notebooks/stops.ipynb")
    monkeypatch.setitem(sys.modules, "IPython", _fake_ipython_module(ip))
    monkeypatch.delattr(target, "__file__")  # what a pasted-into-a-cell script sees

    out = tmp_path / "out"
    target.run(gtfs_dir=feed, output_dir=out, route_names=["10"])
    text = (out / target.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert 'ROUTE_NAMES: List[str] = ["from-cell"]' in text
    assert "Source script:    C:/notebooks/stops.ipynb" in text


def test_run_log_falls_back_to_file_when_kernel_has_no_config_cell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = _write_feed(tmp_path)
    ip = _FakeIPython(["%run route_stops_exporter.py"])
    monkeypatch.setitem(sys.modules, "IPython", _fake_ipython_module(ip))
    out = tmp_path / "out"
    target.run(gtfs_dir=feed, output_dir=out, route_names=["10"])
    text = (out / target.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert "ROUTE_NAMES: List[str] = []" in text
    assert str(Path(target.__file__).resolve()) in text


def test_no_config_source_aborts_before_writing_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feed = _write_feed(tmp_path)
    monkeypatch.setitem(sys.modules, "IPython", _fake_ipython_module(None))
    monkeypatch.delattr(target, "__file__")
    out = tmp_path / "out"
    with pytest.raises(OSError, match="REQUIRE_RUN_LOG"):
        target.run(gtfs_dir=feed, output_dir=out, route_names=["10"])
    assert not (out / target.DETAIL_FILENAME).exists()

    monkeypatch.setattr(target, "REQUIRE_RUN_LOG", False)
    detail, _ = target.run(gtfs_dir=feed, output_dir=out, route_names=["10"])
    assert len(detail) == 6
    text = (out / target.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert "config block unavailable" in text
