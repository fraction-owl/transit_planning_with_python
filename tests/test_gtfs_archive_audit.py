"""Self-contained test fixtures for gtfs_archive_audit. No network or real feeds required."""

import csv
import hashlib
import io
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.gtfs_data_quality.gtfs_archive_audit import (
    audit_gtfs,
    check_service_changes,
    export_reports,
    main,
    render_report,
)


def sample(n=100) -> dict[str, str]:
    data = {
        "agency.txt": "agency_id,agency_name,agency_url\na,Town Transit,https://example.org/operator\n",
        "feed_info.txt": "feed_publisher_name,feed_version,feed_start_date,feed_end_date\n"
        "Town Transit,V1,20240101,20240114\n",
        "routes.txt": "agency_id,route_id,route_short_name\na,R,101\n",
        "stops.txt": "stop_id,stop_code,stop_name\nS,100,Park\nT,200,Shop\n",
        "trips.txt": "trip_id,route_id,service_id,direction_id\n",
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "D,1,1,1,1,1,0,0,20240101,20240114\nunused,1,1,1,1,1,1,1,19810101,20300101\n"
        ),
        "calendar_dates.txt": "service_id,date,exception_type\nD,20240101,2\nD,20240106,1\n",
        "stop_times.txt": "trip_id,stop_id,stop_sequence,arrival_time,departure_time\n",
    }
    for i in range(n):
        data["trips.txt"] += f"x{i},R,D,0\n"
        data["stop_times.txt"] += f"x{i},S,1,24:00:00,24:00:00\nx{i},T,2,25:05:00,25:05:00\n"
    return data


def write_zip(path, data, prefix="") -> None:
    with ZipFile(path, "w", ZIP_DEFLATED) as f:
        for name, value in data.items():
            f.writestr(prefix + name, value)


def snapshot(folder) -> dict:
    return {
        p: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        for p in folder.rglob("*")
        if p.is_file()
    }


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "feeds"
        self.root.mkdir()

    def run_audit(self, **kw: Any) -> dict:
        defaults: dict[str, Any] = dict(as_of="2024-01-10", minimum_routes=1, verbose=False)
        return audit_gtfs(self.root, **{**defaults, **kw})

    def pair(self, a, b) -> dict:
        write_zip(self.root / "a.zip", a)
        write_zip(self.root / "b.zip", b)
        return self.run_audit()["comparisons"][0]

    def test_calendar_and_exception_precedence(self) -> None:
        write_zip(self.root / "a.zip", sample())
        r = self.run_audit()
        inv = r["inventory"][0]
        self.assertEqual(
            (inv["FirstService"], inv["LastService"], inv["ActiveDays"]),
            ("2024-01-02", "2024-01-12", 10),
        )
        self.assertEqual(inv["DeclaredEnd"], "2024-01-14")
        self.assertEqual(inv["DaysWithoutService"], 1)
        self.assertEqual([d["Date"] for d in r["daily"] if d["Result"] == "Gap"], ["2024-01-07"])
        self.assertEqual(r["timeline"][-1]["Scope"], "Future")

    def test_calendar_dates_only(self) -> None:
        a = sample()
        del a["calendar.txt"]
        a["calendar_dates.txt"] = "service_id,date,exception_type\nD,20240101,1\nD,20240120,1\n"
        write_zip(self.root / "a.zip", a)
        inv = self.run_audit()["inventory"][0]
        self.assertEqual(inv["ActiveDays"], 2)
        self.assertEqual(inv["Status"], "Review")
        self.assertIn("outside", inv["Notes"])

    def test_duplicate_across_wrap_zip_and_loose(self) -> None:
        a = sample()
        write_zip(self.root / "a.zip", a)
        write_zip(self.root / "archive.zip", dict(reversed(list(a.items()))), "archive/")
        for name, v in a.items():
            (self.root / name).write_bytes(v.encode())
        before = snapshot(self.root)
        r = self.run_audit()
        self.assertEqual((len(r["inventory"]), len(r["duplicates"])), (1, 2))
        self.assertEqual(r["inventory"][0]["Copies"], 3)
        self.assertEqual(before, snapshot(self.root))

    def test_normalization(self) -> None:
        a = sample()
        b = {}
        for key, line in a.items():
            rows = list(csv.reader(io.StringIO(line)))
            buf = io.StringIO()
            for row in [rows[0]] + rows[:0:-1]:
                csv.writer(buf, quoting=csv.QUOTE_ALL).writerow(row[::-1])
            b[key] = "\ufeff" + buf.getvalue()
        p = self.pair(a, b)
        self.assertEqual(p["Comparison"], "Formatting or order only")
        self.assertEqual(p["ConflictDays"], 0)

    def test_metadata_and_dates(self) -> None:
        a = sample()
        b = dict(a)
        b["feed_info.txt"] = b["feed_info.txt"].replace("V1", "V2")
        self.assertEqual(self.pair(a, b)["Comparison"], "Feed metadata only")
        b["calendar_dates.txt"] += "D,20240102,2\n"
        p = self.pair(a, b)
        self.assertEqual(p["Comparison"], "Calendar revision")
        self.assertEqual(p["OnlyDaysA"] + p["OnlyDaysB"], 1)

    def test_generated_ids(self) -> None:
        a = sample()
        b = {
            name: v.replace("x", "y") if name in ("trips.txt", "stop_times.txt") else v
            for name, v in a.items()
        }
        for key in ["calendar.txt", "calendar_dates.txt", "trips.txt"]:
            b[key] = b[key].replace("D,", "new-service,")
        for key in ["stops.txt", "stop_times.txt"]:
            b[key] = b[key].replace("S,", "s-new,")
        p = self.pair(a, b)
        self.assertEqual(p["Comparison"], "Timetable agrees on overlap")
        self.assertEqual(p["SharedTripPct"], 100.0)

    def test_minor_schedule_changes_and_manual_dates(self) -> None:
        a = sample()
        b = dict(a)
        b["stop_times.txt"] = a["stop_times.txt"].replace("25:05:00", "25:06:00", 2)
        p = self.pair(a, b)
        self.assertEqual(
            (p["SharedTripPct"], p["Comparison"], p["ChangedRoutes"]), (99.0, "Near match", "101")
        )
        self.assertEqual(p["ConflictDays"], 8)
        self.assertEqual(p["FutureDifferenceDays"], 2)
        self.assertEqual(p["StopPatternPct"], 100.0)
        r = self.run_audit(decisions={p["A"]: (None, "2024-01-05"), p["B"]: ("2024-01-06", None)})
        self.assertFalse(any(d["Result"] == "Conflict" for d in r["daily"]))
        self.assertEqual(r["daily"][0]["Candidates"], p["A"])
        self.assertEqual(r["daily"][-1]["Candidates"], p["B"])
        r = self.run_audit(decisions={p["B"]: None})
        self.assertEqual(sum(i["Status"] == "Excluded" for i in r["inventory"]), 1)

    def test_frequency_only_change(self) -> None:
        a = sample(1)
        a["frequencies.txt"] = (
            "trip_id,start_time,end_time,headway_secs\nx0,06:00:00,10:00:00,600\n"
        )
        b = dict(a)
        b["frequencies.txt"] = a["frequencies.txt"].replace("600", "800")
        self.assertEqual(self.pair(a, b)["SharedTripPct"], 0.0)

    def test_screening(self) -> None:
        a = sample()
        write_zip(self.root / "GTFS-operator_pilot.zip", a)
        b = dict(a)
        b["agency.txt"] = b["agency.txt"].replace("Town Transit", "Metro")
        write_zip(self.root / "other.zip", b)
        b["agency.txt"] += a["agency.txt"].splitlines()[1] + "\n"
        write_zip(self.root / "mixed.zip", b)
        r = self.run_audit(agency_names=["Town Transit"])
        self.assertEqual(
            sorted(i["Status"] for i in r["inventory"]), ["Other agency", "Review", "Review"]
        )
        self.assertFalse(any(d["Candidates"] for d in r["daily"]))
        write_zip(self.root / "regular.zip", sample(3))
        r = self.run_audit(minimum_routes=20)
        self.assertFalse(any(d["Candidates"] for d in r["daily"]))

    def test_corrupt_and_bad_calendar_and_no_writes(self) -> None:
        (self.root / "bad.zip").write_text("Bad file")
        a = sample()
        a["calendar_dates.txt"] += "D,20240231,2\n"
        write_zip(self.root / "invalid.zip", a)
        write_zip(self.root / "good.zip", sample())
        before = snapshot(self.root)
        r = self.run_audit()
        self.assertEqual(len(r["issues"]), 2)
        self.assertEqual(len(r["daily"]), 11)
        self.assertEqual(before, snapshot(self.root))
        with self.assertRaises(ValueError):
            export_reports(r, self.root / "results")
        self.assertFalse((self.root / "results").exists())
        out = export_reports(r, self.root.parent / "output")
        self.assertTrue((out / "index.html").is_file())
        self.assertEqual(before, snapshot(self.root))
        self.assertIn("Town Transit service history", render_report(r))

    def test_prior_names_do_not_set_dates(self) -> None:
        write_zip(self.root / "GTFS_1999_10_11.zip", sample())
        r = self.run_audit()
        with (self.root / "GTFS-collection-123.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Status", "Source", "FeedSHA256"])
            w.writerow(["Duplicate", "old_2020_01_01.zip", r["inventory"][0]["SHA256"]])
        result = self.run_audit(use_prior_logs=True)
        rec = result["inventory"][0]
        self.assertEqual(rec["FilenameDates"], "1999-10-11, 2020-01-01")
        self.assertEqual(rec["FirstService"], "2024-01-02")

    def test_beyond_cutoff_does_not_weight_shared_score(self) -> None:
        a = sample(3)
        b = dict(a)
        # A different service starts only on a future date.
        b["calendar_dates.txt"] += "HOL,20240111,1\n"
        b["trips.txt"] += "holiday,R,HOL,0\n"
        b["stop_times.txt"] += "holiday,S,1,13:00:00,13:00:00\nholiday,T,2,14:00:00,14:00:00\n"
        row = self.pair(a, b)
        self.assertEqual(
            (row["SharedTripPct"], row["SharedDays"], row["ConflictDays"]), (100.0, 8, 0)
        )
        self.assertEqual((row["FutureSharedDays"], row["FutureDifferenceDays"]), (2, 1))
        later = self.run_audit(as_of="2024-01-12")["comparisons"][0]
        self.assertLess(later["SharedTripPct"], 100)
        self.assertEqual(later["ConflictDays"], 1)

    def test_handoff_and_open_end(self) -> None:
        a = sample(4)
        b = dict(a)
        b["calendar.txt"] = a["calendar.txt"].replace("20240101,20240114", "20240108,20240131")
        b["calendar_dates.txt"] = "service_id,date,exception_type\n"
        b["feed_info.txt"] = a["feed_info.txt"].replace(
            "V1,20240101,20240114", "V2,20240108,20240131"
        )
        b["stop_times.txt"] = a["stop_times.txt"].replace("25:05:00", "25:10:00")
        self.pair(a, b)
        now = self.run_audit()
        earlier = self.run_audit(as_of="2024-01-06")
        self.assertEqual(len(earlier["handoffs"]), 1)
        self.assertEqual(earlier["handoffs"][0]["ProposedEnd"], "")
        self.assertEqual(earlier["comparisons"][0]["Comparison"], "Future feed")
        self.assertEqual(now["handoffs"][0]["ProposedEnd"], "2024-01-07")
        nearby = self.run_audit(known_service_change_dates=["2024-01-09"])
        self.assertFalse(nearby["handoffs"][0]["ProposedEnd"])
        self.assertEqual(nearby["handoffs"][0]["KnownChange"], "2024-01-09")
        self.assertEqual(nearby["daily"], now["daily"])
        self.assertEqual(now["handoffs"][1]["ProposedEnd"], "")
        self.assertEqual(now["handoffs"][1]["ScheduledThrough"], "2024-01-10")
        self.assertEqual(now["inventory"][1]["LastService"], "2024-01-31")
        self.assertEqual(now["comparisons"][0]["ConflictDays"], 3)
        manual = self.run_audit(decisions={now["handoffs"][0]["ID"]: (None, "2024-01-05")})
        self.assertEqual(manual["handoffs"][0]["ManualEnd"], "2024-01-05")
        self.assertFalse(manual["handoffs"][0]["ProposedEnd"])

    def test_same_start_or_reissue_does_not_trigger_retirement(self) -> None:
        a = sample(4)
        b = dict(a)
        b["stop_times.txt"] = a["stop_times.txt"].replace("25:05:00", "25:10:00")
        self.pair(a, b)
        self.assertFalse(any(r["ProposedEnd"] for r in self.run_audit()["handoffs"]))
        b["stop_times.txt"] = a["stop_times.txt"]
        b["calendar_dates.txt"] += "D,20240102,2\n"
        self.pair(a, b)
        self.assertFalse(any(r["ProposedEnd"] for r in self.run_audit()["handoffs"]))

    def test_advisory_dates(self) -> None:
        write_zip(self.root / "a.zip", sample())
        base = self.run_audit()
        r = self.run_audit(
            known_service_change_dates=[
                "2023-01-01",
                date(2024, 1, 1),
                "2024-01-01",
                "2024-01-02",
                "2024-01-04",
                "2024-01-09",
                "2024-01-12",
            ],
            tolerance_days=2,
        )
        self.assertEqual(
            [d["Assessment"] for d in r["service_changes"]],
            [
                "Before archive",
                "Exact start",
                "Exact start",
                "Nearby only",
                "No matching start",
                "Future date",
            ],
        )
        self.assertIn("declared +0d", r["service_changes"][1]["ExactStarts"])
        self.assertIn("trips -2d", r["service_changes"][3]["NearbyStarts"])
        self.assertFalse(r["service_changes"][-1]["NearbyStarts"])
        self.assertEqual(base["timeline"], r["timeline"])
        self.assertEqual(
            check_service_changes(r, ["2024-01-03"], tolerance_days=0)[0]["Assessment"],
            "No matching start",
        )
        self.assertFalse(base["service_changes"])
        self.assertIn("Known service changes", render_report(r))

    def test_competition_and_exclusions(self) -> None:
        write_zip(self.root / "a.zip", sample(4))
        write_zip(self.root / "a2.zip", sample(4))
        write_zip(self.root / "b.zip", sample(2))
        r = self.run_audit(known_service_change_dates=["2024-01-02"])
        (row,) = r["service_changes"]
        self.assertEqual(row["Assessment"], "Competing starts")
        self.assertEqual(row["ExactStarts"].count("trips"), 2)
        chosen, excluded = [i["ID"] for i in r["inventory"]]
        after = self.run_audit(decisions={chosen: ("2024-01-06", None), excluded: None})
        self.assertEqual(
            check_service_changes(after, ["2024-01-02"])[0]["Assessment"], "Exact start"
        )
        self.assertEqual(
            check_service_changes(after, ["2024-01-06"], tolerance_days=0)[0]["Assessment"],
            "No matching start",
        )
        self.assertNotIn(excluded, check_service_changes(after, ["2024-01-02"])[0]["ExactStarts"])

    def test_date_validation(self) -> None:
        for bad in ("2024-01-01", ["2024-02-30"], ["01/02/2024"], [20240101]):
            with self.assertRaises(ValueError):
                self.run_audit(known_service_change_dates=bad)
        with self.assertRaises(ValueError):
            self.run_audit(tolerance_days=-1)

    def test_text_dates_are_optional_and_match_list_and_csv(self) -> None:
        write_zip(self.root / "a.zip", sample())
        days = ["2023-01-01", "2024-01-02", "2024-01-05", "2024-01-11"]
        txt = self.root.parent / "changes.TXT"
        txt.write_bytes(("\ufeff# Calendar\r\n\r\n  " + "  \r\n".join(reversed(days))).encode())
        table = self.root.parent / "changes.csv"
        table.write_text("start_date\n" + "\n".join(days), encoding="utf-8")
        base = self.run_audit()
        self.assertEqual(base["service_changes"], [])
        expected = check_service_changes(base, days)
        self.assertEqual(check_service_changes(base, expected_periods=txt), expected)
        self.assertEqual(check_service_changes(base, expected_periods=table), expected)
        actual = self.run_audit(expected_periods=str(txt))
        self.assertEqual(actual["service_changes"], expected)
        self.assertEqual(actual["daily"], base["daily"])

    def test_text_notes_and_repeated_dates(self) -> None:
        write_zip(self.root / "a.zip", sample())
        txt = self.root.parent / "changes.txt"
        txt.write_text(
            "  # First week\n2024-01-02 # New route\n2024-01-02 # New route\n"
            "2024-01-02 # <Express>\n2024-01-02\n",
            encoding="utf-8",
        )
        result = self.run_audit(
            known_service_change_dates=["2024-01-02", "2024-01-09"], expected_periods=txt
        )
        first, second = result["service_changes"]
        self.assertEqual(first["Note"], "New route | <Express>")
        self.assertEqual(first["Assessment"], "Exact start")
        self.assertEqual(second["Date"], "2024-01-09")
        self.assertIn("&lt;Express&gt;", render_report(result))

    def test_text_file_errors_include_location(self) -> None:
        txt = self.root.parent / "changes.txt"
        for invalid in ["2024-02-30", "06/01/2024", "2024-01-01,2024-01-02"]:
            txt.write_text("# Title\n\n2024-01-01\n" + invalid, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"changes\.txt, line 4.*YYYY-MM-DD"):
                self.run_audit(expected_periods=txt)
        txt.write_text("\n  # No dates yet\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "No dates"):
            self.run_audit(expected_periods=txt)
        self.assertEqual(main(["--folder", str(self.root), "--expected-periods", str(txt)]), 2)

    def test_configured_dates_do_not_change_loose_feed_identity(self) -> None:
        for name, content in sample(2).items():
            (self.root / name).write_text(content, encoding="utf-8")
        original = self.run_audit()["inventory"][0]["SHA256"]
        txt = self.root / "service_changes.txt"
        txt.write_text("2024-01-02\n", encoding="utf-8")
        before = snapshot(self.root)
        result = self.run_audit(expected_periods=txt)
        self.assertEqual(result["inventory"][0]["SHA256"], original)
        with self.assertLogs("gtfs_archive_audit", level="INFO") as logs:
            code = main(["--folder", str(self.root), "--expected-periods", str(txt), "--details"])
        self.assertEqual(code, 0)
        self.assertIn("2024-01-02 Exact start", "\n".join(logs.output))
        self.assertEqual(before, snapshot(self.root))

    def test_csv(self) -> None:
        write_zip(self.root / "a.zip", sample())
        f = self.root.parent / "input.csv"
        f.write_text(
            "start_date,feed_version,note,source\n2024-01-02,V1,<hello>,example\n",
            encoding="utf-8-sig",
        )
        r = self.run_audit(known_service_change_dates=["2024-01-02"], expected_periods=f)
        (row,) = r["service_changes"]
        self.assertIn("V1", row["VersionMatches"])
        self.assertIn("&lt;hello&gt;", render_report(r))
        out = export_reports(r, self.root.parent / "out")
        self.assertTrue((out / "service_changes.csv").exists())
        self.assertTrue((out / "audit_runlog.txt").exists())
        f.write_text("start_date\n2020-01-01\n2020-01-01\n")
        with self.assertRaises(ValueError):
            self.run_audit(expected_periods=f)
        f.write_text("start\n2020-01-01\n")
        with self.assertRaises(ValueError):
            self.run_audit(expected_periods=f)

    def test_agency_isolation_and_clock(self) -> None:
        first = sample(2)
        first["agency.txt"] = "agency_id,agency_name,agency_timezone\na,County Bus,Asia/Tokyo\n"
        second = dict(first)
        second["agency.txt"] = first["agency.txt"].replace("County Bus", "County Bus North")
        write_zip(self.root / "a.zip", first)
        write_zip(self.root / "b.zip", second)
        mixed = self.run_audit()
        self.assertFalse(mixed["comparisons"])
        self.assertFalse(mixed["timeline"])
        self.assertIn("Multiple systems", mixed["selection_issue"])
        one = audit_gtfs(self.root, agency_names=["COUNTY Bus"], verbose=False)
        self.assertEqual([r["Status"] for r in one["inventory"]].count("Candidate"), 1)
        self.assertEqual(one["system"], "County Bus")
        self.assertTrue(one["clock"] == "Asia/Tokyo" or "local clock" in one["clock"])
        self.assertFalse(one["selection_issue"])
        self.assertTrue(self.run_audit(agency_names=["Absent"])["selection_issue"])

    def test_multiagency(self) -> None:
        a = sample(2)
        a["agency.txt"] += "b,River Ferry,https://example.org\n"
        a["routes.txt"] += "b,T,101\n"
        a["trips.txt"] = a["trips.txt"].replace("x1,R", "x1,T")
        write_zip(self.root / "regional.zip", a)
        r = self.run_audit(agency_names=["River Ferry", "Town Transit"])
        self.assertEqual(r["inventory"][0]["Status"], "Candidate")
        self.assertIn("river ferry / 101", r["inventory"][0]["RouteNames"])
        self.assertFalse(self.run_audit(agency_names=["Town Transit"])["timeline"])

    def test_review_only_and_cutoff(self) -> None:
        write_zip(self.root / "draft.zip", sample())
        r = self.run_audit(known_service_change_dates=["2024-01-02"])
        self.assertEqual(r["service_changes"][0]["Assessment"], "Review only")
        before = self.run_audit(as_of="2024-01-01", known_service_change_dates=["2024-01-01"])
        self.assertFalse(before["service_changes"][0]["ReviewOnly"])

    def test_calendar_overrun_and_leftover_exceptions(self) -> None:
        a = sample()
        a["calendar.txt"] = a["calendar.txt"].replace("20240114", "20250114")
        a["calendar_dates.txt"] += "D,20240118,1\nD,20240122,2\n"
        write_zip(self.root / "update.zip", a)
        r = self.run_audit()
        rows = r["disagreements"]
        self.assertEqual([row["Check"] for row in rows], ["Date mismatch"] * 2 + ["Coverage gap"])
        self.assertEqual(rows[0]["File"], "update.zip")
        self.assertIn("calendar.txt reaches 2025-01-14", rows[0]["Evidence"])
        self.assertIn("feed_end_date", rows[0]["NextStep"])
        self.assertIn("2 exceptions after", rows[1]["Evidence"])
        self.assertIn("2024-01-18", rows[1]["Evidence"])
        self.assertNotIn("2030", str(rows))  # Ignore the unused weekly service.

    def test_schedule_checks_use_effective_dates_and_source_names(self) -> None:
        for name, n in (("A", 1), ("B", 3)):
            folder = self.root / name
            folder.mkdir()
            write_zip(folder / "feed.zip", sample(n))
        r = self.run_audit()
        row = r["disagreements"][0]
        self.assertEqual(row["Check"], "Schedule conflict")
        self.assertEqual({row["File"], row["OtherFile"]}, {str(Path(x) / "feed.zip") for x in "AB"})
        self.assertIn("Route 101", row["Evidence"])
        self.assertEqual(
            (row["FirstDate"], row["LastDate"], row["Days"]), ("2024-01-02", "2024-01-10", 8)
        )
        a, b = row["ID"], row["OtherID"]
        narrowed = self.run_audit(decisions={a: ("2024-01-08", None)})
        self.assertEqual(narrowed["disagreements"][0]["Days"], 3)
        self.assertEqual(narrowed["comparisons"][0]["ConflictDays"], 8)
        for options in ({b: None}, {a: (None, "2024-01-05"), b: ("2024-01-06", None)}):
            r = self.run_audit(decisions=options)
            self.assertNotIn("Schedule conflict", [item["Check"] for item in r["disagreements"]])

    def test_equal_counts_and_three_way_conflict(self) -> None:
        a = sample()
        b = dict(a)
        b["feed_info.txt"] = a["feed_info.txt"].replace("V1", "V2")
        self.pair(a, b)
        b["stop_times.txt"] = a["stop_times.txt"].replace("25:05", "25:06")
        write_zip(self.root / "new.zip", b)
        checks = self.run_audit()["disagreements"]
        conflicts = [r for r in checks if r["Check"] == "Schedule conflict"]
        self.assertEqual(len(conflicts), 2)
        for row in conflicts:
            self.assertIn("new.zip", [row["File"], row["OtherFile"]])
            self.assertIn("equal counts", row["Evidence"])

    def test_clean_summary_and_empty_disagreements_export(self) -> None:
        a = sample()
        a["calendar_dates.txt"] += "D,20240107,1\n"
        write_zip(self.root / "clean.zip", a)
        write_zip(self.root / "copy.zip", a)
        r = self.run_audit()
        self.assertFalse(r["disagreements"])
        view = render_report(r)
        self.assertIn("No file or schedule disagreements", view)
        self.assertIn("<details><summary>Feed inventory", view)
        self.assertIn("Exact copies (1)", view)
        out = export_reports(r, self.root.parent / "out")
        with (out / "disagreements.csv").open(encoding="utf-8-sig") as f:
            rows = csv.DictReader(f)
            self.assertIn("File", rows.fieldnames or [])
            self.assertEqual(list(rows), [])

    def test_nested_copy_escaped_paths_and_date_clues(self) -> None:
        write_zip(self.root / "a.zip", sample())
        write_zip(self.root / "b.zip", sample(), "inner/<bad>/")
        r = self.run_audit(known_service_change_dates=["2024-01-03"])
        dates, gap, wrapped = r["disagreements"]
        self.assertEqual((dates["Check"], dates["File"]), ("Service change", "a.zip"))
        self.assertIn("2024-01-03", dates["Evidence"])
        self.assertEqual((gap["Check"], gap["FirstDate"]), ("Coverage gap", "2024-01-07"))
        self.assertEqual(wrapped["File"], "b.zip!/inner/<bad>/")
        self.assertEqual(wrapped["ID"], dates["ID"])
        page = render_report(r)
        self.assertNotIn("<bad>", page)
        self.assertIn("b.zip!/inner/&lt;bad&gt;/", page)

    def test_no_start_points_to_current_file_without_future_conflicts(self) -> None:
        a = sample()
        b = dict(a)
        b["calendar_dates.txt"] += "E,20240111,1\n"
        b["trips.txt"] += "extra,R,E,0\n"
        b["stop_times.txt"] += "extra,S,1,10:00:00,10:00:00\nextra,T,2,11:00:00,11:00:00\n"
        self.pair(a, b)
        r = self.run_audit(known_service_change_dates=["2024-01-09"], tolerance_days=0)
        self.assertFalse(any(row["Check"] == "Schedule conflict" for row in r["disagreements"]))
        change = next(row for row in r["disagreements"] if row["Check"] == "Service change")
        self.assertEqual({change["File"], change["OtherFile"]}, {"a.zip", "b.zip"})
        self.assertIn("2024-01-09", change["Evidence"])
        self.assertEqual(r["comparisons"][0]["FutureDifferenceDays"], 1)

    def test_compact_cli_and_full_opt_in_log(self) -> None:
        for i in range(7):
            (self.root / f"bad{i}.zip").write_bytes(b"invalid")
        write_zip(self.root / "town.zip", sample())
        args = ["--folder", str(self.root), "--as-of", "2024-01-10"]
        before = snapshot(self.root)
        with self.assertLogs("gtfs_archive_audit", level="INFO") as log:
            self.assertEqual(main(args), 0)
        self.assertEqual(sum("Read issue |" in msg for msg in log.output), 5)
        self.assertTrue(any("more checks" in msg for msg in log.output))
        self.assertFalse(any("Schedule comparisons" in msg for msg in log.output))
        self.assertEqual(list(self.root.parent.iterdir()), [self.root])
        out = self.root.parent / "reports"
        with self.assertLogs("gtfs_archive_audit", level="INFO") as log:
            self.assertEqual(main([*args, "--details", "--export", str(out)]), 0)
        self.assertEqual(sum("Read issue |" in msg for msg in log.output), 7)
        saved = next(out.iterdir())
        self.assertIn("bad6.zip", (saved / "audit_runlog.txt").read_text(encoding="utf-8"))
        self.assertIn("Show 3 more checks", (saved / "index.html").read_text(encoding="utf-8"))
        with (saved / "disagreements.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 8)
        self.assertEqual(snapshot(self.root), before)

    def test_cli(self) -> None:
        self.assertEqual(main([]), 2)
        write_zip(self.root / "a.zip", sample(1))
        old = snapshot(self.root)
        self.assertEqual(
            main(
                [
                    "--folder",
                    str(self.root),
                    "--agency",
                    "Town Transit",
                    "--change-date",
                    "2024-01-02",
                    "--change-date",
                    "2024-01-03",
                ]
            ),
            0,
        )
        self.assertEqual(main(["--folder", str(self.root), "--change-date", "bad"]), 2)
        self.assertEqual(snapshot(self.root), old)


if __name__ == "__main__":
    unittest.main()
