"""Small artificial feeds that exercise gaps, usable observations and safety."""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/operations_tools/tides_qaqc.py"
spec = importlib.util.spec_from_file_location("tides_qaqc", SCRIPT)
assert spec and spec.loader
qa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qa)
TRIPS = (
    "service_date,route_id,trip_id_performed,trip_id_scheduled,schedule_relationship,"
    "actual_trip_start,actual_trip_end,vehicle_id\n"
)
VISITS = (
    "service_date,trip_id_performed,trip_stop_sequence,schedule_departure_time,"
    "actual_departure_time,actual_arrival_time,boarding_1,alighting_1,timepoint\n"
)
T = "2026-10-05,01,P,A,Scheduled,23:50:00,24:10:00,01\n"
V = "10/5/2026,P,1,23:50:00,23:50:00,,0,0,true\n"
W = "20261005,P,2,24:10:00,2026-10-06T00:10:00,24:09:00,1,1,true\n"


class Check(unittest.TestCase):
    """Check actual output CSVs from the command entry point."""

    def setUp(self) -> None:
        """Create one Monday departure plus a Tuesday exception."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.put("trips_performed.csv", TRIPS + T)
        self.put("stop_visits.csv", VISITS + V + W)
        self.put("trips.txt", "route_id,service_id,trip_id,block_id\n01,S,A,09\n")
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint\nA,20,24:10:00,1\nA,10,23:50:00,1\n",
        )
        self.put(
            "calendar.txt",
            "service_id,start_date,end_date,monday,tuesday,wednesday,"
            "thursday,friday,saturday,sunday\nS,20261005,20261007,1,0,1,0,0,0,0\n",
        )
        self.put(
            "calendar_dates.txt", "service_id,date,exception_type\nS,20261006,1\nS,20261007,2\n"
        )
        self.options = [
            "--data-folder",
            str(self.root),
            "--output-dir",
            str(self.out),
            "--min-days",
            "1",
        ]

    def put(self, name: str, text: str) -> None:
        """Write a fixture in the temporary directory."""
        (self.root / name).write_text(text, encoding="utf-8")

    def result(self, name: str) -> list[dict[str, str]]:
        """Read one output table."""
        with (self.out / (name + ".csv")).open(encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def check(self, *flags: str) -> dict[str, str]:
        """Use the fixed schedule, including the overnight trip."""
        self.assertEqual(qa.main(self.options + ["--gtfs", str(self.root), *flags]), 0)
        return self.result("analysis_readiness")[0]

    def test_dated_feeds(self) -> None:
        """The second date uses the new block even when trip IDs are reused."""
        other = self.root / "second"
        other.mkdir()
        for f in self.root.glob("*.txt"):
            (other / f.name).write_text(f.read_text().replace("01,S,A,09", "01,S,A,10"))
        self.put(
            "feeds.csv",
            "signup,start_date,end_date,gtfs\n"
            "first,2026-10-05,2026-10-05,.\nsecond,2026-10-06,2026-10-06,second\n",
        )
        args = self.options + [
            "--gtfs",
            str(self.root / "feeds.csv"),
            "--start-date",
            "2026-10-05",
            "--end-date",
            "2026-10-06",
        ]
        self.assertEqual(qa.main(args), 0)
        by_day = sorted(self.result("block_date"), key=lambda r: r["service_date"])
        self.assertEqual([r["block_id"] for r in by_day], ["09", "10"])
        self.assertEqual(by_day[1]["schedule_flag"], "NO_RECORDS")

    def test_signup_overlap_and_gap(self) -> None:
        """Do not resolve conflicting feeds by filename or omit dates silently."""
        header = "signup,start_date,end_date,gtfs\nfirst,2026-10-05,2026-10-05,.\n"
        for extra, message in [
            ("", "No GTFS signup"),
            ("new,2026-10-05,2026-10-06,.\n", "overlapping"),
        ]:
            self.put("feeds.csv", header + extra)
            with self.assertRaisesRegex(ValueError, message):
                qa.load_schedule(self.root / "feeds.csv", set(), ["2026-10-05", "2026-10-06"])

    def test_overnight_and_zero_apc(self) -> None:
        """Accept legitimate zero counts and service times after midnight."""
        row = self.check()
        self.assertEqual(row["route_id"], "01")
        self.assertEqual(row["otp"], "PASS")
        self.assertEqual(row["visit_runtime"], "PASS")
        self.assertEqual(row["ridership"], "PASS")
        self.assertEqual(row["apc_pairs"], "2")

    def test_missing_day(self) -> None:
        """Include an absent date, respect exceptions and flag the missing block."""
        row = self.check("--start-date", "2026-10-05", "--end-date", "2026-10-07")
        self.assertEqual(row["missing"], "1")
        self.assertEqual(row["coverage_pct"], "50.0")
        self.assertEqual(self.result("block_date")[1]["schedule_flag"], "NO_RECORDS")
        self.assertEqual(row["otp"], "REVIEW")

    def test_cancellation(self) -> None:
        """Keep explicit cancellations distinct from unknown service."""
        self.put("trips_performed.csv", TRIPS + T + "2026-10-06,01,P,A,Canceled,,,\n")
        row = self.check()
        self.assertEqual(row["explicit_cancellations"], "1")
        self.assertEqual(row["missing"], "0")
        self.assertEqual(row["trip_records"], "1")

    def test_multiple_vehicles(self) -> None:
        """Count a shared scheduled departure once."""
        self.put("trips_performed.csv", TRIPS + T + T.replace(",P,", ",Q,"))
        row = self.check()
        self.assertEqual(row["shared_slots"], "1")
        self.assertEqual(row["recorded"], "1")
        self.assertEqual(row["trip_records"], "2")

    def test_ambiguous_visit(self) -> None:
        """No fanout for repeated performed keys."""
        self.put("trips_performed.csv", TRIPS + T + T)
        row = self.check()
        self.assertEqual(row["otp"], "ERROR")
        self.assertEqual(row["linked_visits"], "0")
        self.assertEqual(self.result("unlinked_visits")[0]["rows"], "2")

    def test_no_events(self) -> None:
        """Preserve trip-level running time for intentionally omitted events."""
        self.put("stop_visits.csv", VISITS)
        row = self.check("--no-events", "01")
        self.assertEqual(row["otp"], "UNAVAILABLE")
        self.assertEqual(row["trip_runtime"], "PASS")
        self.assertIn("by design", row["notes"])

    def test_negative_runtime(self) -> None:
        """Check timepoint order, elapsed times and malformed passenger counts."""
        self.put(
            "stop_visits.csv",
            VISITS + V + W.replace(",2,", ",4,").replace("24:09:00,1,1", "22:09:00,-1,1"),
        )
        row = self.check()
        flags = self.result("trip_exceptions")[0]["findings"]
        for issue in ("negative_runtime", "sequence_gap", "invalid_apc"):
            self.assertIn(issue, flags)
        self.assertEqual(row["visit_runtime"], "UNAVAILABLE")
        self.assertEqual(row["ridership"], "REVIEW")

    def test_rejected_hash(self) -> None:
        """Require time agreement before attributing a rejected row."""
        token = hashlib.sha1(b"2026-10-05||444||").hexdigest()[:16]
        self.put(
            "unmatched_visits.csv",
            "service_date,route_id,trip_id_performed,"
            "scheduled_stop_sequence,schedule_departure_time\n"
            f"2026-10-05,01,perf_{token},1,23:50:00\n"
            f"2026-10-05,01,perf_{token},1,23:50:01\n",
        )
        self.put("x.csv", "route,tsde_trip_id,gtfs_trip_id\n01,444,A\n")
        row = self.check("--crosswalk", str(self.root / "x.csv"))
        self.assertEqual(row["scorable_timepoints"], "2")
        self.assertEqual(
            {v["link_status"] for v in self.result("rejected_visits")},
            {"unresolved", "trip_recorded"},
        )

    def test_stop_membership(self) -> None:
        """Compare only native stop IDs and keep load coverage independent."""
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint,stop_id\nA,1,23:50:00,1,Z\n",
        )
        self.put(
            "stop_visits.csv", VISITS.strip() + ",stop_id,departure_load\n" + V.strip() + ",X,0\n"
        )
        row = self.check("--check-stop-ids")
        self.assertIn("stop_id_conflict", self.result("trip_exceptions")[0]["findings"])
        self.assertEqual(row["load_rows"], "1")

    def test_repeated_sequence(self) -> None:
        """A duplicate visit does not invalidate the trip schedule linkage."""
        self.put("stop_visits.csv", VISITS + V + V + W)
        row = self.check()
        self.assertEqual(row["schedule_status"], "PASS")
        self.assertEqual(row["otp"], "ERROR")

    def test_no_gtfs(self) -> None:
        """Schedule coverage remains blank without a schedule."""
        self.assertEqual(qa.main(self.options), 0)
        row = self.result("analysis_readiness")[0]
        self.assertEqual(row["coverage_pct"], "")
        self.assertEqual(row["schedule_status"], "UNAVAILABLE")

    def test_safe_output(self) -> None:
        """Reject a populated output without modifying existing files."""
        self.out.mkdir()
        p = self.out / "analysis_readiness.csv"
        p.write_text("original", encoding="utf-8")
        self.assertEqual(qa.main(self.options), 2)
        self.assertEqual(p.read_text(encoding="utf-8"), "original")

    def test_empty_config(self) -> None:
        """Require an explicit source."""
        self.assertEqual(qa.main([]), 2)


if __name__ == "__main__":
    unittest.main()
