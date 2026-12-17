"""Round-trip and failure tests for the optional TIDES archive tool."""

from __future__ import annotations

import csv
import importlib.util
import tempfile
import unittest
from datetime import date
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/conversion_tools/tides_to_parquet.py"
spec = importlib.util.spec_from_file_location("archive_tool", SCRIPT)
assert spec and spec.loader
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
ARROW = importlib.util.find_spec("pyarrow") is not None
EXCEL = importlib.util.find_spec("openpyxl") is not None


def read_rows(path: Path) -> list[list[str]]:
    """Read decoded CSV fields without inference."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))


@unittest.skipUnless(ARROW, "Optional PyArrow dependency")
class TestArchive(unittest.TestCase):
    """Exercise the standalone CLI without a CLEVER installation."""

    def setUp(self) -> None:
        """Use fresh directories for every run."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / "input"
        self.src.mkdir()
        self.file = self.src / "stop_visits.csv"
        self.out = self.root / "archive"
        self.restored = self.root / "recovered"
        self.file.write_bytes(
            (
                "service_date,stop_id,actual_time,note,empty\r\n"
                '20261005,0008,25:01:02,"café, east",\r\n'
                '20261005,NA,00:00:00,"two\r\nlines",""\r\n'
                '20261006,NULL,24:00:00,"say ""hi""",  \r\n'
            ).encode("utf-8-sig")
        )

    def convert(self, *args: str) -> int:
        """Use a small row group to force schema consistency."""
        return tool.main(
            [
                "--input-path",
                str(self.src),
                "--output-dir",
                str(self.out),
                "--batch-rows",
                "1",
                *args,
            ]
        )

    def recover(self) -> int:
        """Read back the full manifest."""
        return tool.main(
            ["--input-path", str(self.out), "--mode", "restore", "--output-dir", str(self.restored)]
        )

    def test_fields(self) -> None:
        """Preserve strings, empty cells, order and embedded line breaks."""
        before = self.file.read_bytes()
        self.assertEqual(self.convert(), 0)
        self.assertEqual(tool.main(["--mode", "verify", "--input-path", str(self.out)]), 0)
        self.assertEqual(self.recover(), 0)
        self.assertEqual(read_rows(self.file), read_rows(self.restored / self.file.name))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertTrue((self.out / "stop_visits_runlog.txt").exists())

    def test_nested(self) -> None:
        """Keep duplicate basenames in distinct subfolders and skip audits."""
        for folder in ("oct", "nov"):
            dest = self.src / folder
            dest.mkdir()
            (dest / self.file.name).write_bytes(self.file.read_bytes())
            (dest / "trip_match_audit.csv").write_bytes(self.file.read_bytes())
        self.assertEqual(self.convert("--recursive", "--compression", "snappy"), 0)
        self.assertEqual(len(list(self.out.rglob("*.parquet"))), 3)
        self.assertEqual(self.recover(), 0)
        self.assertTrue((self.restored / "nov" / self.file.name).exists())

    def test_corruption(self) -> None:
        """Abort a restore when a file has changed."""
        self.assertEqual(self.convert(), 0)
        p = self.out / "stop_visits.parquet"
        p.write_bytes(p.read_bytes()[:-10])
        self.assertNotEqual(self.recover(), 0)
        self.assertFalse(self.restored.exists())

    def test_ragged(self) -> None:
        """Keep previous sources intact after a late failure."""
        (self.src / "trips_performed.csv").write_text("a,b\n1,2,3\n", encoding="utf-8")
        self.assertNotEqual(self.convert(), 0)
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(".tides-*")))

    def test_headers(self) -> None:
        """Reject ambiguous columns."""
        self.file.write_text("stop_id,STOP_ID\n3,4\n", encoding="utf-8")
        self.assertNotEqual(self.convert(), 0)
        self.assertFalse(self.out.exists())

    def test_empty_table(self) -> None:
        """A header-only export retains its schema."""
        self.file.write_text("stop_id,arrival_time\n", encoding="utf-8")
        self.assertEqual(self.convert("--compression", "gzip"), 0)
        self.assertEqual(self.recover(), 0)
        self.assertEqual(read_rows(self.file), read_rows(self.restored / self.file.name))

    def test_destination(self) -> None:
        """Never overwrite an earlier result."""
        self.out.mkdir()
        keep = self.out / "keep"
        keep.write_bytes(b"preserve")
        self.assertNotEqual(self.convert(), 0)
        self.assertEqual(keep.read_bytes(), b"preserve")

    def test_traversal(self) -> None:
        """Reject an unsafe relative file in a modified summary."""
        self.assertEqual(self.convert(), 0)
        p = self.out / tool.SUMMARY_FILENAME
        p.write_text(
            p.read_text(encoding="utf-8-sig").replace("stop_visits.parquet", "../outside.parquet"),
            encoding="utf-8",
        )
        self.assertNotEqual(self.recover(), 0)
        self.assertFalse(self.restored.exists())

    @unittest.skipUnless(EXCEL, "Optional Excel dependency")
    def test_workbook(self) -> None:
        """Handle a two-sheet workbook and zero-padded identifiers."""
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Stop Visits"
        sheet.append(["service_date", "stop_id", "blank"])
        sheet.append([date(2026, 10, 5), 42])
        sheet["B2"].number_format = "0000"
        trips = book.create_sheet("trips_performed")
        trips.append(["route_id", "vehicle_id"])
        trips.append(["RIBS4", "001"])
        path = self.root / "agency.xlsx"
        book.save(str(path))
        self.assertEqual(self.convert("--input-path", str(path)), 0)
        self.assertEqual(self.recover(), 0)
        self.assertEqual(
            read_rows(self.restored / "stop_visits.csv")[1], ["2026-10-05", "0042", ""]
        )
        self.assertEqual(read_rows(self.restored / "trips_performed.csv")[1], ["RIBS4", "001"])

    @unittest.skipUnless(EXCEL, "Optional Excel dependency")
    def test_formula(self) -> None:
        """Reject an ambiguous source value."""
        from openpyxl import Workbook

        book = Workbook()
        book.active.append(["vehicle_id"])
        book.active.append(["=1+1"])
        book.save(str(self.src / "trips_performed.xlsx"))
        self.assertNotEqual(self.convert(), 0)
        self.assertFalse(self.out.exists())

    def test_blank_configuration(self) -> None:
        """Require a source location."""
        self.assertEqual(tool.main([]), 2)


if __name__ == "__main__":
    unittest.main()
