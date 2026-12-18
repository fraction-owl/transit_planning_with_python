"""Unit tests for utils/stop_amenities_helpers.py (proposed GTFS stop_amenities.txt)."""

from __future__ import annotations

import importlib
import math
import shutil
import zipfile
from pathlib import Path

import pandas as pd
import pytest

from utils.stop_amenities_helpers import (
    RECOGNIZED_AMENITY_TYPES,
    load_stop_standards,
    locate_stop_amenities,
    read_stop_amenities,
    resolve_stop_amenities,
    stop_amenities_by_key,
    widen_stop_amenities,
)

FIXTURE = Path("tests/fixtures/stop_amenities")
GTFS = Path("tests/fixtures/gtfs_basic")
FIELDS = {"shelter": "SHELTER", "seating": "BENCH", "waste-containers": "TRASHCAN"}
DEFAULTS = {
    "ridership_metric": "average_weekday_boardings",
    "shelter_min_boardings": 25,
    "seating_min_boardings": 10,
    "waste_containers_min_boardings": 10,
}


def _stops(rows: list[tuple[str, str, str, str]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["stop_id", "stop_code", "location_type", "parent_station"])


def _records(path: Path, body: str) -> pd.DataFrame:
    path.write_text("stop_id,amenity_type,amenity_status\n" + body, encoding="utf-8")
    records, issues = read_stop_amenities(path)
    assert issues.empty
    return records


# ---------------------------------------------------------------------------
# locate_stop_amenities
# ---------------------------------------------------------------------------


def test_locate_detects_layout_of_explicit_files(tmp_path: Path) -> None:
    assert locate_stop_amenities(FIXTURE / "stop_amenities.txt", None)[0] == "long"
    assert locate_stop_amenities(FIXTURE / "expected_legacy.csv", None)[0] == "wide"
    workbook = tmp_path / "amenities.xlsx"
    workbook.write_bytes(b"")
    assert locate_stop_amenities(workbook, None)[0] == "wide"


def test_locate_explicit_file_takes_precedence_over_feed(tmp_path: Path) -> None:
    feed = tmp_path / "feed"
    shutil.copytree(GTFS, feed)
    shutil.copy(FIXTURE / "stop_amenities.txt", feed / "stop_amenities.txt")
    layout, path, label = locate_stop_amenities(FIXTURE / "expected_legacy.csv", feed)
    assert (layout, path) == ("wide", FIXTURE / "expected_legacy.csv")
    layout, path, label = locate_stop_amenities(None, feed)
    assert (layout, path) == ("long", feed)
    assert "GTFS feed" in label


def test_locate_missing_explicit_file_falls_back_to_feed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    feed = tmp_path / "feed"
    shutil.copytree(GTFS, feed)
    assert locate_stop_amenities(tmp_path / "missing.csv", feed) == ("", None, "none")
    assert "was not found" in caplog.text
    shutil.copy(FIXTURE / "stop_amenities.txt", feed / "stop_amenities.txt")
    assert locate_stop_amenities(tmp_path / "missing.csv", feed)[:2] == ("long", feed)


def test_locate_finds_file_in_wrapped_zip_and_rejects_two_copies(tmp_path: Path) -> None:
    archive = tmp_path / "feed.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(FIXTURE / "stop_amenities.txt", "wrapper/stop_amenities.txt")
    assert locate_stop_amenities(None, archive)[:2] == ("long", archive)
    with zipfile.ZipFile(archive, "a") as z:
        z.write(FIXTURE / "stop_amenities.txt", "other/stop_amenities.txt")
    with pytest.raises(ValueError, match="2 copies"):
        locate_stop_amenities(None, archive)


# ---------------------------------------------------------------------------
# read_stop_amenities
# ---------------------------------------------------------------------------


def test_read_keeps_text_ids_and_line_numbers(tmp_path: Path) -> None:
    path = tmp_path / "stop_amenities.txt"
    path.write_text(
        "\ufeffstop_id , amenity_type,amenity_status\n 0042 , Shelter ,1\nNA,seating,\n",
        encoding="utf-8",
    )
    records, issues = read_stop_amenities(path)
    assert issues.empty
    assert records.to_dict("records") == [
        {"line": 2, "stop_id": "0042", "amenity_type": "shelter", "amenity_status": "1"},
        {"line": 3, "stop_id": "NA", "amenity_type": "seating", "amenity_status": ""},
    ]


def test_read_reports_wrong_column_count_by_line(tmp_path: Path) -> None:
    path = tmp_path / "stop_amenities.txt"
    path.write_text(
        "stop_id,amenity_type,amenity_status\nS1,shelter,1\nS2,shelter\nS3,shelter,1,extra\n"
    )
    records, issues = read_stop_amenities(path)
    assert records["stop_id"].tolist() == ["S1"]
    assert issues[["line", "stop_id", "issue"]].to_numpy().tolist() == [
        [3, "S2", "wrong_column_count"],
        [4, "S3", "wrong_column_count"],
    ]


def test_read_requires_columns(tmp_path: Path) -> None:
    path = tmp_path / "stop_amenities.txt"
    path.write_text("stop_id,amenity_type\nS1,shelter\n")
    with pytest.raises(ValueError, match="amenity_status"):
        read_stop_amenities(path)


def test_read_file_folder_and_zip_give_same_records(tmp_path: Path) -> None:
    feed = tmp_path / "feed"
    feed.mkdir()
    shutil.copy(FIXTURE / "stop_amenities.txt", feed / "stop_amenities.txt")
    archive = tmp_path / "feed.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(FIXTURE / "stop_amenities.txt", "wrapper/stop_amenities.txt")
    direct = read_stop_amenities(FIXTURE / "stop_amenities.txt")[0]
    pd.testing.assert_frame_equal(direct, read_stop_amenities(feed)[0])
    pd.testing.assert_frame_equal(direct, read_stop_amenities(archive)[0])


# ---------------------------------------------------------------------------
# resolve_stop_amenities
# ---------------------------------------------------------------------------


def test_resolve_decodes_draft_statuses() -> None:
    records = read_stop_amenities(FIXTURE / "stop_amenities.txt")[0]
    stops = pd.read_csv(GTFS / "stops.txt", dtype=str, keep_default_na=False)
    resolved, issues = resolve_stop_amenities(records, stops)
    assert issues.empty
    shelter = resolved[resolved["amenity_type"].eq("shelter")].set_index("stop_id")
    assert shelter["status"].to_dict() == {
        "S1": "present",
        "S2": "absent",
        "S3": "absent",
        "S4": "unknown",
        "S5": "nearby",
        "S6": "unknown",
        "S7": "present",
        "S8": "present",
        "S9": "absent",
    }
    assert shelter.loc["S6", "raw_status"] == ""
    assert "lighting" in set(resolved["amenity_type"])


def test_resolve_reports_bad_rows_with_line_numbers(tmp_path: Path) -> None:
    records = _records(
        tmp_path / "a.txt",
        "S1,shelter,7\n1001,shelter,1\n,shelter,1\nS2,,1\nS3,shelter,1\nS3,shelter,1\n"
        "S4,shelter,1\nS4,shelter,2\n",
    )
    stops = _stops(
        [("S1", "1001", "", ""), ("S2", "", "", ""), ("S3", "", "", ""), ("S4", "", "", "")]
    )
    resolved, issues = resolve_stop_amenities(records, stops)
    found = {(row["line"], row["issue"]) for row in issues.to_dict("records")}
    assert found == {
        (2, "invalid_status"),
        (3, "orphan_stop_id"),
        (4, "blank_stop_id"),
        (5, "blank_amenity_type"),
        (6, "duplicate"),
        (7, "duplicate"),
        (8, "duplicate"),
        (9, "duplicate"),
    }
    orphan = issues[issues["issue"].eq("orphan_stop_id")].iloc[0]
    assert "stop_code of S1" in orphan["detail"]
    status = resolved.set_index("stop_id")["status"].to_dict()
    assert status == {"S1": "unknown", "S3": "present", "S4": "conflicting"}
    assert resolved.set_index("stop_id").loc["S4", "raw_status"] == "1|2"


def test_station_records_apply_to_child_stops(tmp_path: Path) -> None:
    stops = _stops(
        [
            ("ST", "", "1", ""),
            ("P1", "11", "0", "ST"),
            ("P2", "12", "", "ST"),
            ("E1", "", "2", "ST"),
            ("X", "13", "0", ""),
        ]
    )
    records = _records(tmp_path / "a.txt", "ST,shelter,1\nST,lighting,1\nP2,shelter,2\n")
    resolved, issues = resolve_stop_amenities(records, stops)
    by_stop = resolved.set_index(["stop_id", "amenity_type"])
    assert by_stop.loc[("P1", "shelter"), "status"] == "present"
    assert by_stop.loc[("P1", "shelter"), "source"] == "station ST"
    # The station and the child disagree: neither record is chosen.
    assert by_stop.loc[("P2", "shelter"), "status"] == "conflicting"
    assert by_stop.loc[("P2", "shelter"), "source"] == "stop + station ST"
    assert by_stop.loc[("P2", "shelter"), "raw_status"] == "2 (station ST: 1)"
    assert by_stop.loc[("P2", "shelter"), "lines"] == "4;2"
    assert by_stop.loc[("P2", "lighting"), "status"] == "present"
    assert ("E1", "shelter") not in by_stop.index
    assert ("X", "shelter") not in by_stop.index
    assert issues["issue"].tolist() == ["station_child_conflict"]
    assert issues["stop_id"].tolist() == ["P2"]
    assert "Station ST says present (line 2)" in issues["detail"].iloc[0]


@pytest.mark.parametrize(
    ("station", "child", "status", "source", "issue"),
    [
        ("1", None, "present", "station ST", None),  # no child record: inherit
        ("1", "0", "present", "station ST", "child_unknown_station_used"),
        ("2", "", "absent", "station ST", "child_unknown_station_used"),
        ("1", "7", "present", "station ST", "child_unknown_station_used"),  # invalid -> unknown
        ("0", "3", "nearby", "stop", None),  # station unknown: use the child
        ("", "2", "absent", "stop", None),
        ("1", "1", "present", "stop + station ST", None),  # agree
        ("1", "2", "conflicting", "stop + station ST", "station_child_conflict"),
        ("3", "2", "conflicting", "stop + station ST", "station_child_conflict"),
        ("2", "3", "conflicting", "stop + station ST", "station_child_conflict"),
        ("0", "0", "unknown", "stop", None),
        ("0", None, "unknown", "station ST", None),
    ],
)
def test_station_and_child_records_combine_conservatively(
    tmp_path: Path, station: str, child: str | None, status: str, source: str, issue: str | None
) -> None:
    stops = _stops([("ST", "", "1", ""), ("P1", "11", "0", "ST")])
    body = f"ST,shelter,{station}\n" + ("" if child is None else f"P1,shelter,{child}\n")
    resolved, issues = resolve_stop_amenities(_records(tmp_path / "a.txt", body), stops)
    row = resolved.set_index(["stop_id", "amenity_type"]).loc[("P1", "shelter")]
    assert (row["status"], row["source"]) == (status, source)
    if child is not None:
        assert row["raw_status"] == f"{child} (station ST: {station})".strip()
        assert row["lines"] == "3;2"
    found = issues[~issues["issue"].eq("invalid_status")]
    assert found["issue"].tolist() == ([] if issue is None else [issue])
    if issue is not None:
        assert found[["stop_id", "line", "amenity_status"]].iloc[0].tolist() == ["P1", "3", child]


def test_station_child_conflict_is_reviewed_not_flagged_by_key(tmp_path: Path) -> None:
    stops = _stops([("ST", "", "1", ""), ("P1", "11", "0", "ST"), ("P2", "12", "0", "ST")])
    records = _records(tmp_path / "a.txt", "ST,shelter,1\nP1,shelter,2\nP2,shelter,0\n")
    resolved = resolve_stop_amenities(records, stops)[0]
    by_key, issues = stop_amenities_by_key(resolved, stops, "stop_code")
    assert issues.empty
    wide = widen_stop_amenities(by_key, "stop_code", FIELDS).set_index("stop_code")
    assert wide.loc["11", "SHELTER_STATUS"] == "conflicting"
    assert pd.isna(wide.loc["11", "SHELTER"])  # neither Y nor N
    assert wide.loc["12", "SHELTER_STATUS"] == "present"
    assert wide.loc["12", "SHELTER"] == "Y"


# ---------------------------------------------------------------------------
# amenity_type against the proposal's list
# ---------------------------------------------------------------------------


def test_recognized_amenity_types_follow_the_proposal() -> None:
    assert len(RECOGNIZED_AMENITY_TYPES) == len(set(RECOGNIZED_AMENITY_TYPES)) == 46
    assert {"shelter", "seating", "waste-containers", "lighting"} <= set(RECOGNIZED_AMENITY_TYPES)
    assert all(t == t.strip().lower() and "_" not in t for t in RECOGNIZED_AMENITY_TYPES)
    for module in ("stop_upgrades_survey", "stop_upgrades_flagger"):
        script = importlib.import_module(f"scripts.facilities_tools.{module}")
        assert script.RECOGNIZED_AMENITY_TYPES == RECOGNIZED_AMENITY_TYPES


def test_recognized_amenity_type_raises_no_issue(tmp_path: Path) -> None:
    stops = _stops([("A", "1", "", "")])
    records = _records(tmp_path / "a.txt", "A,Shelter,1\nA,bike-parking-racks,2\n")
    resolved, issues = resolve_stop_amenities(records, stops)
    assert issues.empty
    assert resolved["amenity_type"].tolist() == ["shelter", "bike-parking-racks"]


def test_unknown_amenity_type_is_kept_and_reported(tmp_path: Path) -> None:
    stops = _stops([("A", "1", "", ""), ("B", "2", "", "")])
    records = _records(
        tmp_path / "a.txt", "A,sheltrs,2\nA,shelter,1\nB,bus-wifi,1\nB,waste_containers,0\n"
    )
    resolved, issues = resolve_stop_amenities(records, stops)
    assert resolved.set_index("amenity_type")["status"].to_dict() == {
        "sheltrs": "absent",
        "shelter": "present",
        "bus-wifi": "present",
        "waste_containers": "unknown",
    }
    assert issues[["line", "amenity_type", "issue"]].to_numpy().tolist() == [
        [2, "sheltrs", "unknown_amenity_type"],
        [4, "bus-wifi", "unknown_amenity_type"],
        [5, "waste_containers", "unknown_amenity_type"],
    ]
    detail = issues.set_index("amenity_type")["detail"]
    assert "extension, a future value or a typo" in detail["sheltrs"]
    assert "closest listed type is 'shelter'" in detail["sheltrs"]
    assert "closest listed type is 'waste-containers'" in detail["waste_containers"]
    assert "closest" not in detail["bus-wifi"]
    by_key, _ = stop_amenities_by_key(resolved, stops, "stop_id")
    wide = widen_stop_amenities(by_key, "stop_id", FIELDS).set_index("stop_id")
    assert wide.loc["A", "SHELTER"] == "Y"  # the typo does not touch the mapped type
    assert wide.loc["A", "SHELTRS_STATUS"] == "absent"
    assert wide.loc["A", "SHELTRS_RAW"] == "2"
    assert wide.loc["B", "BUS_WIFI_STATUS"] == "present"
    assert wide.loc["B", "WASTE_CONTAINERS_RAW"] == "0"
    assert wide.loc["B", "TRASHCAN_STATUS"] == "unknown"


def test_blank_amenity_type_and_status_keep_their_existing_handling(tmp_path: Path) -> None:
    stops = _stops([("A", "1", "", "")])
    records = _records(tmp_path / "a.txt", "A,,1\nA,shelter,\n")
    resolved, issues = resolve_stop_amenities(records, stops)
    assert issues[["line", "issue"]].to_numpy().tolist() == [[2, "blank_amenity_type"]]
    assert resolved[["amenity_type", "status", "raw_status"]].to_numpy().tolist() == [
        ["shelter", "unknown", ""]
    ]


# ---------------------------------------------------------------------------
# stop_amenities_by_key / widen_stop_amenities
# ---------------------------------------------------------------------------


def test_shared_stop_codes_combine_or_conflict(tmp_path: Path) -> None:
    stops = _stops(
        [
            ("A1", "100", "", ""),
            ("A2", "100", "", ""),
            ("B1", "", "0", ""),
            ("ST", "", "1", ""),
        ]
    )
    records = _records(
        tmp_path / "a.txt",
        "A1,shelter,1\nA2,shelter,2\nA1,seating,1\nA2,seating,1\nB1,shelter,1\nST,shelter,1\n",
    )
    resolved, _ = resolve_stop_amenities(records, stops)
    by_code, issues = stop_amenities_by_key(resolved, stops, "stop_code")
    status = by_code.set_index("amenity_type")["status"].to_dict()
    assert status == {"shelter": "conflicting", "seating": "present"}
    assert set(issues["issue"]) == {"ambiguous_stop_code", "blank_stop_code"}
    ambiguous = issues[issues["issue"].eq("ambiguous_stop_code")].iloc[0]
    assert ambiguous["line"] == "2;3"
    assert "A1 (present), A2 (absent)" in ambiguous["detail"]
    assert by_code.set_index("amenity_type").loc["shelter", "raw_status"] == "A1=1; A2=2"
    by_id, id_issues = stop_amenities_by_key(resolved, stops, "stop_id")
    assert id_issues.empty
    assert set(by_id["stop_id"]) == {"A1", "A2", "B1"}  # the station is not a boarding stop
    with pytest.raises(ValueError, match="platform_code"):
        stop_amenities_by_key(resolved, stops, "platform_code")


def test_widen_keeps_every_type_and_nearby_as_unknown(tmp_path: Path) -> None:
    stops = _stops([("A", "1", "", ""), ("B", "2", "", "")])
    records = _records(
        tmp_path / "a.txt", "A,shelter,3\nA,lighting,1\nB,shelter,2\nB,bench,1\nB,seating,0\n"
    )
    by_key, _ = stop_amenities_by_key(resolve_stop_amenities(records, stops)[0], stops, "stop_id")
    wide = widen_stop_amenities(by_key, "stop_id", FIELDS)
    wide = wide.set_index("stop_id")
    assert pd.isna(wide.loc["A", "SHELTER"])
    assert wide.loc["A", "SHELTER_STATUS"] == "nearby"
    assert wide.loc["B", "SHELTER"] == "N"
    assert wide.loc["A", "TRASHCAN_STATUS"] == "unknown"  # mapped type with no records
    assert wide.loc["A", "LIGHTING_STATUS"] == "present"
    assert wide.loc["B", "BENCH_RAW"] == "0"
    assert wide.loc["B", "GTFS_BENCH_STATUS"] == "present"  # unmapped name clash is prefixed


# ---------------------------------------------------------------------------
# load_stop_standards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body", [None, "", "# comments only\n\n   # indented\n"])
def test_standards_missing_empty_or_comment_only_keep_defaults(
    tmp_path: Path, body: str | None
) -> None:
    path = tmp_path / "stop_improvement_standards.txt"
    if body is not None:
        path.write_text(body)
    values, sources = load_stop_standards(path, DEFAULTS)
    assert values == {**DEFAULTS, "shelter_min_boardings": 25.0}
    assert set(sources.values()) == {"default"}
    assert load_stop_standards(None, DEFAULTS)[0] == values


def test_standards_partial_file_overrides_only_its_keys(tmp_path: Path) -> None:
    path = tmp_path / "stop_improvement_standards.txt"
    path.write_text('# note\nshelter_min_boardings = "12.5"\nSEATING_MIN_BOARDINGS =\n')
    values, sources = load_stop_standards(path, DEFAULTS)
    assert values["shelter_min_boardings"] == 12.5
    assert values["seating_min_boardings"] == 10.0
    assert sources["shelter_min_boardings"] == "stop_improvement_standards.txt:2"
    assert sources["seating_min_boardings"] == "default"


def test_fixture_standards_match_the_issue_values() -> None:
    values, sources = load_stop_standards(FIXTURE / "stop_improvement_standards.txt", DEFAULTS)
    assert values["shelter_min_boardings"] == 25.0
    assert all(source != "default" for source in sources.values())


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("shelter_min_boardings = 25\nshelter_min_boardings = 26\n", "line 2: shelter_min"),
        ("bench_min_boardings = 5\n", "line 1: unknown setting 'bench_min_boardings'"),
        ("ridership_metric = monthly_boardings\n", "monthly totals to a daily average"),
        ("shelter_min_boardings = -1\n", "zero or more, not '-1'"),
        ("shelter_min_boardings = lots\n", "For example: shelter_min_boardings = 25"),
        ("seating_min_boardings = nan\n", "seating_min_boardings = 10"),
        ("seating_min_boardings = inf\n", "not 'inf'"),
        ("shelter_min_boardings 25\n", "expected 'key = value'"),
    ],
)
def test_standards_reject_invalid_lines(tmp_path: Path, body: str, message: str) -> None:
    path = tmp_path / "stop_improvement_standards.txt"
    path.write_text(body)
    with pytest.raises(ValueError, match="stop_improvement_standards.txt line") as err:
        load_stop_standards(path, DEFAULTS)
    assert message in str(err.value)


def test_standards_report_every_problem(tmp_path: Path) -> None:
    path = tmp_path / "standards.txt"
    path.write_text("shelter_min_boardings = -1\nfoo = 1\n")
    with pytest.raises(ValueError) as err:
        load_stop_standards(path, DEFAULTS)
    assert "standards.txt line 1" in str(err.value)
    assert "standards.txt line 2" in str(err.value)


def test_standards_zero_threshold_is_allowed(tmp_path: Path) -> None:
    path = tmp_path / "s.txt"
    path.write_text("shelter_min_boardings = 0\nseating_min_boardings = 1,250\n")
    values, _ = load_stop_standards(path, DEFAULTS)
    assert values["shelter_min_boardings"] == 0.0
    assert values["seating_min_boardings"] == 1250.0
    assert all(math.isfinite(v) for k, v in values.items() if k != "ridership_metric")
