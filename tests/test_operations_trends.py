"""Monthly reports use observed counts, retained trip samples and independent coverage checks."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from scripts.operations_tools import operations_trends as trends


def test_overlapping_groups_pool_observations_once_and_keep_ids() -> None:
    groups = trends.parse_groups(["Rt-66=001,001,NA", "Circulator=NA"])
    months = pd.DataFrame(
        {
            "route_id": ["001", "NA"],
            "month": ["2026-01"] * 2,
            "trips_listed": [3, 1],
            "trips_scored": [3, 1],
            "early": [0, 0],
            "on_time": [90, 5],
            "late": [10, 5],
            "evaluated": [100, 10],
            "candidates": [100, 100],
        }
    )
    trips = pd.DataFrame(
        {
            "route_id": ["001"] * 3 + ["NA"],
            "month": ["2026-01"] * 4,
            "actual_runtime_min": [20, 30, 200, 50],
            "scheduled_runtime_min": [19, 29, 99, 49],
            "trimmed": [False, False, True, False],
        }
    )
    summary = trends.monthly_summary(months, trips, groups).set_index("name")
    assert set(summary.index) == {"System", "001", "NA", "Rt-66", "Circulator"}
    for name in ("System", "Rt-66"):
        row = summary.loc[name]
        assert row.otp_pct == pytest.approx(100 * 95 / 110)
        assert row.otp_trip_pct == 100
        assert row.visit_pct == 55
        assert row.runtime_measured == 4
        assert row.runtime_trip_pct == 100
        assert row.runtime_n == 3
        assert row.actual_median_min == 30
        assert row.scheduled_median_min == 29
        assert row.actual_p85_min == pytest.approx(44)
        assert pd.isna(row.schedule_pct)
    assert summary.loc["Circulator", "otp_pct"] == 50


def test_trends_require_adequate_adjacent_months_for_the_same_scope() -> None:
    data = pd.DataFrame(
        {
            "level": "route",
            "name": ["A"] * 6 + ["B"],
            "month": ["2025-12", "2026-01", "2026-02", "2026-03", "2026-05", "2026-06", "2026-07"],
            "trips_listed": 10,
            "evaluated": 20,
            "runtime_n": 5,
            "otp_pct": [95, 90, 80, 70, 60, 50, 40],
            "actual_p85_min": [10, 11, 13, 16, 20, 22, 25],
            "otp_trip_pct": 100,
            "runtime_trip_pct": 100,
            "schedule_pct": [90, 100, 50, 100, 100, 100, 100],
            "visit_pct": [100] * 5 + [55, 100],
            "call_pct": [100] * 6 + [30],
        }
    )
    args = trends.build_arg_parser().parse_args([])
    result = trends.flag_months(data, args)
    assert result["flags"].to_list() == [
        "",
        "OTP_DROP P85_RISE",
        "LOW_SCHEDULE_COVERAGE",
        "BELOW_TARGET",
        "BELOW_TARGET",
        "LOW_VISIT_COVERAGE P85_RISE",
        "LOW_CALL_COVERAGE",
    ]
    assert pd.isna(result.loc[4, "otp_change_pp"])
    assert pd.isna(result.loc[6, "p85_change_pct"])
    data["evaluated"] = 19
    data["runtime_n"] = 4
    assert trends.flag_months(data, args).loc[1, "flags"] == "SMALL_OTP_SAMPLE SMALL_RUNTIME_SAMPLE"


def test_qa_keeps_wholly_missing_routes_and_shared_timepoints(tmp_path: Path) -> None:
    qa = tmp_path / "qa"
    qa.mkdir()
    (qa / "avl_coverage.csv").write_text(
        "service_date,level,route_id,stop_id,expected,observed,no_trip_record\n"
        "2026-01-01,route,001,,20,1,0\n"
        "2026-01-01,route_timepoint,001,09,20,1,0\n"
        "2026-01-02,route_timepoint,001,09,10,4,0\n"
        "2026-01-01,route_timepoint,NA,09,20,0,20\n"
        "2026-01-01,route_timepoint,NA,10,0,0,0\n"
    )
    (qa / "route_month.csv").write_text(
        "route_id,month,scheduled,recorded\n001,2026-01,30,30\nNA,2026-01,20,0\n"
    )
    monthly = tmp_path / "otp/monthly"
    monthly.mkdir(parents=True)
    (monthly / "otp_monthly_processed.csv").write_text(
        "level,month,route_id,early,on_time,late,evaluated\nroute,2026-01,001,0,4,1,5\n"
    )
    (monthly / "otp_coverage_monthly.csv").write_text(
        "level,month,route_id,trips_listed,trips_scored,evaluated_visits\nroute,2026-01,001,30,5,5\n"
    )
    out = tmp_path / "review"
    argv = [
        "--input-dir",
        str(tmp_path),
        "--qa-dir",
        str(qa),
        "--output-dir",
        str(out),
        "--no-charts",
    ]
    assert trends.main(argv) == 0
    result = trends.read_report(
        out / "monthly.csv", ["otp_pct", "schedule_pct", "call_pct"]
    ).set_index("name")
    assert result.loc["System", "call_pct"] == 10
    assert result.loc["System", "schedule_pct"] == 60
    assert result.loc["001", "otp_pct"] == 80
    assert pd.isna(result.loc["NA", "otp_pct"])
    assert "NO_ELIGIBLE_TRIPS" in result.loc["NA", "flags"]
    gaps = trends.read_report(out / "timepoint_coverage.csv", ["expected", "routes_low_coverage"])
    assert gaps.stop_id.tolist() == ["09", "09"]
    assert gaps.expected.tolist() == [30, 20]
    assert gaps.routes_low_coverage.tolist() == [2, 2]
    assert not (out / "charts").exists()
    assert trends.main(argv) == 1  # Can't mix with a previous run
    assert trends.main([*argv, "--min-visits", "0"]) == 2


def test_timepoint_review_keeps_history_notes_and_cross_route_evidence(tmp_path: Path) -> None:
    (tmp_path / "otp").mkdir()
    (tmp_path / "otp/otp_stop_flags.csv").write_text("stop_id,flag_reason\nNA,poor_otp\n")
    notes_path = tmp_path / "notes.txt"
    notes_path.write_text("# Context\n0001 = Garage exit\n")
    data = pd.DataFrame(
        {
            "stop_id": ["A", "A", "A", "A", "NA", "0001", "B", "C"],
            "month": ["2026-01"] * 3 + ["2026-02"] * 5,
            "route_id": ["1", "1", "2", "2", "2", "2", "2", "3"],
            "direction_id": ["0", "1"] * 4,
            "extreme_deviations": [1, 4, 1, 0, 0, 0, 0, 0],
            "candidates": 20,
            "evaluated": [20] * 6 + [10, 20],
        }
    )
    args = trends.build_arg_parser().parse_args([])
    subset = trends.timepoint_review(tmp_path, data, set(), trends.stop_notes(notes_path), args)
    assert subset.loc[subset.stop_id == "A", "extreme_routes"].tolist() == [2, 2, 2, 0]
    assert subset.loc[4, "cross_route_flag"] == "poor_otp"
    assert subset.loc[5, "agency_note"] == "Garage exit"
    assert not subset.loc[5, "review_stop"]
    assert subset.loc[6, "low_coverage"]
    assert 7 not in subset.index
    notes_path.write_text("0001 = Garage exit\n0001 = Other\n")
    with pytest.raises(ValueError, match="line 2"):
        trends.stop_notes(notes_path)


def test_segments_keep_repeated_pairs_and_count_invalid_times(tmp_path: Path) -> None:
    folder = tmp_path / "segment_runtime"
    folder.mkdir()
    (folder / "segment_runtime_observations.csv").write_text(
        "route_id,service_date,seq,from_stop_id,to_stop_id,actual_runtime_min,scheduled_runtime_min\n"
        "01,2026-02-01,1,01,02,6,4\n"
        "01,2026-02-02,1,01,02,8,4\n"
        "01,2026-02-01,4,01,02,-3,4\n"
        "01,2026-02-02,4,01,02,,4\n"
        "02,2026-02-02,1,01,02,15,6\n"
    )
    result = trends.segment_review(tmp_path, {"01"}).set_index("seq")
    assert result.route_id.tolist() == ["01", "01"]
    assert result.loc[1, "actual_median_min"] == 7
    assert result.loc[4, "missing_times"] == result.loc[4, "negative_times"] == 1
    assert result.loc[4, "runtime_n"] == 0
    assert pd.isna(result.loc[4, "actual_median_min"])


@pytest.mark.parametrize("specs", [["X=01", "X=02"], ["=01"], ["X=A,"]])
def test_bad_groups_fail_clearly(specs: list[str]) -> None:
    with pytest.raises(ValueError, match="--group"):
        trends.parse_groups(specs)


def test_trimmed_sample_still_counts_for_coverage_and_cannot_repeat(tmp_path: Path) -> None:
    folder = tmp_path / "trip_runtime"
    folder.mkdir()
    header = "service_date,trip_id_performed,route_id,actual_runtime_min,scheduled_runtime_min\n"
    retained = folder / "trip_runtime_observations.csv"
    outliers = folder / "trip_runtime_outliers.csv"
    retained.write_text(header)
    row = "2026-01-02,001,NA,60,30\n"
    outliers.write_text(header + row)
    trips = trends.runtime_rows(tmp_path)
    assert trips["trimmed"].tolist() == [True]
    assert trips["route_id"].tolist() == ["NA"]
    assert trends.runtime_stats(trips.loc[~trips.trimmed], trends.KEY).empty
    retained.write_text(header + row)
    with pytest.raises(ValueError, match="Duplicate dated trips"):
        trends.runtime_rows(tmp_path)
