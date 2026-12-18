"""Run both GTFS join-mode fixtures against the existing stop-usage CSV.

    python dev_tools/run_stop_upgrade_fixture_demo.py --output-dir ./stop_upgrade_demo

This harness is not a replacement for stop_upgrades_flagger.py. It sets that
script's existing module configuration for two repeatable example runs.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/facilities_tools"))

import stop_upgrades_flagger as flagger  # noqa: E402


def run(output_dir: Path) -> None:
    """Run the flagger once per join field, writing outputs under ``output_dir``."""
    usage = ROOT / "tests/fixtures/avl_apc_exports/stop_usage_by_stop_id_sample.csv"
    fixtures = ROOT / "tests/fixtures/stop_upgrades_join_modes"
    for join_field in ("stop_code", "stop_id"):
        folder = output_dir / join_field
        options = {
            "RIDERSHIP_PATH": usage,
            "RIDERSHIP_SHEET": 0,
            "RIDERSHIP_FIELD": "XBOARDINGS",
            "STOP_ID_FIELD": "STOP_ID",
            "RIDERSHIP_METRIC": "average_weekday_boardings",
            "AMENITIES_PATH": None,
            "AMENITY_JOIN_FIELD": join_field,
            "GTFS_PATH": fixtures / f"gtfs_{join_field}_join.zip",
            "STANDARDS_PATH": None,
            "AGGREGATE_BY_STOP": "auto",
            "OUTPUT_FOLDER": folder,
            "TXT_LOG_PATH": folder / "stops_needing_improvement.txt",
        }
        with patch.multiple(flagger, **options):
            code = flagger.main()
        if code:
            raise RuntimeError(f"stop_upgrades_flagger failed for {join_field}: exit {code}")
        print(f"{join_field}: {folder / 'stops_needing_improvement.xlsx'}")


def main() -> None:
    """Parse ``--output-dir`` and run both join-mode examples."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("stop_upgrade_demo"),
        help="Directory in which to create stop_code/ and stop_id/ outputs",
    )
    args = parser.parse_args()
    run(args.output_dir)


if __name__ == "__main__":
    main()
