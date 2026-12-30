from __future__ import annotations

import logging
import zipfile
from pathlib import Path
from typing import Iterable

import pandas as pd
import pytest

from utils.gtfs_helpers import load_gtfs_data, load_gtfs_text


def _write(path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def _mk_gtfs_dir(tmp_path, files: Iterable[tuple[str, str]]) -> str:
    """Create a minimal GTFS folder with (name, contents) pairs."""
    base = tmp_path / "gtfs"
    base.mkdir()
    for name, contents in files:
        _write(base / name, contents)
    return str(base)


def _mk_gtfs_zip(
    tmp_path,
    files: Iterable[tuple[str, str]],
    *,
    wrapper: str | None = None,
    name: str = "gtfs.zip",
) -> str:
    """Create a minimal GTFS zip with (name, contents) pairs.

    If `wrapper` is set, every member is nested one level inside that folder
    name (e.g. "dc" -> "dc/stops.txt"), matching feeds that wrap their files
    in a single top-level directory.
    """
    zip_path = tmp_path / name
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_name, contents in files:
            arcname = f"{wrapper}/{file_name}" if wrapper else file_name
            zf.writestr(arcname, contents)
    return str(zip_path)


def test_load_gtfs_data_happy_path_minimal(tmp_path) -> None:
    """Loads specified files; keys are stems; values preserve content."""
    folder = _mk_gtfs_dir(
        tmp_path,
        files=[
            (
                "stops.txt",
                "stop_id,stop_name,stop_lat,stop_lon\n001,Main,38.9,-77.0\n",
            ),
            (
                "trips.txt",
                "route_id,service_id,trip_id\n10,WKD,10A\n",
            ),
        ],
    )

    result = load_gtfs_data(folder, files=("stops.txt", "trips.txt"))

    assert set(result.keys()) == {"stops", "trips"}
    assert isinstance(result["stops"], pd.DataFrame)
    assert len(result["stops"]) == 1
    # Default dtype=str should preserve leading zeros (object/string-like in pandas)
    assert result["stops"].loc[0, "stop_id"] == "001"


def test_load_gtfs_data_missing_folder_raises(tmp_path) -> None:
    """Missing directory → OSError with clear path in message."""
    missing = tmp_path / "no_such_folder"
    with pytest.raises(OSError) as excinfo:
        load_gtfs_data(str(missing), files=("stops.txt",))
    assert str(missing) in str(excinfo.value)


def test_load_gtfs_data_missing_file_detection(tmp_path) -> None:
    """If any requested file is absent, raise OSError listing it."""
    folder = _mk_gtfs_dir(
        tmp_path,
        files=[
            ("stops.txt", "stop_id,stop_name\n001,Main\n"),
        ],
    )
    with pytest.raises(OSError) as excinfo:
        load_gtfs_data(folder, files=("stops.txt", "trips.txt"))
    # Should enumerate the missing file(s)
    msg = str(excinfo.value)
    assert "Missing GTFS files" in msg and "trips.txt" in msg


def test_load_gtfs_data_empty_file_raises(tmp_path) -> None:
    """Empty CSV → ValueError with filename in message (from EmptyDataError)."""
    folder = _mk_gtfs_dir(
        tmp_path,
        files=[
            ("stops.txt", ""),  # empty file
        ],
    )
    with pytest.raises(ValueError) as excinfo:
        load_gtfs_data(folder, files=("stops.txt",))
    msg = str(excinfo.value)
    assert "stops.txt" in msg and "empty" in msg.lower()


def test_load_gtfs_data_parser_error_raises(tmp_path: Path) -> None:
    """Malformed CSV → ValueError wrapping pandas ParserError."""
    # Trigger a ParserError via an unclosed quote, which the default C engine rejects.
    # Note: too-few fields are tolerated (padded with NaN), so they won't fail reliably.
    malformed = 'route_id,service_id,trip_id\n10,"WKD,10A\n'
    folder = _mk_gtfs_dir(tmp_path, files=[("trips.txt", malformed)])
    with pytest.raises(ValueError) as excinfo:
        load_gtfs_data(folder, files=("trips.txt",))
    msg = str(excinfo.value)
    assert "Parser error" in msg and "trips.txt" in msg


def test_load_gtfs_data_dtype_mapping_string(tmp_path) -> None:
    """Respects dtype mapping (string dtype keeps leading zeros as strings)."""
    folder = _mk_gtfs_dir(
        tmp_path,
        files=[
            (
                "stops.txt",
                "stop_id,stop_name\n001,Main\n",
            ),
        ],
    )
    result = load_gtfs_data(
        folder,
        files=("stops.txt",),
        dtype={"stop_id": "string", "stop_name": "string"},
    )
    df = result["stops"]
    # Values are strings (pandas StringDtype), not inferred numeric
    assert pd.api.types.is_string_dtype(df["stop_id"])
    assert df.loc[0, "stop_id"] == "001"


def test_load_gtfs_data_full_spec_fixture_loads_with_defaults() -> None:
    """The gtfs_basic fixture covers the full 13-file GTFS spec.

    With files=None, load_gtfs_data attempts the standard 13 GTFS text files
    and raises if any is missing, so this doubles as a guard that the fixture
    stays spec-complete.
    """
    fixture = Path(__file__).parent / "fixtures" / "gtfs" / "gtfs_basic"

    result = load_gtfs_data(str(fixture))

    assert set(result.keys()) == {
        "agency",
        "stops",
        "routes",
        "trips",
        "stop_times",
        "calendar",
        "calendar_dates",
        "fare_attributes",
        "fare_rules",
        "feed_info",
        "frequencies",
        "shapes",
        "transfers",
    }
    # Cross-file referential integrity for the optional files.
    trips = result["trips"]
    assert set(result["frequencies"]["trip_id"]) <= set(trips["trip_id"])
    assert set(result["fare_rules"]["route_id"]) <= set(result["routes"]["route_id"])
    assert set(trips["shape_id"]) == set(result["shapes"]["shape_id"])
    stop_ids = set(result["stops"]["stop_id"])
    assert set(result["transfers"]["from_stop_id"]) <= stop_ids
    assert set(result["transfers"]["to_stop_id"]) <= stop_ids
    assert set(result["fare_rules"]["fare_id"]) <= set(result["fare_attributes"]["fare_id"])
    assert set(result["calendar_dates"]["service_id"]) <= set(result["calendar"]["service_id"])


def test_load_gtfs_data_mock_dc_fixture_fares() -> None:
    """mock_gtfs_dc.zip carries GTFS-Fares v1 with one fare per route.

    The fares come from FARE_ATTRIBUTES in dev_tools/generate_mock_gtfs.py and
    cover blank (unlimited) transfers within a window, no transfers, and a $0
    fare.
    """
    fixture = Path(__file__).parent / "fixtures" / "gtfs" / "mock_gtfs_dc.zip"

    result = load_gtfs_data(
        str(fixture),
        files=("agency.txt", "routes.txt", "fare_attributes.txt", "fare_rules.txt"),
    )

    fares = result["fare_attributes"].set_index("fare_id")
    rules = result["fare_rules"].set_index("route_id")
    assert rules.index.is_unique
    assert sorted(rules.index) == sorted(result["routes"]["route_id"])
    assert set(rules["fare_id"]) == set(fares.index)
    assert set(fares["agency_id"]) == set(result["agency"]["agency_id"])
    assert rules.loc["DC_R20", "fare_id"] == "EXPRESS"
    assert pd.isna(fares.loc["LOCAL", "transfers"])
    assert fares.loc["LOCAL", "transfer_duration"] == "7200"
    assert fares.loc["EXPRESS", "transfers"] == "0"
    assert float(fares.loc["FREE", "price"]) == 0.0


def test_load_gtfs_data_read_oserror_propagates_unwrapped(tmp_path, monkeypatch) -> None:
    """An OS-level read failure propagates as OSError, not a remapped RuntimeError."""
    folder = _mk_gtfs_dir(tmp_path, files=[("stops.txt", "stop_id\n001\n")])

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError("simulated read failure")

    monkeypatch.setattr(pd, "read_csv", _boom)
    with pytest.raises(OSError, match="simulated read failure"):
        load_gtfs_data(folder, files=("stops.txt",))


def test_load_gtfs_data_logs_to_module_logger_by_default(tmp_path, caplog) -> None:
    """Progress messages go to the utils.gtfs_helpers logger, not the root logger."""
    folder = _mk_gtfs_dir(tmp_path, files=[("stops.txt", "stop_id\n001\n")])

    with caplog.at_level(logging.INFO, logger="utils.gtfs_helpers"):
        load_gtfs_data(folder, files=("stops.txt",))

    records = [r for r in caplog.records if "Loaded stops.txt" in r.getMessage()]
    assert records and all(r.name == "utils.gtfs_helpers" for r in records)


def test_load_gtfs_data_accepts_custom_logger(tmp_path, caplog) -> None:
    """A caller-supplied logger receives the progress messages instead."""
    folder = _mk_gtfs_dir(tmp_path, files=[("stops.txt", "stop_id\n001\n")])
    custom = logging.getLogger("my_script_logger")

    with caplog.at_level(logging.INFO, logger="my_script_logger"):
        load_gtfs_data(folder, files=("stops.txt",), logger=custom)

    records = [r for r in caplog.records if "Loaded stops.txt" in r.getMessage()]
    assert records and all(r.name == "my_script_logger" for r in records)


# ---------------------------------------------------------------------------
# zip archive support
# ---------------------------------------------------------------------------


def test_load_gtfs_data_zip_root_layout(tmp_path) -> None:
    """Zip with files at the archive root loads like an extracted folder."""
    zip_path = _mk_gtfs_zip(
        tmp_path,
        files=[
            ("stops.txt", "stop_id,stop_name\n001,Main\n"),
            ("trips.txt", "route_id,service_id,trip_id\n10,WKD,10A\n"),
        ],
    )

    result = load_gtfs_data(zip_path, files=("stops.txt", "trips.txt"))

    assert set(result.keys()) == {"stops", "trips"}
    assert result["stops"].loc[0, "stop_id"] == "001"


def test_load_gtfs_data_zip_wrapper_folder_layout(tmp_path) -> None:
    """Zip nesting the feed inside one wrapper folder (e.g. 'dc/stops.txt') also loads.

    This mirrors how tests/fixtures/gtfs/mock_gtfs_dc.zip is packaged, and how some
    real-world GTFS producers ship feeds despite the spec asking for root-level
    files.
    """
    zip_path = _mk_gtfs_zip(
        tmp_path,
        files=[
            ("stops.txt", "stop_id,stop_name\n001,Main\n"),
            ("trips.txt", "route_id,service_id,trip_id\n10,WKD,10A\n"),
        ],
        wrapper="dc",
    )

    result = load_gtfs_data(zip_path, files=("stops.txt", "trips.txt"))

    assert set(result.keys()) == {"stops", "trips"}
    assert result["stops"].loc[0, "stop_id"] == "001"


def test_load_gtfs_data_zip_missing_file_raises(tmp_path) -> None:
    """A file absent from the zip is reported the same way as a missing folder file."""
    zip_path = _mk_gtfs_zip(tmp_path, files=[("stops.txt", "stop_id\n001\n")])

    with pytest.raises(OSError) as excinfo:
        load_gtfs_data(zip_path, files=("stops.txt", "trips.txt"))
    msg = str(excinfo.value)
    assert "Missing GTFS files" in msg and "trips.txt" in msg


def test_load_gtfs_data_zip_ambiguous_file_raises(tmp_path) -> None:
    """A file matching more than one location inside the zip raises ValueError."""
    zip_path = tmp_path / "gtfs.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("current/stops.txt", "stop_id\n001\n")
        zf.writestr("archive/stops.txt", "stop_id\n002\n")

    with pytest.raises(ValueError) as excinfo:
        load_gtfs_data(str(zip_path), files=("stops.txt",))
    msg = str(excinfo.value)
    assert "Ambiguous" in msg and "stops.txt" in msg


def test_load_gtfs_data_bad_zip_raises(tmp_path) -> None:
    """A .zip path that isn't actually a valid archive raises ValueError."""
    bad_zip = tmp_path / "not_really_a.zip"
    _write(bad_zip, "this is not a zip file")

    with pytest.raises(ValueError) as excinfo:
        load_gtfs_data(str(bad_zip), files=("stops.txt",))
    assert "not a valid zip archive" in str(excinfo.value)


def test_load_gtfs_data_non_zip_file_raises(tmp_path) -> None:
    """A path that is neither a directory nor a .zip file raises ValueError."""
    stray_file = tmp_path / "stops.txt"
    _write(stray_file, "stop_id\n001\n")

    with pytest.raises(ValueError) as excinfo:
        load_gtfs_data(str(stray_file), files=("stops.txt",))
    assert "neither a directory nor a .zip file" in str(excinfo.value)


@pytest.mark.parametrize("zipped", [False, True])
@pytest.mark.parametrize("empty_as_na", [False, True])
def test_load_gtfs_text_preserves_identifiers(tmp_path, zipped, empty_as_na) -> None:
    files = [
        ("routes.txt", "route_id,route_short_name\nNA,001\nNULL,\n"),
        ("trips.txt", "route_id,trip_id\nNA,0001\n"),
    ]
    feed = (
        _mk_gtfs_zip(tmp_path, files, wrapper="feed") if zipped else _mk_gtfs_dir(tmp_path, files)
    )
    tables = load_gtfs_text(feed, ["routes.txt", "trips.txt"], empty_as_na=empty_as_na)
    assert tables["routes"]["route_id"].tolist() == ["NA", "NULL"]
    assert tables["trips"]["trip_id"].tolist() == ["0001"]
    assert tables["routes"].loc[0, "route_short_name"] == "001"
    blank = tables["routes"].loc[1, "route_short_name"]
    if empty_as_na:
        assert pd.isna(blank)
    else:
        assert blank == ""


def test_load_gtfs_text_rejects_ambiguous_zip(tmp_path) -> None:
    feed = _mk_gtfs_zip(tmp_path, [("a/stops.txt", "stop_id\n1"), ("b/stops.txt", "stop_id\n2")])
    with pytest.raises(ValueError, match="Ambiguous.*stops.txt"):
        load_gtfs_text(feed, ["stops.txt"])
