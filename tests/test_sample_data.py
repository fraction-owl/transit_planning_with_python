"""Check the files in sample_data/ against their tests/fixtures/ originals and their readers.

sample_data/ holds copies of the mock DC fixtures, and example settings files, for users to
try scripts on. Script tests read tests/fixtures/, not sample_data/, so this module is the
only test of the sample files: a regenerated fixture that isn't copied again, or an example
file its script can no longer read, fails here and nowhere else.
"""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

import scripts.ridership_tools.ntd_monthly_trends_export as ntd_trends

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DATA = REPO_ROOT / "sample_data"
FIXTURES = REPO_ROOT / "tests" / "fixtures"
HISTORICAL_DIR = SAMPLE_DATA / "gtfs" / "historical"

# sample_data/ copy -> tests/fixtures/ original
COPIES = {
    "gtfs/current/dc_2026.zip": "mock_gtfs_dc.zip",
    "tods/tods_current.zip": "mock_tods_dc.zip",
    "tides/stop_visits.csv": "stop_visits.csv",
    "tides/trips_performed.csv": "trips_performed.csv",
}
# Each sample_data/gtfs/historical/<edition>.zip holds the <edition>/ folder of this
# archive. Its last edition, dc_2026, is the current feed and is not repeated there.
ARCHIVE = "mock_gtfs_dc_archive.zip"
HISTORICAL = ("dc_2024", "dc_2025")
# sample_data/ntd/ holds the workbooks of this fixture.
NTD_DIR = SAMPLE_DATA / "ntd"
NTD_ZIP = "mock_ntd_dc.zip"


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


def test_ntd_folder_holds_the_fixture_workbooks() -> None:
    assert sorted(p.name for p in NTD_DIR.iterdir()) == sorted(_ntd_workbooks())


def test_ntd_workbooks_match_fixture() -> None:
    for name, data in _ntd_workbooks().items():
        assert (NTD_DIR / name).read_bytes() == data, (
            f"sample_data/ntd/{name} differs from tests/fixtures/{NTD_ZIP}; "
            f"extract the fixture's workbooks over it again."
        )


def test_ntd_trends_export_reads_every_sample_workbook(tmp_path: Path) -> None:
    scan = ntd_trends.discover_workbooks(NTD_DIR)
    assert sorted(path.name for path in scan.workbooks.values()) == sorted(_ntd_workbooks())
    assert scan.skipped == []
    with (
        patch.object(ntd_trends, "DATA_ROOT", NTD_DIR),
        patch.object(ntd_trends, "OUTPUT_ROOT", tmp_path / "out"),
        patch.object(ntd_trends, "ROUTES", []),
    ):
        assert ntd_trends.main() == 0
    # The default decline settings catch the drop seeded on route 10.
    flags = (tmp_path / "out" / "NegativeTrendFlags.txt").read_text(encoding="utf-8")
    assert "Route DC_R10:" in flags
