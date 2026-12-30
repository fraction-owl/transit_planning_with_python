from pathlib import Path

import pandas as pd
import pytest

# Import the script module
from scripts.operations_tools import otp_by_timepoint_from_avl


@pytest.fixture
def tides_input_csv(tmp_path: Path) -> Path:
    """Creates a temporary TIDES-style CSV input file."""
    # Load fixture
    fixture_path = Path("tests/fixtures/tides/stop_visits.csv")
    df = pd.read_csv(fixture_path)

    # Add simulated joined columns
    # Pattern is PAT_30_WB or PAT_30_EB.
    df["pattern_id"] = df["pattern_id"].map(
        {"DC_R10_shp_0": "PAT_30_WB", "DC_R10_shp_1": "PAT_30_EB"}
    )
    df = df.dropna(subset=["pattern_id"])
    df["route_id"] = "30"
    df["direction_id"] = df["pattern_id"].apply(lambda x: "0" if "WB" in x else "1")

    # Ensure TIDES columns are present
    # They should be there: schedule_relationship, service_date, actual_departure_time, ...

    input_path = tmp_path / "tides_input.csv"
    df.to_csv(input_path, index=False)
    return input_path


def test_tides_data_processing(tides_input_csv: Path, tmp_path: Path) -> None:
    """Test that the script correctly processes TIDES-style data."""
    output_dir = tmp_path / "output"

    # Arguments for the script (passed explicitly; strict parsing would
    # otherwise see pytest's own argv).
    argv = [
        "--input",
        str(tides_input_csv),
        "--outdir",
        str(output_dir),
        "--start-month",
        "2026-03",
        "--end-month",
        "2026-03",
    ]

    assert otp_by_timepoint_from_avl.main(argv) == 0

    # Verification
    assert output_dir.exists()

    # Check for variation index
    variation_index = output_dir / "variation_index.csv"
    assert variation_index.exists()

    df_var = pd.read_csv(variation_index)
    # Expect rows for PAT_30_WB and PAT_30_EB
    assert "PAT_30_WB" in df_var["Variation"].to_numpy()
    assert "PAT_30_EB" in df_var["Variation"].to_numpy()

    # Check for specific output file
    # Format: {route}_{direction}_{variation_slug}_n{count}_pct.csv
    # Direction is "0" or "1" (not normalized to text)

    # Get N for one variation
    wb_row = df_var[df_var["Variation"] == "PAT_30_WB"].iloc[0]
    n_wb = int(wb_row["N"])

    expected_pct_file = output_dir / f"30_0_PAT_30_WB_n{n_wb}_pct.csv"
    assert expected_pct_file.exists()

    # Read output and verify some content
    df_pct = pd.read_csv(expected_pct_file)
    assert "Year-Month" in df_pct.columns
    assert "2026-03" in df_pct["Year-Month"].to_numpy()


# ---------------------------------------------------------------------------
# add_year_month_column
# ---------------------------------------------------------------------------


def _months(**cols: list) -> pd.DataFrame:
    n = len(next(iter(cols.values())))
    return pd.DataFrame({"Route": ["101"] * n, "Direction": ["NORTHBOUND"] * n, **cols})


def test_year_month_from_date_without_month_column() -> None:
    df = _months(Date=["2025-03-04", "2025-04-09"])
    out = otp_by_timepoint_from_avl.add_year_month_column(df)
    assert out["Year-Month"].tolist() == ["2025-03", "2025-04"]


def test_partial_year_month_is_filled_from_date() -> None:
    df = _months(**{"Year-Month": ["2025-03", ""], "Date": ["", "2025-04-09"]})
    out = otp_by_timepoint_from_avl.add_year_month_column(df)
    assert out["Year-Month"].tolist() == ["2025-03", "2025-04"]


def test_month_backfill_uses_the_one_year_that_month_was_seen() -> None:
    df = _months(Date=["2025-03-04", "", "2025-04-01"], Month=["Mar", "March", "Apr"])
    out = otp_by_timepoint_from_avl.add_year_month_column(df)
    assert out["Year-Month"].tolist() == ["2025-03", "2025-03", "2025-04"]


@pytest.mark.parametrize(
    ("dates", "months", "reason"),
    [
        # April never appears on a dated row: no year to take.
        (["2025-03-04", ""], ["Mar", "Apr"], "no dated row"),
        # March appears in two years: the undated March row is ambiguous.
        (["2024-03-04", "2025-03-04", ""], ["Mar", "Mar", "Mar"], "more than one year"),
    ],
)
def test_month_backfill_rejects_unsupported_or_ambiguous_years(
    dates: list, months: list, reason: str
) -> None:
    df = _months(Date=dates, Month=months)
    with pytest.raises(SystemExit, match=reason):
        otp_by_timepoint_from_avl.add_year_month_column(df)


# ---------------------------------------------------------------------------
# TIDES route, timepoint and direction handling
# ---------------------------------------------------------------------------

ON_TIME = "2026-03-02T08:00:00"
LATE = "2026-03-02T08:20:00"


def _run_tides(tmp_path: Path, rows: list, *extra: str) -> tuple:
    """Write TIDES stop visits, run the script, and return (exit code, processed table)."""
    base = {
        "service_date": "2026-03-02",
        "route_id": "461",
        "direction_id": 0,
        "pattern_id": "P1",
        "scheduled_stop_sequence": 1,
        "stop_id": "S1",
        "timepoint": True,
        "schedule_relationship": "Scheduled",
        "schedule_departure_time": ON_TIME,
        "actual_departure_time": ON_TIME,
    }
    input_path = tmp_path / "visits.csv"
    pd.DataFrame([{**base, **row} for row in rows]).to_csv(input_path, index=False)
    outdir = tmp_path / "out"
    argv = ["-i", str(input_path), "-d", str(outdir), "--no-line-plots", *extra]
    code = otp_by_timepoint_from_avl.main(argv)
    processed = outdir / "visits_processed.csv"
    return code, pd.read_csv(processed, dtype={"Short Route": str}) if code == 0 else None


def test_tides_hyphenated_route_ids_stay_distinct(tmp_path: Path) -> None:
    code, out = _run_tides(
        tmp_path,
        [{"route_id": "R-1"}, {"route_id": "R-2", "actual_departure_time": LATE}],
    )
    assert code == 0
    by_route = out.set_index("Short Route")["% On Time"].to_dict()
    assert by_route == {"R-1": 100.0, "R-2": 0.0}


def test_tides_scores_only_timepoint_visits(tmp_path: Path) -> None:
    code, out = _run_tides(
        tmp_path,
        [
            {"timepoint": True},
            {
                "timepoint": False,
                "scheduled_stop_sequence": 2,
                "stop_id": "S2",
                "actual_departure_time": LATE,
            },
        ],
    )
    assert code == 0
    assert out["Timepoint Order"].tolist() == [1]
    assert out["Total Counts"].sum() == 1
    assert out["% On Time"].tolist() == [100.0]


def test_tides_rdt_filter_matches_numeric_direction(tmp_path: Path) -> None:
    code, out = _run_tides(tmp_path, [{}], "--rdt", "461,0,1")
    assert code == 0
    kept = out[["Short Route", "Direction", "Timepoint Order"]].to_numpy().tolist()
    assert kept == [["461", 0, 1]]


def test_tides_window_and_fallback(tmp_path: Path) -> None:
    code, out = _run_tides(
        tmp_path,
        [
            {"actual_departure_time": "2026-03-02T08:05:00"},
            {"actual_departure_time": "", "actual_arrival_time": "2026-03-02T08:06:00"},
            {"schedule_relationship": "Skipped"},
        ],
    )
    assert code == 0
    assert out["% On Time"].tolist() == [50.0]


@pytest.mark.parametrize(("late", "on_time"), [(5, 2), (6, 3)])
def test_equivalent_tides_events_match_otp_runtime(
    monkeypatch: pytest.MonkeyPatch, late: int, on_time: int
) -> None:
    """Both paths include terminals. Keep repeated stops distinct from a short turn."""
    from scripts.operations_tools import otp_runtime

    monkeypatch.setattr(otp_by_timepoint_from_avl, "OTP_LATE_MIN", late)
    visits = []
    for trip, pattern, seq, stop, minute in [
        ("a", "loop", 1, "A", -1),
        ("a", "loop", 2, "B", -2),
        ("a", "loop", 10, "A", 6),
        ("b", "short", 1, "A", 5),
        ("b", "short", 2, "B", None),
    ]:
        actual = (
            None
            if minute is None
            else (pd.Timestamp(ON_TIME) + pd.Timedelta(minutes=minute)).isoformat()
        )
        visits.append(
            {
                "service_date": "2026-03-02",
                "trip_id_performed": trip,
                "pattern_id": pattern,
                "scheduled_stop_sequence": seq,
                "trip_stop_sequence": seq,
                "stop_id": stop,
                "route_id": "R-1",
                "direction_id": "0",
                "timepoint": True,
                "schedule_departure_time": None if seq == 10 else ON_TIME,
                "actual_departure_time": None if seq == 10 else actual,
                "schedule_arrival_time": ON_TIME if seq == 10 else None,
                "actual_arrival_time": actual if seq == 10 else None,
            }
        )
    joined = pd.DataFrame(visits)
    old = otp_by_timepoint_from_avl.preprocess_tides_data(joined.copy())
    scored, counts = otp_runtime.score_otp(
        otp_runtime.add_parsed_timestamps(joined), -1, late, True
    )
    assert counts["candidates"] == 5
    assert counts["missing_actual_time"] == 1
    assert counts["scored"] == 4
    assert (scored["otp_class"] == "on_time").sum() == on_time
    assert old[["Sum # Early", "Sum # On Time", "Sum # Late"]].to_numpy().sum() == counts["scored"]
    for col, name in [
        ("Sum # Early", "early"),
        ("Sum # On Time", "on_time"),
        ("Sum # Late", "late"),
    ]:
        prior = old.set_index(["Variation", "Timepoint Order"])[col]
        current = scored.set_index(["pattern_id", "scheduled_stop_sequence"])["otp_class"].eq(name)
        pd.testing.assert_series_equal(
            prior,
            current.reindex(prior.index, fill_value=False).astype(int),
            check_names=False,
            check_dtype=False,
        )
