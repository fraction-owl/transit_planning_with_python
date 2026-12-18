"""Check the files in sample_data/ against their tests/fixtures/ originals and their readers.

sample_data/ holds copies of the mock DC fixtures, and example settings files, for users to
try scripts on. Script tests read tests/fixtures/, not sample_data/, so this module is the
only test of the sample files: a regenerated fixture that isn't copied again, or an example
file its script can no longer read, fails here and nowhere else.
"""

from __future__ import annotations

import hashlib
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

import scripts.ridership_tools.ntd_monthly_summary as ntd_summary

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DATA = REPO_ROOT / "sample_data"
FIXTURES = REPO_ROOT / "tests" / "fixtures"
HISTORICAL_DIR = SAMPLE_DATA / "gtfs" / "historical"

# sample_data/ copy -> tests/fixtures/ original
COPIES = {
    "gtfs/current/dc_2026.zip": "gtfs/mock_gtfs_dc.zip",
    "tods/tods_current.zip": "tods/mock_tods_dc.zip",
    "tides/stop_visits.csv": "tides/stop_visits.csv",
    "tides/trips_performed.csv": "tides/trips_performed.csv",
}
# Each sample_data/gtfs/historical/<edition>.zip holds the <edition>/ folder of this
# archive. Its last edition, dc_2026, is the current feed and is not repeated there.
ARCHIVE = "gtfs/mock_gtfs_dc_archive.zip"
HISTORICAL = ("dc_2024", "dc_2025")
# sample_data/ntd/ holds the workbooks of this fixture, plus a settings file.
NTD_DIR = SAMPLE_DATA / "ntd"
NTD_ZIP = "ntd/mock_ntd_dc.zip"
NTD_CONFIG = NTD_DIR / "ntd_monthly_config_example.txt"


@pytest.mark.parametrize(("copy", "original"), COPIES.items())
def test_sample_copy_matches_fixture(copy: str, original: str) -> None:
    copy_path = SAMPLE_DATA / copy
    original_path = FIXTURES / original
    assert copy_path.read_bytes() == original_path.read_bytes(), (
        f"sample_data/{copy} differs from tests/fixtures/{original}; "
        f"copy the fixture over it again."
    )


def test_historical_folder_holds_only_the_listed_editions() -> None:
    assert sorted(p.name for p in HISTORICAL_DIR.iterdir()) == [f"{e}.zip" for e in HISTORICAL]


def _member_digests(zip_path: Path, prefix: str = "") -> dict[str, str]:
    """Map each file in a ZIP (under *prefix*) to the SHA-256 of its bytes."""
    with zipfile.ZipFile(zip_path) as archive:
        return {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if name.startswith(prefix) and not name.endswith("/")
        }


@pytest.mark.parametrize("edition", HISTORICAL)
def test_historical_feed_matches_archive_edition(edition: str) -> None:
    expected = _member_digests(FIXTURES / ARCHIVE, f"{edition}/")
    assert expected, f"tests/fixtures/{ARCHIVE} has no {edition}/ folder"
    assert _member_digests(HISTORICAL_DIR / f"{edition}.zip") == expected, (
        f"sample_data/gtfs/historical/{edition}.zip differs from the {edition}/ folder of "
        f"tests/fixtures/{ARCHIVE}; zip that folder, folder included, over it again."
    )


def _ntd_workbooks() -> dict[str, bytes]:
    with zipfile.ZipFile(FIXTURES / NTD_ZIP) as archive:
        return {Path(n).name: archive.read(n) for n in archive.namelist() if not n.endswith("/")}


def test_ntd_folder_holds_the_fixture_workbooks_and_settings() -> None:
    expected = sorted([*_ntd_workbooks(), NTD_CONFIG.name])
    assert sorted(p.name for p in NTD_DIR.iterdir()) == expected


def test_ntd_workbooks_match_fixture() -> None:
    for name, data in _ntd_workbooks().items():
        assert (NTD_DIR / name).read_bytes() == data, (
            f"sample_data/ntd/{name} differs from tests/fixtures/{NTD_ZIP}; "
            f"extract the fixture's workbooks over it again."
        )


def test_ntd_settings_example_runs_the_summary_on_every_workbook(tmp_path: Path) -> None:
    config = ntd_summary.load_config(NTD_CONFIG)
    assert config.data_root.resolve() == NTD_DIR.resolve()
    assert sorted(spec.filename for spec in config.periods.values()) == sorted(_ntd_workbooks())
    assert ntd_summary.run_analysis(replace(config, output_dir=tmp_path / "out")) == 0
    # The sample's [trend] settings catch the drop seeded on route 10.
    flags = (tmp_path / "out" / "NegativeTrendFlags.txt").read_text(encoding="utf-8")
    assert "Route DC_R10:" in flags
