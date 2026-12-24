"""Round-trip field checklists through the GTFS amenities reader."""

import csv
import shutil
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook

from scripts.field_tools import import_stop_checklist
from scripts.field_tools.import_stop_checklist import convert, main
from utils.run_log import extract_config_block
from utils.stop_amenities_helpers import read_stop_amenities

FIXTURES = Path(__file__).parent / "fixtures"
BASIC = FIXTURES / "gtfs/gtfs_basic"
INVENTORY = FIXTURES / "stop_amenities/stop_amenities.txt"


def survey(path: Path, key: str, *rows: tuple) -> None:
    """Write a checklist with a printed legend above the headings."""
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.append(["Enter N to confirm removal"])
    sheet.append([key, "stop_name", "X", "Y", "shelter", "seating", "checked", "notes"])
    for stop, *values in rows:
        sheet.append([stop, "Main", 1, 2, *values])
    book.save(path)


def records(path: Path) -> dict:
    """Check structural validity and uniqueness."""
    source = path / "stop_amenities.txt" if path.is_dir() else path
    assert source.read_text(encoding="utf-8-sig").splitlines()[0] == (
        "stop_id,amenity_type,amenity_status"
    )
    data, issues = read_stop_amenities(path)
    assert issues.empty
    assert not data.duplicated(["stop_id", "amenity_type"]).any()
    return data.set_index(["stop_id", "amenity_type"])["amenity_status"].to_dict()


def report(output: Path) -> list:
    """Read the audit trail."""
    with (output / "review.csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def test_first_survey(tmp_path: Path) -> None:
    """Preserve text codes and isolate unresolved visits."""
    feed = tmp_path / "feed"
    feed.mkdir()
    (feed / "stops.txt").write_text("stop_id,stop_code\nS7,0042\n008,42\nA,5\nB,5\n")
    form = tmp_path / "form.xlsx"
    out = tmp_path / "out"
    survey(
        form,
        "stop_code",
        ("0042", "Y", "N", "☑", "ok"),
        ("42", "nearby", "unknown", True, ""),
        ("5", "Y", "", "X", "duplicate"),
        ("9", "N", "", "checked", "missing"),
        ("42", "Y", "", "☐", ""),
    )
    assert main(["--gtfs-path", str(feed), "--checklist", str(form), "--output-dir", str(out)]) == 0
    assert records(out) == {
        ("S7", "shelter"): "1",
        ("S7", "seating"): "2",
        ("008", "shelter"): "3",
        ("008", "seating"): "0",
    }
    assert {r["result"] for r in report(out)} == {"added", "missing stop", "ambiguous stop"}
    assert not (feed / "stop_amenities.txt").exists()
    with pytest.raises(ValueError, match="outside"):
        convert(feed, form, feed)


def test_partial_and_repeat(tmp_path: Path) -> None:
    """A conflict or invalid observation blocks only its own pair."""
    feed = tmp_path / "feed"
    feed.mkdir()
    shutil.copy(BASIC / "stops.txt", feed)
    source = INVENTORY
    shutil.copy(source, feed)
    form = tmp_path / "form.xlsx"
    out = tmp_path / "out"
    survey(
        form,
        "stop_id",
        ("S1", "", "N", "X", "removed, verified"),
        ("S2", "Y", "?", "Y", "check"),
        ("S2", "N", "N", "X", "again"),
        ("S5", "Y", "Y", False, ""),
        ("S10", "unknown", "", "✓", ""),
    )
    convert(feed, form, out)
    expected = records(source)
    expected["S1", "seating"] = "2"
    expected["S10", "shelter"] = "0"
    assert records(out) == expected
    assert (feed / source.name).read_bytes() == source.read_bytes()
    audit = report(out)
    assert {"cleared Y", "invalid entry", "conflict", "added", "changed"} <= {
        r["result"] for r in audit
    }
    held = [r for r in audit if r["result"] in {"cleared Y", "conflict", "invalid entry"}]
    assert len(held) == 5
    assert all(r["old_status"] == r["new_status"] for r in held)
    assert not any(r["stop_id"] == "S5" for r in audit)
    change = next(r for r in audit if r["result"] == "changed")
    assert [change[k] for k in ("row", "notes", "old_status", "new_status")] == [
        "3",
        "removed, verified",
        "1",
        "2",
    ]
    repeat = tmp_path / "repeat"
    convert(feed, form, repeat, out / source.name)
    assert (repeat / source.name).read_bytes() == (out / source.name).read_bytes()
    assert not {"added", "changed"} & {r["result"] for r in report(repeat)}


def test_numeric_excel_code_and_survey_metadata(tmp_path: Path) -> None:
    """Respect Excel zero padding even when the unpadded key would also match."""
    feed = tmp_path / "feed"
    feed.mkdir()
    (feed / "stops.txt").write_text("stop_id,stop_code\nS7,0042\n008,42\n")
    form = tmp_path / "form.xlsx"
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.append(["Checker", "Alex", "Survey date", "2026-10-01"])
    sheet.append(
        [
            "stop_code",
            "stop_name",
            "X",
            "Y",
            "waste-containers",
            "lighting",
            "checked",
            "notes",
            "checker",
        ]
    )
    sheet.append([42, "Main", 1, 2, " y ", "Nearby", True, "lamp\nacross street", "Alex"])
    sheet["A3"].number_format = "0000"
    sheet.append(["42", "Other", 1, 2, "", "", 1, "No access", "Alex"])
    book.save(form)
    output = tmp_path / "out"
    convert(feed, form, output)
    assert records(output) == {("S7", "waste-containers"): "1", ("S7", "lighting"): "3"}
    waste, light, visit = report(output)
    assert waste["stop_key"] == "0042" and waste["old_status"] == "" and waste["new_status"] == "1"
    assert light["notes"] == "lamp\nacross street"
    assert (visit["result"], visit["notes"]) == ("visit", "No access")


@pytest.mark.parametrize("wrapper", ["", "wrapped/"])
def test_zip_and_explicit_inventory(tmp_path: Path, wrapper: str) -> None:
    archive = tmp_path / "feed.zip"
    with zipfile.ZipFile(archive, "w") as feed:
        feed.write(BASIC / "stops.txt", wrapper + "stops.txt")
        feed.write(INVENTORY, wrapper + INVENTORY.name)
    form = tmp_path / "form.xlsx"
    survey(form, "stop_code", ("1010", "y", "", "x", "new"), ("1010", "Y", "", "☑", "same"))
    before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in (archive, form)}
    out = tmp_path / "out"
    convert(archive, form, out)
    assert records(out) == {**records(INVENTORY), ("S10", "shelter"): "1"}
    assert [r["row"] for r in report(out)] == ["3", "4"]
    override = tmp_path / "prior.txt"
    override.write_text("stop_id,amenity_type,amenity_status\nS1,restrooms,0\nS1,restrooms,0\n")
    convert(archive, form, out, override)
    assert records(out) == {("S1", "restrooms"): "0", ("S10", "shelter"): "1"}
    assert {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in before} == before


def test_unresolved_visits_and_blank_statuses(tmp_path: Path) -> None:
    form = tmp_path / "form.xlsx"
    survey(
        form,
        "stop_id",
        ("S1", "N", "N", "maybe", "not checked"),
        ("S2", "Y", "", None, "skip"),
        ("", "Y", "", "X", "code missing"),
        ("S5", "", "", "✓", ""),
        ("S6", "", "", "X", ""),
        ("S10", "?", "", True, "check again"),
    )
    out = tmp_path / "out"
    convert(BASIC, form, out, INVENTORY)
    assert records(out) == records(INVENTORY)
    assert [(r["row"], r["result"], r["notes"]) for r in report(out)] == [
        ("3", "invalid checked", "not checked"),
        ("5", "missing stop", "code missing"),
        ("6", "visit", ""),
        ("7", "visit", ""),
        ("8", "invalid entry", "check again"),
    ]


def test_cleared_station_prefill_does_not_create_a_child_record(tmp_path: Path) -> None:
    feed = tmp_path / "feed"
    feed.mkdir()
    (feed / "stops.txt").write_text(
        "stop_id,location_type,parent_station\nST,1,\n001,0,ST\nNA,0,ST\n"
    )
    (feed / INVENTORY.name).write_text(
        "stop_id,amenity_type,amenity_status\nST,shelter,1\nNA,shelter,2\n"
    )
    form = tmp_path / "form.xlsx"
    survey(form, "stop_id", ("001", "", "", "X", ""), ("NA", "", "Y", "X", ""))
    out = tmp_path / "out"
    convert(feed, form, out)
    assert records(out) == {**records(feed), ("NA", "seating"): "1"}
    assert [(r["stop_id"], r["result"]) for r in report(out)] == [
        ("001", "cleared Y"),
        ("NA", "added"),
    ]


@pytest.mark.parametrize("bad_row", ["S1,seating,1\nS1,seating,2", "S1,seating,9", "S1,seating"])
def test_invalid_baseline_stops_before_writing(tmp_path: Path, bad_row: str) -> None:
    prior = tmp_path / "prior.txt"
    prior.write_text(f"stop_id,amenity_type,amenity_status\n{bad_row}\n")
    form = tmp_path / "form.xlsx"
    survey(form, "stop_id", ("S1", "Y", "", "X", ""))
    out = tmp_path / "out"
    args = ["--feed", str(BASIC), "--checklist", str(form), "--output", str(out)]
    assert main([*args, "--inventory", str(prior)]) == 1
    assert not out.exists()


def test_prevent_overwriting_explicit_source_or_linked_input(tmp_path: Path) -> None:
    prior = tmp_path / INVENTORY.name
    shutil.copy(INVENTORY, prior)
    form = tmp_path / "form.xlsx"
    survey(form, "stop_id", ("S1", "N", "", "X", ""))
    with pytest.raises(ValueError, match="Unsafe"):
        convert(BASIC, form, tmp_path, prior)
    out = tmp_path / "out"
    out.mkdir()
    (out / "review_runlog.txt").hardlink_to(prior)
    with pytest.raises(ValueError, match="Unsafe"):
        convert(BASIC, form, out, prior)
    assert prior.read_bytes() == INVENTORY.read_bytes()
    assert not (out / INVENTORY.name).exists()


def test_run_logs_and_replay(tmp_path: Path) -> None:
    form = tmp_path / "form.xlsx"
    survey(form, "stop_id", ("S7", "N", "", "X", "removed"))
    out = tmp_path / "out"
    convert(BASIC, form, out, INVENTORY)
    script = Path(import_stop_checklist.__file__)
    for stem in ("stop_amenities", "review"):
        log = out / f"{stem}_runlog.txt"
        assert extract_config_block(log) == extract_config_block(script)
        assert str(script) in log.read_text()
    other = tmp_path / "replay"
    assert main(["--config", str(out / "review_runlog.txt"), "--output", str(other)]) == 0
    assert records(other) == records(out)
    assert report(other) == report(out)


def test_invalid_header_or_missing_inventory(tmp_path: Path) -> None:
    form = tmp_path / "form.xlsx"
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.append(["stop_id", "stop_name", "X", "Y", "checker", "checked", "notes"])
    sheet.append(["S7", "Main", 1, 2, "Y", True, ""])
    book.save(form)
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="checker"):
        convert(BASIC, form, out)
    with pytest.raises(FileNotFoundError):
        convert(BASIC, form, out, tmp_path / "missing.txt")
    assert not out.exists()


def test_completed_checklist_example(tmp_path: Path) -> None:
    """Keep the documented workbook and both expected outputs in sync."""
    example = FIXTURES / "stop_amenities"
    convert(
        FIXTURES / "gtfs" / "gtfs_basic",
        example / "completed_checklist.xlsx",
        tmp_path,
        example / "stop_amenities.txt",
    )
    assert records(tmp_path) == records(example / "expected_stop_amenities.txt")
    with (example / "expected_review.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert report(tmp_path) == list(csv.DictReader(stream))
