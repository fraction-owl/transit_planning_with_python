"""Round-trip field checklists through the GTFS amenities reader."""

import csv
import shutil
from pathlib import Path

import pytest
from openpyxl import Workbook

from scripts.field_tools.import_stop_checklist import convert, main
from utils.stop_amenities_helpers import read_stop_amenities

FIXTURES = Path(__file__).parent / "fixtures"


def survey(path: Path, key: str, *rows: tuple) -> None:
    """Write a checklist with a printed legend above the headings."""
    book = Workbook()
    sheet = book.active
    sheet.append(["Enter N to confirm removal"])
    sheet.append([key, "stop_name", "X", "Y", "shelter", "seating", "checked", "notes"])
    for stop, *values in rows:
        sheet.append([stop, "Main", 1, 2, *values])
    book.save(path)


def records(path: Path) -> dict:
    """Check structural validity and uniqueness."""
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
    assert main(["--feed", str(feed), "--checklist", str(form), "--output", str(out)]) == 0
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
    shutil.copy(FIXTURES / "gtfs/gtfs_basic/stops.txt", feed)
    source = FIXTURES / "stop_amenities/stop_amenities.txt"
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
