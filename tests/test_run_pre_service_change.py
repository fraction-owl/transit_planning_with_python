"""Exercise both GTFS tools through the pre-check command."""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "run_pre_service_change.py"


class PreCheckTest(unittest.TestCase):
    def test_inventory_change(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, last in (("current", "02"), ("proposal", "03")):
                feed = root / name
                feed.mkdir()
                tables = {
                    "routes": "route_id,route_short_name,route_long_name,route_type\nR,1,Main,3",
                    "trips": "route_id,service_id,trip_id,direction_id\nR,S,T,0",
                    "stops": "stop_id,stop_name,stop_lat,stop_lon\n01,A,38,-77\n"
                    f"{last},B,38.1,-77",
                    "stop_times": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                    f"T,08:00:00,08:00:00,01,1\nT,08:10:00,08:10:00,{last},2",
                    "calendar": "service_id,monday,tuesday,wednesday,thursday,friday,"
                    "saturday,sunday,start_date,end_date\nS,1,1,1,1,1,0,0,20260101,20261231",
                }
                for table, data in tables.items():
                    (feed / f"{table}.txt").write_text(data, encoding="utf-8")
            command = [
                sys.executable, str(RUNNER), "--before", "current",
                "--after", "proposal", "--out", "review",
            ]
            subprocess.run(command, cwd=root, check=True)
            output = root / "review"
            review = (output / "review.md").read_text(encoding="utf-8")
            self.assertIn("Removed 1", review)
            self.assertIn("Added 1", review.split("## Routes")[0])
            links = re.findall(r"\]\(([^)]+)\)", review)
            self.assertEqual(len(links), 2)
            for link in links:
                self.assertTrue((output / link).is_file())
            self.assertNotEqual(subprocess.run(command, cwd=root, check=False).returncode, 0)
