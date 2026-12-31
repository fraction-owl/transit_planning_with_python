from __future__ import annotations

import pandas as pd
import pytest

import scripts.conversion_tools.convert_to_tides_trips_performed as target

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _input_df() -> pd.DataFrame:
    """Two revenue trips plus one deadhead, CLEVER Event Runtime Analysis style."""
    return pd.DataFrame(
        {
            "Vehicle": ["7785.0", "7786", "7787"],
            "Route": ["301 - Telegraph Rd", "302 - Beacon Hill", "301 - Telegraph Rd"],
            "Direction": ["Northbound", "Southbound", "Northbound"],
            "Block": ["B1", "B2", "B3"],
            "TripID": ["1550064", "1550065", "1550066"],
            "Trip Type": ["Revenue", "Revenue", "Deadhead"],
            "Scheduled Start Time": [
                "1/15/2025 4:02:00 AM",
                "1/15/2025 5:00:00 AM",
                "1/15/2025 3:30:00 AM",
            ],
            "Scheduled Finish Time": [
                "1/15/2025 4:45:00 AM",
                "1/15/2025 5:45:00 AM",
                "1/15/2025 4:00:00 AM",
            ],
            "Actual Start Time": [
                "1/15/2025 4:03:10 AM",
                "1/15/2025 5:01:00 AM",
                "1/15/2025 3:31:00 AM",
            ],
            "Actual Finish Time": [
                "1/15/2025 4:46:00 AM",
                "1/15/2025 5:44:00 AM",
                "1/15/2025 3:59:00 AM",
            ],
            "Operator": ["OP1", "OP2", "OP3"],
            "Last Stop": ["S100", "S200", "S300"],
        }
    )


# ---------------------------------------------------------------------------
# parse_route_id_from_route_text
# ---------------------------------------------------------------------------


def test_parse_route_id_takes_left_of_dash() -> None:
    out = target.parse_route_id_from_route_text(pd.Series(["301 - Telegraph Rd"]))
    assert out.iloc[0] == "301"


def test_parse_route_id_keeps_non_numeric_token() -> None:
    out = target.parse_route_id_from_route_text(pd.Series(["REX - Richmond Hwy Express"]))
    assert out.iloc[0] == "REX"


def test_parse_route_id_blank_is_na() -> None:
    assert target.parse_route_id_from_route_text(pd.Series([""])).isna().iloc[0]


# ---------------------------------------------------------------------------
# normalize_vehicle_id
# ---------------------------------------------------------------------------


def test_normalize_vehicle_id_strips_float_suffix_and_whitespace() -> None:
    out = target.normalize_vehicle_id(pd.Series(["7785.0", " 123 ", ""]))
    assert out.iloc[0] == "7785"
    assert out.iloc[1] == "123"
    assert pd.isna(out.iloc[2])


# ---------------------------------------------------------------------------
# stable_id / direction_id_from_text
# ---------------------------------------------------------------------------


def test_stable_id_deterministic_and_short() -> None:
    assert target.stable_id("x", "y") == target.stable_id("x", "y")
    assert len(target.stable_id("x", "y")) == 16


def test_direction_id_from_text_maps_cardinal_directions() -> None:
    s = pd.Series(["Northbound", "SOUTHBOUND", "eastbound", "Loop"])
    out = target.direction_id_from_text(s)
    assert out.iloc[0] == 0
    assert out.iloc[1] == 1
    assert out.iloc[2] == 1
    assert pd.isna(out.iloc[3])


# ---------------------------------------------------------------------------
# summarize_trip_type_drops
# ---------------------------------------------------------------------------


def test_summarize_trip_type_drops_filters_and_counts() -> None:
    df = _input_df()
    kept, dropped = target.summarize_trip_type_drops(df, "Trip Type", keep_trip_type="Revenue")
    assert len(kept) == 2
    assert dropped == {"Deadhead": 1}


def test_summarize_trip_type_drops_disabled_when_none() -> None:
    df = _input_df()
    kept, dropped = target.summarize_trip_type_drops(df, "Trip Type", keep_trip_type=None)
    assert len(kept) == 3
    assert dropped == {}


# ---------------------------------------------------------------------------
# map_clever_trip_type_to_tides
# ---------------------------------------------------------------------------


def test_map_trip_type_known_labels() -> None:
    s = pd.Series(["Revenue", "PULL-IN", "pull out", "Layover"])
    out = target.map_clever_trip_type_to_tides(s)
    assert list(out) == ["In service", "Pullin", "Pullout", "Layover"]


def test_map_trip_type_unknown_label_defaults() -> None:
    out = target.map_clever_trip_type_to_tides(pd.Series(["Charter"]))
    assert out.iloc[0] == "Other not in service"


def test_map_trip_type_missing_stays_na() -> None:
    out = target.map_clever_trip_type_to_tides(pd.Series([pd.NA], dtype="string"))
    assert out.isna().iloc[0]


# ---------------------------------------------------------------------------
# choose_trip_id_performed
# ---------------------------------------------------------------------------


def test_choose_trip_id_performed_unique_ids_pass_through() -> None:
    service_date = pd.Series(["2025-01-15", "2025-01-15"], dtype="string")
    scheduled = pd.Series(["A", "B"], dtype="string")
    vehicle = pd.Series(["V1", "V2"], dtype="string")
    perf, n_dupes = target.choose_trip_id_performed(service_date, scheduled, vehicle, mode="token")
    assert list(perf) == ["A", "B"]
    assert n_dupes == 0


def test_choose_trip_id_performed_hashes_duplicates() -> None:
    service_date = pd.Series(["2025-01-15", "2025-01-15"], dtype="string")
    scheduled = pd.Series(["A", "A"], dtype="string")
    vehicle = pd.Series(["V1", "V2"], dtype="string")
    perf, n_dupes = target.choose_trip_id_performed(service_date, scheduled, vehicle, mode="token")
    assert n_dupes == 2
    assert perf.iloc[0].startswith("perf_")
    assert perf.iloc[1].startswith("perf_")
    assert perf.iloc[0] != perf.iloc[1]


def test_choose_trip_id_performed_same_id_on_other_dates_passes_through() -> None:
    """Trip IDs recur daily by design; only a repeat within one date is hashed."""
    service_date = pd.Series(["2025-01-15", "2025-01-16"], dtype="string")
    scheduled = pd.Series(["A", "A"], dtype="string")
    vehicle = pd.Series(["V1", "V2"], dtype="string")
    perf, n_dupes = target.choose_trip_id_performed(service_date, scheduled, vehicle, mode="token")
    assert list(perf) == ["A", "A"]
    assert n_dupes == 0


def test_choose_trip_id_performed_hashed_mode_hashes_every_trip() -> None:
    service_date = pd.Series(["2025-01-15", "2025-01-15"], dtype="string")
    scheduled = pd.Series(["A", "B"], dtype="string")
    vehicle = pd.Series(["V1", "V2"], dtype="string")
    perf, _ = target.choose_trip_id_performed(service_date, scheduled, vehicle, mode="hashed")
    assert perf.iloc[0] == f"perf_{target.stable_id('2025-01-15', 'A', 'V1')}"
    assert perf.iloc[1] == f"perf_{target.stable_id('2025-01-15', 'B', 'V2')}"


# ---------------------------------------------------------------------------
# convert_to_tides (end-to-end)
# ---------------------------------------------------------------------------


def test_convert_to_tides_output_columns_match_schema_order() -> None:
    out = target.convert_to_tides(_input_df())
    assert list(out.columns) == target.TIDES_COLS


def test_convert_to_tides_keeps_only_revenue_trips() -> None:
    out = target.convert_to_tides(_input_df())
    assert len(out) == 2
    assert set(out["trip_id_scheduled"]) == {"1550064", "1550065"}


def test_convert_to_tides_core_fields() -> None:
    out = target.convert_to_tides(_input_df())
    row = out.iloc[0]
    assert row["service_date"] == "2025-01-15"
    assert row["vehicle_id"] == "7785"
    assert row["route_id"] == "301"
    assert row["direction_id"] == 0
    assert row["block_id"] == "B1"
    assert row["operator_id"] == "OP1"
    assert row["trip_end_stop_id"] == "S100"
    assert row["trip_type"] == "In service"
    assert row["schedule_relationship"] == "Scheduled"
    assert row["schedule_trip_start"] == "2025-01-15T04:02:00"
    assert row["actual_trip_end"] == "2025-01-15T04:46:00"


def test_convert_to_tides_missing_required_column_raises() -> None:
    df = _input_df().drop(columns=["Vehicle"])
    with pytest.raises(ValueError, match="Vehicle"):
        target.convert_to_tides(df)


def test_convert_to_tides_drops_rows_without_vehicle(caplog) -> None:
    df = _input_df()
    df.loc[0, "Vehicle"] = ""
    with caplog.at_level("WARNING"):
        out = target.convert_to_tides(df)
    assert len(out) == 1
    assert "missing Vehicle" in caplog.text


def test_convert_to_tides_drops_undatable_rows(caplog) -> None:
    df = _input_df()
    df.loc[0, "Scheduled Start Time"] = "garbage"
    df.loc[0, "Actual Start Time"] = "garbage"
    with caplog.at_level("WARNING"):
        out = target.convert_to_tides(df)
    assert len(out) == 1
    assert "Dropping 1 rows" in caplog.text


def test_convert_to_tides_falls_back_to_actual_start_for_dating() -> None:
    df = _input_df()
    df.loc[0, "Scheduled Start Time"] = ""
    out = target.convert_to_tides(df)
    assert out.iloc[0]["service_date"] == "2025-01-15"


def test_convert_to_tides_dates_owl_trip_to_previous_service_day() -> None:
    """A trip starting at 00:30 on the 16th runs on the 15th's service day."""
    df = _input_df()
    df.loc[0, "Scheduled Start Time"] = "1/16/2025 12:30:00 AM"
    df.loc[0, "Actual Start Time"] = "1/16/2025 12:31:00 AM"
    out = target.convert_to_tides(df)
    assert list(out["service_date"]) == ["2025-01-15", "2025-01-15"]
    # Timestamps keep their real calendar date.
    assert out.iloc[0]["schedule_trip_start"] == "2025-01-16T00:30:00"


def test_service_date_from_start_splits_at_the_day_start_hour() -> None:
    starts = pd.to_datetime(["2025-01-16 02:59", "2025-01-16 03:00", "2025-01-16 23:59"])
    out = target.service_date_from_start(pd.Series(starts), 3)
    assert list(out) == ["2025-01-15", "2025-01-16", "2025-01-16"]


def test_service_date_from_start_zero_uses_calendar_date() -> None:
    starts = pd.Series(pd.to_datetime(["2025-01-16 00:30"]))
    assert list(target.service_date_from_start(starts, 0)) == ["2025-01-16"]


@pytest.mark.parametrize("hour", [-1, 24, 2.5])
def test_service_date_from_start_rejects_invalid_hour(hour) -> None:
    starts = pd.Series(pd.to_datetime(["2025-01-16 00:30"]))
    with pytest.raises(ValueError, match="SERVICE_DAY_START_HOUR"):
        target.service_date_from_start(starts, hour)


def test_convert_to_tides_warns_on_repeated_trip_and_vehicle(caplog) -> None:
    """Two rows with the same date, TripID, and vehicle cannot get distinct IDs."""
    df = pd.concat([_input_df().iloc[[0]]] * 2, ignore_index=True)
    with caplog.at_level("WARNING"):
        out = target.convert_to_tides(df)
    assert len(out) == 2
    assert out["trip_id_performed"].iloc[0] == out["trip_id_performed"].iloc[1]
    assert "likely duplicate export rows" in caplog.text


# ---------------------------------------------------------------------------
# main (CSV entry point)
# ---------------------------------------------------------------------------


def test_main_reads_identifiers_as_text(tmp_path, monkeypatch) -> None:
    """Leading zeros survive the CSV round trip instead of being parsed as numbers."""
    input_csv = tmp_path / "Event Runtime Analysis.csv"
    df = _input_df()
    df["TripID"] = ["00123", "0456", "0789"]
    df["Block"] = ["007", "008", ""]
    df.to_csv(input_csv, index=False)
    monkeypatch.setattr(target, "INPUT_CSV", input_csv)
    monkeypatch.setattr(target, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(target, "OUTPUT_CSV", tmp_path / "trips_performed.csv")

    assert target.main() == 0
    out = pd.read_csv(tmp_path / "trips_performed.csv", dtype=str)
    assert list(out["trip_id_scheduled"]) == ["00123", "0456"]
    assert out["trip_id_performed"].str.startswith("perf_").all()
    log = (tmp_path / "trips_performed_runlog.txt").read_text(encoding="utf-8")
    assert "TRIP_ID_MODE: hashed" in log
    assert list(out["block_id"]) == ["007", "008"]
