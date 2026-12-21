"""Post-check coverage for comparable and missing observations across repeated inventories."""

from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

from run_post_service_change import main
from scripts.ridership_tools import stops_ridership_joiner_gpd as joiner


def period(tmp_path: Path, label: str, counts: list[list], lon: float = -77.0) -> list[str]:
    stops = tmp_path / label / "stops.txt"
    stops.parent.mkdir()
    stops.write_text(
        "stop_id,stop_code,stop_name,stop_lon,stop_lat\n"
        f"1,001,West,{lon},38\n2,002,East,-77.05,38\n3,003,North,-77.08,38"
    )
    book = tmp_path / f"{label}.xlsx"
    pd.DataFrame(
        counts, columns=pd.Index(["STOP_ID", "ROUTE_NAME", "XBOARDINGS", "XALIGHTINGS"])
    ).to_excel(book, index=False)
    return ["--period", label, str(stops.parent), str(book)]


def test_adjacent_pairs_prepare_workbooks_once(tmp_path: Path) -> None:
    inputs = (
        period(tmp_path, "sep", [["001", "A", 20, 0], ["002", "A", 0, 0], ["111", "A", 19, 7]])
        + period(
            tmp_path,
            "oct",
            [["001", "A", 30, 4], ["002", "A", 2, 1], ["003", "A", 0, 0]],
            lon=-77.02,
        )
        + period(tmp_path, "nov", [["001", "A", 10, 6], ["003", "A", 4, 7], ["111", "A", 26, 0]])
    )
    out = tmp_path / "result"
    with patch.object(
        joiner, "read_and_filter_excel", wraps=joiner.read_and_filter_excel
    ) as reader:
        assert main([*inputs, "--out", str(out)]) == 0
    assert reader.call_count == 3
    assert not joiner.PERIOD_INPUTS
    for group, change in [("overall", -10), ("pairs/01", 10), ("pairs/02", -20)]:
        for grain in ["stop", "route_stop"]:
            stem = out / group / f"{grain}_ridership_by_period"
            table = pd.read_csv(stem.with_suffix(".csv"), dtype={"stop_key": str}).set_index(
                "stop_key"
            )
            assert table.loc["001", "boardings_change"] == change
            assert table.loc["001", "moved"]
            assert pd.isna(table.loc["002", "boardings_pct_change"])
            assert pd.isna(table.loc["003", "boardings_change"]) == (group != "pairs/02")
            if group == "overall":
                assert pd.isna(table.loc["111", "boardings_change"])
                assert table.loc["001", "boardings_pct_change"] == -50
            assert stem.with_suffix(".gpkg").is_file()
    for label in ("sep", "oct", "nov"):
        assert (out / "periods" / label / "ridership_reconciliation.csv").exists()
        assert (out / "periods" / label / "ridership_value_issues.csv").exists()
    report = (out / "review.md").read_text()
    assert "1 of 4 stop keys" in report and "20.00 to 10.00" in report
    assert "111" in (out / "periods/sep/unmatched_ridership.csv").read_text()
    assert "sep.xlsx" in (out / "review_runlog.txt").read_text()
    assert main([*inputs, "--out", str(out)]) == 2
    assert report == (out / "review.md").read_text()


def test_agency_key_keeps_ids_without_stop_codes(tmp_path: Path) -> None:
    inputs = period(tmp_path, "a", [["1", "A", 0, 0]]) + period(tmp_path, "b", [["1", "B", 30, 2]])
    for label in ["a", "b"]:
        (tmp_path / label / "stops.txt").write_text(
            "stop_id,stop_name,stop_lon,stop_lat\n1,Main,-77,38"
        )
    (tmp_path / "agency_settings.txt").write_text("stop_key = stop_id\n")
    out = tmp_path / "out"
    assert (
        main(
            [
                *inputs,
                "--settings-dir",
                str(tmp_path),
                "--no-split-by-route",
                "--no-gpkg",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    assert "percent change undefined" in (out / "review.md").read_text()
    assert not list(out.rglob("*.gpkg"))
    assert not list(out.rglob("route_stop*.csv"))
    assert not (out / "pairs").exists()
    assert joiner.GTFS_KEY_FIELD == "stop_code"


def test_unmatched_only_is_not_zero_change(tmp_path: Path) -> None:
    inputs = period(tmp_path, "a", [["001", "A", 5, 2]]) + period(
        tmp_path, "b", [["111", "A", 5, 2]]
    )
    out = tmp_path / "out"
    assert main([*inputs, "--out", str(out), "--no-gpkg"]) == 0
    assert "No comparable stops" in (out / "review.md").read_text()


@pytest.mark.parametrize("label", ["JAN", "../escape", "change", "pct_change"])
def test_reject_invalid_periods_before_writing(tmp_path: Path, label: str) -> None:
    inputs = period(tmp_path, "jan", [["001", "A", 1, 2]])
    second = inputs.copy()
    second[1] = label
    out = tmp_path / "out"
    assert main([*inputs, *second, "--out", str(out)]) == 2
    assert not out.exists()
