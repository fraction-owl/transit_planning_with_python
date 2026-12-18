"""Exercise stop_upgrades_flagger with real-format AVL/APC and GTFS fixtures.

The normal integration tests run when this file is copied into the repository.
Standalone fixture validation remains runnable before it is copied there.
"""

from __future__ import annotations

import csv
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/stop_upgrades_join_modes"
SOURCE = ROOT / "tests/fixtures/avl_apc_exports/stop_usage_by_stop_id_sample.csv"
MODES = ("stop_code", "stop_id")

sys.path.insert(0, str(ROOT / "scripts/facilities_tools"))
try:
    import stop_upgrades_flagger as target  # noqa: E402
except ModuleNotFoundError as exc:
    if exc.name != "stop_upgrades_flagger":
        raise
    target = None


def _load_table(path: Path, name: str) -> pd.DataFrame:
    with zipfile.ZipFile(path) as archive:
        with archive.open(name) as stream:
            return pd.read_csv(stream, dtype=str).fillna("")


def _feed(mode: str) -> Path:
    return FIXTURES / f"gtfs_{mode}_join.zip"


def _source_ids() -> list[str]:
    with SOURCE.open("r", encoding="utf-8-sig", newline="") as stream:
        return [row["STOP_ID"] for row in csv.DictReader(stream)]


@pytest.mark.parametrize("mode", MODES)
def test_feed_contains_valid_gtfs_references(mode: str) -> None:
    feed = _feed(mode)
    with zipfile.ZipFile(feed) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {
            "agency.txt",
            "calendar.txt",
            "routes.txt",
            "trips.txt",
            "stops.txt",
            "stop_times.txt",
            "stop_amenities.txt",
        }

    stops = _load_table(feed, "stops.txt")
    usage = _load_table(feed, "stop_times.txt")
    amenities = _load_table(feed, "stop_amenities.txt")
    assert len(stops) == 6
    assert stops["stop_id"].is_unique
    assert stops["stop_code"].is_unique
    assert set(usage["stop_id"]) <= set(stops["stop_id"])
    assert set(amenities["stop_id"]) <= set(stops["stop_id"])
    assert not amenities.duplicated(["stop_id", "amenity_type"]).any()
    assert set(amenities["amenity_status"]) <= {"0", "1", "2", "3"}
    assert set(stops[mode]) == set(_source_ids()) | {"9000"}


def test_wrong_field_produces_plausible_but_incorrect_matches() -> None:
    ids = set(_source_ids())
    for mode in MODES:
        stops = _load_table(_feed(mode), "stops.txt").set_index(mode)
        other = "stop_id" if mode == "stop_code" else "stop_code"
        # Both key columns contain the same values, so a wrong join is not
        # detectable solely by checking for missing IDs.
        assert set(stops.index) == ids | {"9000"}
        assert set(stops[other]) == ids | {"9000"}
        assert (stops.loc[list(ids), other] != stops.loc[list(ids)].index).all()

        amenities = _load_table(_feed(mode), "stop_amenities.txt")
        seating = amenities.loc[amenities["amenity_type"] == "seating"].set_index("stop_id")
        correct_gtfs_id = "5572" if mode == "stop_id" else stops.loc["5572", "stop_id"]
        wrong_gtfs_id = (
            "5572"
            if other == "stop_id"
            else _load_table(_feed(mode), "stops.txt").set_index(other).loc["5572", "stop_id"]
        )
        assert seating.loc[correct_gtfs_id, "amenity_status"] == "2"
        assert seating.loc[wrong_gtfs_id, "amenity_status"] == "1"


def test_zip_files_are_deterministically_generated(tmp_path: Path) -> None:
    sys.path.insert(0, str(ROOT / "dev_tools"))
    from generate_stop_upgrade_join_fixtures import generate_feeds

    generate_feeds(tmp_path)
    for mode in MODES:
        assert (tmp_path / _feed(mode).name).read_bytes() == _feed(mode).read_bytes()


def _run_flagger(
    tmp_path: Path, mode: str, join_field: str | None = None
) -> dict[str, pd.DataFrame]:
    if target is None:
        pytest.skip("Full integration tests require scripts/facilities_tools from the repository")
    output = tmp_path / "outputs"
    options = {
        "RIDERSHIP_PATH": SOURCE,
        "RIDERSHIP_SHEET": 0,
        "RIDERSHIP_FIELD": "XBOARDINGS",
        "STOP_ID_FIELD": "STOP_ID",
        # The fixture interprets XBOARDINGS as weekday-average boardings.
        # That assumption is NOT verified for the real source export.
        "RIDERSHIP_METRIC": "average_weekday_boardings",
        "AMENITIES_PATH": None,
        "AMENITY_JOIN_FIELD": join_field or mode,
        "GTFS_PATH": _feed(mode),
        "STANDARDS_PATH": None,
        "AGGREGATE_BY_STOP": "auto",
        "OUTPUT_FOLDER": output,
        "TXT_LOG_PATH": output / "stops_needing_improvement.txt",
    }
    with patch.multiple(target, **options):
        result = target.main()
    assert result == 0
    return pd.read_excel(output / "stops_needing_improvement.xlsx", sheet_name=None, dtype=str)


@pytest.mark.parametrize("mode", MODES)
def test_real_usage_fixture_end_to_end(tmp_path: Path, mode: str) -> None:
    sheets = _run_flagger(tmp_path, mode)
    all_flags = sheets["All Flags"].set_index("STOP_ID")
    assert set(all_flags.index) == set(_source_ids())
    assert all_flags.index.is_unique
    expected = pd.read_csv(FIXTURES / "expected_flags.csv", dtype=str).set_index("STOP_ID")
    pd.testing.assert_frame_equal(all_flags[expected.columns].sort_index(), expected.sort_index())
    assert float(all_flags.loc["5572", "XBOARDINGS"]) == pytest.approx(12.3541664214573)
    assert all_flags.loc["5572", "BENCH_STATUS"] == "absent"
    assert all_flags.loc["5572", "TRASHCAN_STATUS"] == "nearby"
    assert all_flags.loc["5572", "FLAG_BENCH"] == "True"
    assert all_flags.loc["5572", "REVIEW_TRASHCAN"] == "True"
    assert all_flags.loc["5572", "FLAG_SHELTER"] == "False"
    assert set(all_flags["PAD_DECISION"]) == {"not_evaluated"}
    assert sheets["Bench"]["STOP_ID"].tolist() == ["5572"]
    assert sheets["Missing Ridership"]["STOP_ID"].tolist() == ["9000"]
    assert sheets["Inventory Issues"].empty


def test_correct_join_modes_agree_on_decisions(tmp_path: Path) -> None:
    by_code = _run_flagger(tmp_path / "a", "stop_code")["All Flags"].set_index("STOP_ID")
    by_id = _run_flagger(tmp_path / "b", "stop_id")["All Flags"].set_index("STOP_ID")
    fields = [
        "SHELTER_STATUS",
        "BENCH_STATUS",
        "TRASHCAN_STATUS",
        "FLAG_SHELTER",
        "FLAG_BENCH",
        "FLAG_TRASHCAN",
        "REVIEW_SHELTER",
        "REVIEW_BENCH",
        "REVIEW_TRASHCAN",
        "NEEDS_IMPROVEMENT",
        "NEEDS_REVIEW",
    ]
    pd.testing.assert_frame_equal(by_code[fields], by_id[fields])


@pytest.mark.parametrize("mode", MODES)
def test_wrong_key_changes_the_result(tmp_path: Path, mode: str) -> None:
    correct = _run_flagger(tmp_path / "correct", mode)["All Flags"].set_index("STOP_ID")
    other = "stop_id" if mode == "stop_code" else "stop_code"
    wrong = _run_flagger(tmp_path / "wrong", mode, join_field=other)["All Flags"].set_index(
        "STOP_ID"
    )
    # This is exactly the failure the paired fixtures are intended to catch:
    # the wrong key reports bench-present for the sole qualifying stop.
    assert correct.loc["5572", "FLAG_BENCH"] == "True"
    assert wrong.loc["5572", "FLAG_BENCH"] == "False"
