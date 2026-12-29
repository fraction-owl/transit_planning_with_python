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

    def avl(self, level: str) -> list[dict[str, str]]:
        return [r for r in self.result("avl_coverage") if r["level"] == level]

    def test_avl_gap_hidden_by_route_average(self) -> None:
        """All trips are recorded. One of ten timepoints is completely unobserved."""
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint,stop_id\n"
            + "".join(f"A,{i},08:{i:02}:00,1,{i:03}\n" for i in range(1, 11))
            + "A,11,08:11:00,0,011\n",
        )
        self.put(
            "stop_visits.csv",
            "service_date,trip_id_performed,trip_stop_sequence,stop_id,actual_arrival_time\n"
            + "".join(f"2026-10-05,P,{i},{i:03},09:{i:02}:00\n" for i in range(1, 11) if i != 7)
            + "2026-10-05,P,7,007,\n"
            + "2026-10-05,P,11,011,09:11:00\n",
        )
        self.check("--service-date", "2026-10-05", "--check-stop-ids")
        self.assertEqual(self.result("route_date")[0]["schedule_flag"], "OK")
        route = self.avl("route")[0]
        self.assertEqual((route["expected"], route["observed"]), ("10", "9"))
        self.assertEqual((route["coverage_pct"], route["avl_flag"]), ("90.0", "OK"))
        self.assertEqual([r["scheduled_hour"] for r in self.avl("hour")], ["08"])
        self.assertEqual(self.avl("route_hour")[0]["observed"], "9")
        stops = {r["stop_id"]: r for r in self.avl("route_timepoint")}
        self.assertNotIn("011", stops)
        self.assertEqual(stops["007"]["avl_flag"], "NO_OBSERVATIONS")
        self.assertEqual(stops["007"]["no_trip_record"], "0")
        self.assertEqual(stops["006"]["avl_flag"], "SMALL_SAMPLE")

    def test_avl_single_day_missing_all_records(self) -> None:
        """Include the added Tuesday, even though the only actual trip was Monday."""
        self.check("--service-date", "2026-10-06")
        self.assertEqual({r["service_date"] for r in self.result("avl_coverage")}, {"2026-10-06"})
        route = self.avl("route")[0]
        self.assertEqual((route["missing"], route["no_trip_record"]), ("2", "2"))
        self.assertEqual(route["avl_flag"], "NO_OBSERVATIONS")
        self.assertEqual([r["scheduled_hour"] for r in self.avl("hour")], ["23", "24"])

    def test_avl_shared_stop_and_hour(self) -> None:
        """Pooled groups count scheduled calls, including the route missing from TIDES."""
        self.put("trips.txt", "route_id,service_id,trip_id\n01,S,A\n02,S,B\n")
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint,stop_id\n"
            "A,10,23:50:00,1,Z\nA,20,24:10:00,1,Y\nB,1,23:55:00,1,Z\n",
        )
        self.check()
        routes = {r["route_id"]: r for r in self.avl("route")}
        self.assertEqual(routes["01"]["coverage_pct"], "100.0")
        self.assertEqual(routes["02"]["avl_flag"], "NO_OBSERVATIONS")
        stop = next(r for r in self.avl("timepoint") if r["stop_id"] == "Z")
        self.assertEqual((stop["coverage_pct"], stop["no_trip_record"]), ("50.0", "1"))
        self.assertEqual(self.avl("hour")[0]["coverage_pct"], "50.0")

    def test_avl_hour_and_threshold(self) -> None:
        """One vendor timepoint links by schedule clock and a skipped call stays missing."""
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint,stop_id\n"
            "A,10,23:50:00,1,001\nA,20,24:10:00,1,002\n",
        )
        self.put(
            "stop_visits.csv",
            VISITS.strip()
            + ",stop_id,schedule_relationship\n"
            + V.strip()
            + ",VendorA,Scheduled\n"
            + W.strip()
            + ",VendorB,Skipped\n"
            + W.replace("P,2", "P,3").strip()
            + ",VendorB,Added\n",
        )
        self.check("--min-avl-expected", "2", "--min-coverage", "51")
        self.assertEqual(self.avl("route")[0]["avl_flag"], "LOW_COVERAGE")
        self.assertEqual([r["observed"] for r in self.avl("timepoint")], ["1", "0"])
        self.assertEqual([r["observed"] for r in self.avl("hour")], ["1", "0"])

    def test_avl_loop_shared_records_and_duplicates(self) -> None:
        """A repeated stop has two calls. A second vehicle repeating the first adds nothing."""
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint,stop_id\n"
            "A,10,23:50:00,1,Z\nA,20,24:10:00,1,Z\n",
        )
        self.put("trips_performed.csv", TRIPS + T + T.replace(",P,", ",Q,"))
        self.put(
            "stop_visits.csv",
            "service_date,trip_id_performed,trip_stop_sequence,scheduled_stop_sequence,"
            "stop_id,actual_departure_time\n"
            "2026-10-05,P,1,10,Z,23:51:00\n"
            "2026-10-05,P,1,10,Z,23:51:00\n"
            "2026-10-05,Q,1,10,Z,23:52:00\n"
            "2026-10-05,Q,2,,Z,24:11:00\n",
        )
        self.check("--min-avl-expected", "2", "--min-coverage", "50")
        point = self.avl("timepoint")[0]
        self.assertEqual((point["coverage_pct"], point["avl_flag"]), ("50.0", "OK"))
        self.assertEqual([r["observed"] for r in self.avl("route_hour")], ["1", "0"])

    def test_avl_bad_options(self) -> None:
        self.assertEqual(qa.main(self.options + ["--min-avl-expected", "0"]), 2)
        self.assertEqual(
            qa.main(self.options + ["--service-date", "2026-10-05", "--end-date", "2026-10-06"]), 2
        )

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

    def months(self) -> dict[tuple[str, str], dict[str, str]]:
        return {(r["route_id"], r["month"]): r for r in self.result("route_month")}

    def monthly_feed(self) -> None:
        """Schedule routes 01 and 02 daily from October to December, and 03 in October only."""
        week = "monday,tuesday,wednesday,thursday,friday,saturday,sunday"
        self.put(
            "calendar.txt",
            f"service_id,start_date,end_date,{week}\n"
            "S,20261001,20261231,1,1,1,1,1,1,1\nO,20261001,20261031,1,1,1,1,1,1,1\n",
        )
        self.put("calendar_dates.txt", "service_id,date,exception_type\n")
        self.put("trips.txt", "route_id,service_id,trip_id\n01,S,A\n02,S,B\n03,O,C\n")
        self.put(
            "stop_times.txt",
            "trip_id,stop_sequence,departure_time,timepoint\n"
            + "".join(f"{t},1,08:00:00,1\n{t},2,08:10:00,1\n" for t in "ABC"),
        )

    def daily(self, route: str, tid: str, month: int, days: range) -> str:
        """Build one trip per day."""
        return "".join(
            f"2026-{month}-{d:02},{route},{tid}{month}{d},{tid},Scheduled,08:00:00,08:10:00,1\n"
            for d in days
        )

    def test_route_month_with_gtfs(self) -> None:
        """Separate empty, thin, gapped, unmatched and unscheduled months."""
        self.monthly_feed()
        self.put(
            "trips_performed.csv",
            TRIPS
            + self.daily("01", "A", 10, range(1, 32))
            + self.daily("01", "A", 11, range(1, 30))  # One day short of 30
            + self.daily("02", "B", 10, range(1, 11))
            + self.daily("02", "X", 11, range(1, 31))  # IDs from another feed
            + self.daily("03", "C", 10, range(1, 32)),
        )
        self.put(
            "stop_visits.csv",
            VISITS
            + "".join(f"2026-10-{d:02},A10{d},1,08:00:00,08:00:00,,,,true\n" for d in range(1, 32))
            + "2026-11-01,A111,1,08:00:00,08:00:00,,,,true\n",
        )
        self.check("--start-date", "2026-10-01", "--end-date", "2026-12-31")
        rows = self.months()
        self.assertEqual(
            {k: r["schedule_flag"] for k, r in rows.items()},
            {
                ("01", "2026-10"): "OK",
                ("01", "2026-11"): "MISSING_DAYS",
                ("01", "2026-12"): "NO_RECORDS",
                ("02", "2026-10"): "LOW_COVERAGE",
                ("02", "2026-11"): "UNMATCHED_RECORDS",
                ("02", "2026-12"): "NO_RECORDS",
                ("03", "2026-10"): "OK",
                ("03", "2026-11"): "NOT_SCHEDULED",
                ("03", "2026-12"): "NOT_SCHEDULED",
            },
        )
        november = rows["01", "2026-11"]
        self.assertEqual((november["scheduled"], november["recorded"]), ("30", "29"))
        self.assertEqual(november["days_without_records"], "1")
        self.assertEqual(november["visit_flag"], "LOW_COVERAGE")
        self.assertEqual(rows["01", "2026-10"]["visit_flag"], "OK")
        self.assertEqual(rows["02", "2026-10"]["visit_flag"], "NO_VISITS")
        self.assertEqual(rows["01", "2026-12"]["visit_flag"], "")
        notes = {r["route_id"]: r["notes"] for r in self.result("analysis_readiness")}
        self.assertIn("no records in 2026-12", notes["01"])
        self.assertNotIn("no records in", notes["03"])

    def test_route_month_without_gtfs(self) -> None:
        """An empty month is flagged, but nothing is called complete without a schedule."""
        self.put("trips_performed.csv", TRIPS + self.daily("01", "A", 10, range(1, 32)))
        dates = ["--start-date", "2026-10-01", "--end-date", "2026-11-30"]
        self.assertEqual(qa.main([*self.options, *dates]), 0)
        rows = self.months()
        self.assertEqual(rows["01", "2026-10"]["schedule_flag"], "NOT_COMPARED")
        self.assertEqual(rows["01", "2026-11"]["schedule_flag"], "NO_RECORDS")
        self.assertEqual(rows["01", "2026-11"]["scheduled"], "")
        self.assertEqual(rows["01", "2026-11"]["days_without_records"], "30")
        self.assertIn("no records in 2026-11", self.result("analysis_readiness")[0]["notes"])

    def test_monthly_files(self) -> None:
        """Read a folder of monthly files as one table, and flag trips repeated across files."""
        (self.root / "trips_performed.csv").unlink()
        (self.root / "stop_visits.csv").unlink()
        later = T.replace("2026-10-05", "2026-11-05")
        self.put("trips_performed_2026-10.csv", TRIPS + T)
        self.put("trips_performed_2026-11.csv", TRIPS + later)
        self.put("stop_visits_2026-10.csv", VISITS + V + W)
        self.put("stop_visits_2026-11.csv", VISITS + V.replace("10/5/2026", "11/5/2026"))
        self.assertEqual(qa.main(self.options), 0)
        row = self.result("analysis_readiness")[0]
        self.assertEqual((row["trip_records"], row["linked_visits"]), ("2", "3"))
        self.assertEqual(set(self.months()), {("01", "2026-10"), ("01", "2026-11")})

        # The same result with explicit folder paths, then with one trip in two files.
        paths = ["--trips-performed", str(self.root), "--stop-visits", str(self.root)]
        self.out = self.root / "explicit"
        self.assertEqual(qa.main([*paths, "--output-dir", str(self.out), "--min-days", "1"]), 0)
        self.assertEqual(self.result("analysis_readiness")[0], row)
        self.put("trips_performed_2026-11_copy.csv", TRIPS + later)
        self.out = self.root / "repeated"
        with self.assertLogs("tides_qaqc", "WARNING") as logs:
            self.assertEqual(qa.main([*paths, "--output-dir", str(self.out)]), 0)
        self.assertIn("more than one trips_performed file", " ".join(logs.output))
        self.assertIn("ambiguous", self.result("analysis_readiness")[0]["notes"])

    def test_data_folder_includes_standard_and_monthly_names(self) -> None:
        """Standard filenames must not hide later months or a second format."""
        self.put("trips_performed_2026-11.csv", TRIPS + T.replace("2026-10-05", "2026-11-05"))
        self.put("stop_visits_2026-11.csv", VISITS + V.replace("10/5/2026", "11/5/2026"))
        self.assertEqual(qa.main(self.options), 0)
        self.assertEqual(self.months()["01", "2026-11"]["trips_with_visits"], "1")

        self.put("trips_performed_2026-12.parquet", "")
        with self.assertRaisesRegex(ValueError, "Both CSV and Parquet"):
            qa._table_path(self.root, "trips_performed")

    def test_cancellation(self) -> None:
        """Keep explicit cancellations distinct from unknown service."""
        self.put("trips_performed.csv", TRIPS + T + "2026-10-06,01,P,A,Canceled,,,\n")
        row = self.check()
        self.assertEqual(row["explicit_cancellations"], "1")
        self.assertEqual(row["missing"], "0")
        self.assertEqual(row["trip_records"], "1")
        canceled = self.avl("route")[1]
        self.assertEqual((canceled["canceled"], canceled["expected"]), ("2", "0"))
        self.assertEqual((canceled["coverage_pct"], canceled["avl_flag"]), ("", "NO_EXPECTED"))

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
        self.assertEqual(self.result("avl_coverage"), [])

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
        self.assertEqual(self.avl("route")[0]["observed"], "0")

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
        self.assertFalse((self.out / "avl_coverage.csv").exists())

    def test_no_visits_table(self) -> None:
        """A trip-only audit provides no evidence about the availability of AVL observations."""
        code = qa.main(
            [
                "--trips-performed",
                str(self.root / "trips_performed.csv"),
                "--gtfs",
                str(self.root),
                "--output-dir",
                str(self.out),
            ]
        )
        self.assertEqual(code, 0)
        self.assertFalse((self.out / "avl_coverage.csv").exists())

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
