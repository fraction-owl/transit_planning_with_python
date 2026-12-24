"""Tests for synthetic_stop_event_ridership.py on small hand-checkable fixtures.

The base world is one week (Mon 2026-01-05 to Sun 2026-01-11) on route ``010``:

- Weekdays run four trips: NB_AM (dir 0, S1 07:00, S2 07:10), NB_MD (dir 0, S1 10:00,
  S2 10:10), SB_AM (dir 1, S2 07:30, S3 07:40) and SB_MD (dir 1, S2 10:30, S3 10:40).
  Saturday runs NB_MD only; Sunday runs SB_MD only.
- GTFS stop_ids S1/S2/S3/S4 carry stop_codes 0101/0102/0103/0104.
- The signup (average-day totals, one serviced event per stratum per day) gives
  weekday boardings of 19 and alightings of 21 per day, Saturday 4 / 4, Sunday 3 / 3.
- NTD: Weekday 114 over 5 days, Saturday 5 over 1 day, Sunday 9 over 1 day.

So the weekday signup-weighted events sum to 5 x 19 = 95 boardings and the weekday
calibration factor is 114 / 95 = 1.2; Saturday 5 / 4 = 1.25; Sunday 9 / 3 = 3.0.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from scripts.ridership_tools import synthetic_stop_event_ridership as mod

WEEKDAYS = [dt.date(2026, 1, d) for d in range(5, 10)]
SATURDAY = dt.date(2026, 1, 10)
SUNDAY = dt.date(2026, 1, 11)

TRIPS = {
    "NB_AM": ("0", [("S1", "07:00"), ("S2", "07:10")]),
    "NB_MD": ("0", [("S1", "10:00"), ("S2", "10:10")]),
    "SB_AM": ("1", [("S2", "07:30"), ("S3", "07:40")]),
    "SB_MD": ("1", [("S2", "10:30"), ("S3", "10:40")]),
}

SIGNUP_COLUMNS = [
    "ROUTE_NAME",
    "DIRECTION_NAME",
    "STOP_ID",
    "TIME_PERIOD",
    "SERVICE_PERIOD",
    "BOARD_ALL",
    "ALIGHT_ALL",
    "AVG_SERVICED",
]

BASE_SIGNUP = [
    ("010", "NORTHBOUND", "0101", "AM PEAK", "Weekday", 6, 0, 1),
    ("010", "NORTHBOUND", "0102", "AM PEAK", "Weekday", 2, 8, 1),
    ("010", "NORTHBOUND", "0101", "MIDDAY", "Weekday", 3, 0, 1),
    ("010", "NORTHBOUND", "0102", "MIDDAY", "Weekday", 1, 4, 1),
    ("010", "SOUTHBOUND", "0102", "AM PEAK", "Weekday", 5, 1, 1),
    ("010", "SOUTHBOUND", "0103", "AM PEAK", "Weekday", 0, 6, 1),
    ("010", "SOUTHBOUND", "0102", "MIDDAY", "Weekday", 2, 0, 1),
    ("010", "SOUTHBOUND", "0103", "MIDDAY", "Weekday", 0, 2, 1),
    ("010", "NORTHBOUND", "0101", "MIDDAY", "Saturday", 4, 0, 1),
    ("010", "NORTHBOUND", "0102", "MIDDAY", "Saturday", 0, 4, 1),
    ("010", "SOUTHBOUND", "0102", "MIDDAY", "Sunday", 3, 0, 1),
    ("010", "SOUTHBOUND", "0103", "MIDDAY", "Sunday", 0, 3, 1),
]

BASE_NTD = [
    ("010", "2026-01-01", "Weekday", 114, 5),
    ("010", "2026-01-01", "Saturday", 5, 1),
    ("010", "2026-01-01", "Sunday", 9, 1),
]

CROSSWALK = {"NORTHBOUND": "0", "SOUTHBOUND": "1"}


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def base_plan() -> list[tuple[dt.date, str, str]]:
    """Return (date, trip name, route_id) for every trip in the base week."""
    plan = [(d, name, "010") for d in WEEKDAYS for name in TRIPS]
    plan.append((SATURDAY, "NB_MD", "010"))
    plan.append((SUNDAY, "SB_MD", "010"))
    return plan


def tides_tables(
    plan: list[tuple[dt.date, str, str]],
    trips_without_visits: tuple[tuple[dt.date, str], ...] = (),
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build TIDES stop_visits and trips_performed for *plan*."""
    visits: list[dict[str, Any]] = []
    trips: list[dict[str, Any]] = []
    for date, name, route in plan:
        direction, stops = TRIPS[name]
        trip_id = f"{date:%Y%m%d}_{route}_{name}"
        trips.append(
            {
                "service_date": date.isoformat(),
                "trip_id_performed": trip_id,
                "trip_id_scheduled": f"{route}_{name}",
                "route_id": route,
                "direction_id": direction,
                "trip_type": "In service",
                "schedule_relationship": "Scheduled",
            }
        )
        if (date, name) in trips_without_visits:
            continue
        for seq, (stop, hhmm) in enumerate(stops, start=1):
            stamp = f"{date.isoformat()}T{hhmm}:00"
            visits.append(
                {
                    # US-style dates, as in the CLEVER sample, against ISO dates in trips.
                    "service_date": f"{date.month}/{date.day}/{date.year}",
                    "trip_id_performed": trip_id,
                    "trip_stop_sequence": str(seq),
                    "stop_id": stop,
                    "schedule_arrival_time": stamp,
                    "schedule_departure_time": stamp,
                    "actual_arrival_time": stamp,
                    "actual_departure_time": stamp,
                    "boarding_1": "",
                    "alighting_1": "",
                    "schedule_relationship": "Scheduled",
                }
            )
    return pd.DataFrame(visits), pd.DataFrame(trips)


def write_gtfs(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stops.txt").write_text(
        "stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type\n"
        "S1,0101,First St,38.90,-77.00,0\n"
        "S2,0102,Second St,38.90,-77.01,0\n"
        "S3,0103,Third St,38.90,-77.02,0\n"
        "S4,0104,Fourth St,38.90,-77.03,0\n"
        # A station sharing a platform's code is not a boarding location.
        "ST2,0102,Second St Station,38.90,-77.01,1\n",
        encoding="utf-8",
    )
    (folder / "routes.txt").write_text(
        "route_id,route_short_name,route_type\n010,10,3\n", encoding="utf-8"
    )
    return folder


def write_world(
    tmp_path: Path,
    *,
    plan: list[tuple[dt.date, str, str]] | None = None,
    visits: pd.DataFrame | None = None,
    trips: pd.DataFrame | None = None,
    signup: list[tuple[Any, ...]] | None = None,
    ntd: list[tuple[Any, ...]] | None = None,
    fmt: str = "csv",
) -> dict[str, Path]:
    """Write every input for one run and return their paths."""
    if visits is None or trips is None:
        visits, trips = tides_tables(plan if plan is not None else base_plan())
    inputs = tmp_path / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    paths = {
        "visits": inputs / f"stop_visits.{fmt}",
        "trips": inputs / f"trips_performed.{fmt}",
        "signup": inputs / "signup.csv",
        "ntd": inputs / "all_routes_monthly_long.csv",
        "gtfs": write_gtfs(inputs / "gtfs"),
        "out": tmp_path / "out",
    }
    if fmt == "parquet":
        visits.astype(str).to_parquet(paths["visits"], index=False)
        trips.astype(str).to_parquet(paths["trips"], index=False)
    else:
        visits.to_csv(paths["visits"], index=False)
        trips.to_csv(paths["trips"], index=False)
    pd.DataFrame(signup if signup is not None else BASE_SIGNUP, columns=SIGNUP_COLUMNS).to_csv(
        paths["signup"], index=False
    )
    ntd_frame = pd.DataFrame(
        ntd if ntd is not None else BASE_NTD,
        columns=["route", "period_dt", "service_period", "mth_board", "days"],
    )
    ntd_frame["missing_value_rows"] = 0
    ntd_frame.to_csv(paths["ntd"], index=False)
    return paths


def make_settings(paths: dict[str, Path], **overrides: Any) -> mod.ModelSettings:
    periods, source = mod.resolve_time_periods(None, None, mod.TIME_PERIODS)
    values: dict[str, Any] = {
        "stop_visits_path": paths["visits"],
        "trips_performed_path": paths["trips"],
        "signup_path": paths["signup"],
        "ntd_monthly_long_path": paths["ntd"],
        "output_dir": paths["out"],
        "periods": periods,
        "periods_source": source,
        "gtfs_path": paths["gtfs"],
        "route_key": "route_id",
        "direction_crosswalk": CROSSWALK,
    }
    values.update(overrides)
    return mod.ModelSettings(**values)


def run(
    tmp_path: Path, settings_overrides: dict[str, Any] | None = None, **world: Any
) -> mod.ModelResults:
    paths = write_world(tmp_path, **world)
    return mod.run_model(make_settings(paths, **(settings_overrides or {})))


def event(results: mod.ModelResults, date: dt.date, name: str, stop_code: str) -> pd.Series:
    events = results.events
    hit = events[
        (events["service_date"] == date.isoformat())
        & (events["trip_id_performed"].str.endswith(name))
        & (events["stop_code"] == stop_code)
    ]
    assert len(hit) == 1, hit
    return hit.iloc[0]


def group(results: mod.ModelResults, service_period: str, route: str = "010") -> pd.Series:
    qa = results.qa
    hit = qa[(qa["route"] == route) & (qa["service_period"] == service_period)]
    assert len(hit) == 1, qa
    return hit.iloc[0]


# ---------------------------------------------------------------------------
# 1, 4, 5, 6: exact matching across service periods, directions and periods
# ---------------------------------------------------------------------------


def test_exact_matching_assigns_signup_rates(tmp_path: Path) -> None:
    results = run(tmp_path)
    events = results.events
    assert len(events) == 5 * 8 + 2 + 2
    assert set(events["model_match_level"]) == {"exact"}
    first = event(results, WEEKDAYS[0], "NB_AM", "0101")
    assert first["base_boardings_per_event"] == pytest.approx(6.0)
    assert first["base_alightings_per_event"] == pytest.approx(0.0)
    assert first["time_period"] == "AM Peak"
    assert first["time_period_basis"] == "scheduled"


def test_weekday_saturday_and_sunday_are_calibrated_separately(tmp_path: Path) -> None:
    results = run(tmp_path)
    assert group(results, "Weekday")["calibration_factor"] == pytest.approx(114 / 95)
    assert group(results, "Saturday")["calibration_factor"] == pytest.approx(1.25)
    assert group(results, "Sunday")["calibration_factor"] == pytest.approx(3.0)
    assert set(results.qa["calibration_status"]) == {"calibrated"}
    # 3.0 is above CALIBRATION_FACTOR_WARN_HIGH: a warning flag, not a rejection.
    assert "calibration_factor_high" in group(results, "Sunday")["qa_flags"]
    assert event(results, SATURDAY, "NB_MD", "0101")["service_period"] == "Saturday"


def test_directions_at_the_same_stop_keep_their_own_rates(tmp_path: Path) -> None:
    results = run(tmp_path)
    northbound = event(results, WEEKDAYS[0], "NB_AM", "0102")
    southbound = event(results, WEEKDAYS[0], "SB_AM", "0102")
    assert northbound["direction_id"] == "0"
    assert southbound["direction_id"] == "1"
    assert northbound["base_boardings_per_event"] == pytest.approx(2.0)
    assert southbound["base_boardings_per_event"] == pytest.approx(5.0)


def test_time_periods_use_scheduled_time_before_observed_time(tmp_path: Path) -> None:
    visits, trips = tides_tables(base_plan())
    am = visits["trip_id_performed"].str.endswith("NB_AM") & (visits["stop_id"] == "S1")
    md = visits["trip_id_performed"].str.endswith("NB_MD") & (visits["stop_id"] == "S1")
    first_am = am & (visits["service_date"] == "1/5/2026")
    first_md = md & (visits["service_date"] == "1/5/2026")
    # A late bus: scheduled 08:55 (AM Peak), actually there at 09:20 (Midday).
    visits.loc[first_am, ["schedule_arrival_time", "schedule_departure_time"]] = (
        "2026-01-05T08:55:00"
    )
    visits.loc[first_am, ["actual_arrival_time", "actual_departure_time"]] = "2026-01-05T09:20:00"
    # No scheduled time: the observed time places the event, and says so.
    visits.loc[first_md, ["schedule_arrival_time", "schedule_departure_time"]] = ""
    results = run(tmp_path, visits=visits, trips=trips)

    late = event(results, WEEKDAYS[0], "NB_AM", "0101")
    assert late["time_period"] == "AM Peak"
    assert late["time_period_basis"] == "scheduled"
    assert late["base_boardings_per_event"] == pytest.approx(6.0)
    fallback = event(results, WEEKDAYS[0], "NB_MD", "0101")
    assert fallback["time_period"] == "Midday"
    assert fallback["time_period_basis"] == "observed"
    assert fallback["base_boardings_per_event"] == pytest.approx(3.0)
    weekday = group(results, "Weekday")
    assert weekday["events_time_period_from_observed_time"] == 1
    assert "time_period_from_observed_time" in weekday["qa_flags"]


# ---------------------------------------------------------------------------
# 11, 12: calibration factor math and reconciliation
# ---------------------------------------------------------------------------


def test_800_signup_weighted_boardings_and_1000_ntd_give_factor_1_25(tmp_path: Path) -> None:
    # One stratum: 40 average-day boardings over 10 serviced events -> 4 per event.
    # 10 events a day on 20 weekdays = 200 events = 800 signup-weighted boardings.
    dates = [d for d in (dt.date(2026, 2, 1) + dt.timedelta(n) for n in range(28))]
    dates = [d for d in dates if d.weekday() < 5][:20]
    visits_rows, trip_rows = [], []
    for date in dates:
        for k in range(10):
            trip_id = f"{date:%Y%m%d}_T{k}"
            hhmm = f"{10 + k // 2:02d}:{(k % 2) * 30:02d}"
            trip_rows.append(
                {
                    "service_date": date.isoformat(),
                    "trip_id_performed": trip_id,
                    "route_id": "020",
                    "direction_id": "0",
                }
            )
            visits_rows.append(
                {
                    "service_date": date.isoformat(),
                    "trip_id_performed": trip_id,
                    "trip_stop_sequence": "1",
                    "stop_id": "S1",
                    "schedule_departure_time": f"{date.isoformat()}T{hhmm}:00",
                }
            )
    signup = [("020", "NORTHBOUND", "0101", "MIDDAY", "Weekday", 40, 40, 10)]
    ntd = [("020", "2026-02-01", "Weekday", 1000, 20)]
    results = run(
        tmp_path,
        visits=pd.DataFrame(visits_rows),
        trips=pd.DataFrame(trip_rows),
        signup=signup,
        ntd=ntd,
    )
    qa = group(results, "Weekday", route="020")
    assert qa["uncalibrated_modeled_boardings"] == pytest.approx(800.0)
    assert qa["calibration_factor"] == pytest.approx(1.25)
    assert results.events["modeled_boardings"].sum() == pytest.approx(1000.0)
    assert results.events["modeled_boardings"].tolist() == pytest.approx([5.0] * 200)
    assert qa["reconciliation_difference"] == pytest.approx(0.0, abs=1e-9)
    assert qa["events_per_signup_stop_event"] == pytest.approx(1.0)


def test_calibrated_events_reconcile_to_every_ntd_total(tmp_path: Path) -> None:
    results = run(tmp_path)
    sums = results.events.groupby("service_period")["modeled_boardings"].sum()
    assert sums["Weekday"] == pytest.approx(114.0)
    assert sums["Saturday"] == pytest.approx(5.0)
    assert sums["Sunday"] == pytest.approx(9.0)
    assert results.qa["reconciliation_difference"].abs().max() < 1e-9
    assert event(results, WEEKDAYS[0], "NB_AM", "0101")["modeled_boardings"] == pytest.approx(7.2)


# ---------------------------------------------------------------------------
# 13: alighting calibration modes
# ---------------------------------------------------------------------------


def test_reconcile_to_boardings_makes_alightings_sum_to_ntd(tmp_path: Path) -> None:
    results = run(tmp_path)
    weekday = group(results, "Weekday")
    assert weekday["uncalibrated_modeled_alightings"] == pytest.approx(105.0)
    assert weekday["alighting_calibration_factor"] == pytest.approx(114 / 105)
    assert weekday["calibrated_modeled_alightings"] == pytest.approx(114.0)
    stop = event(results, WEEKDAYS[0], "NB_AM", "0102")
    assert stop["modeled_alightings"] == pytest.approx(8 * 114 / 105)


def test_same_factor_keeps_the_signup_alighting_imbalance(tmp_path: Path) -> None:
    results = run(tmp_path, {"alighting_calibration": "same_factor"})
    weekday = group(results, "Weekday")
    assert weekday["alighting_calibration_factor"] == pytest.approx(1.2)
    assert weekday["calibrated_modeled_alightings"] == pytest.approx(105 * 1.2)
    assert weekday["calibrated_modeled_boardings"] == pytest.approx(114.0)


# ---------------------------------------------------------------------------
# 7: a missed trip has no events
# ---------------------------------------------------------------------------


def test_missed_trip_gets_no_events_and_the_rest_are_calibrated(tmp_path: Path) -> None:
    plan = [p for p in base_plan() if not (p[0] == WEEKDAYS[1] and p[1] == "NB_AM")]
    results = run(tmp_path, plan=plan)
    events = results.events
    assert not events["trip_id_performed"].str.startswith("20260106_010_NB_AM").any()
    weekday = group(results, "Weekday")
    # 95 minus the missed trip's 6 + 2 boardings.
    assert weekday["uncalibrated_modeled_boardings"] == pytest.approx(87.0)
    assert weekday["calibration_factor"] == pytest.approx(114 / 87)
    assert events.loc[events["service_period"] == "Weekday", "modeled_boardings"].sum() == (
        pytest.approx(114.0)
    )
    # The coverage gap shows: 38 events on 5 dates against 8 signup events a day.
    assert weekday["observed_stop_events"] == 38
    assert weekday["events_per_signup_stop_event"] == pytest.approx(38 / 40)


def test_trip_without_stop_visits_shows_in_trip_coverage(tmp_path: Path) -> None:
    visits, trips = tides_tables(base_plan(), trips_without_visits=((WEEKDAYS[1], "NB_AM"),))
    results = run(tmp_path, visits=visits, trips=trips)
    weekday = group(results, "Weekday")
    assert weekday["trips_performed_in_service"] == 20
    assert weekday["trips_with_stop_events"] == 19
    assert weekday["pct_trips_with_stop_events"] == pytest.approx(95.0)


# ---------------------------------------------------------------------------
# 8: unmatched events stay blank, never zero
# ---------------------------------------------------------------------------


def test_unmatched_event_stays_blank_and_is_reported(tmp_path: Path) -> None:
    visits, trips = tides_tables(base_plan())
    extra = visits.iloc[[0]].copy()
    extra[["trip_stop_sequence", "stop_id"]] = ["3", "S4"]
    visits = pd.concat([visits, extra], ignore_index=True)
    results = run(tmp_path, visits=visits, trips=trips)

    stray = event(results, WEEKDAYS[0], "NB_AM", "0104")
    assert stray["model_match_level"] == "unmatched"
    assert stray["unmatched_reason"] == "stop_not_on_route_in_signup"
    assert pd.isna(stray["base_boardings_per_event"])
    assert pd.isna(stray["modeled_boardings"])
    assert list(results.unmatched["stop_code"]) == ["0104"]
    weekday = group(results, "Weekday")
    assert weekday["unmatched_stop_events"] == 1
    assert weekday["calibration_factor"] == pytest.approx(1.2)


def test_holiday_events_are_not_treated_as_weekdays(tmp_path: Path) -> None:
    holiday = WEEKDAYS[4]
    results = run(tmp_path, {"holidays": (holiday,)})
    friday = results.events[results.events["service_date"] == holiday.isoformat()]
    assert set(friday["service_period"]) == {"Holiday"}
    assert set(friday["service_period_basis"]) == {"holiday_list"}
    assert set(friday["unmatched_reason"]) == {"service_period_not_in_signup"}
    assert friday["modeled_boardings"].isna().all()

    as_sunday = run(tmp_path / "b", {"holidays": (holiday,), "holiday_service_period": "Sunday"})
    friday = as_sunday.events[as_sunday.events["service_date"] == holiday.isoformat()]
    assert set(friday["service_period"]) == {"Sunday"}
    sb_md = friday[friday["trip_id_performed"].str.endswith("SB_MD")]
    assert set(sb_md["model_match_level"]) == {"exact"}


def test_fallback_without_direction_is_explicit_and_recorded(tmp_path: Path) -> None:
    # Drop the weekday southbound rows at stop 0102; only the northbound ones remain.
    signup = [r for r in BASE_SIGNUP if r[1:3] != ("SOUTHBOUND", "0102") or r[4] != "Weekday"]
    exact_only = run(tmp_path, signup=signup)
    stop = event(exact_only, WEEKDAYS[0], "SB_AM", "0102")
    assert stop["unmatched_reason"] == "direction_not_in_signup"
    assert pd.isna(stop["modeled_boardings"])

    fallback = run(tmp_path / "b", {"match_fallbacks": ("drop_direction",)}, signup=signup)
    stop = event(fallback, WEEKDAYS[0], "SB_AM", "0102")
    assert stop["model_match_level"] == "route_stop_period_service"
    assert stop["base_boardings_per_event"] == pytest.approx(2.0)  # the northbound rate
    assert event(fallback, WEEKDAYS[0], "NB_AM", "0101")["model_match_level"] == "exact"
    weekday = group(fallback, "Weekday")
    assert weekday["matched_fallback_events"] == 10
    assert weekday["calibrated_modeled_boardings"] == pytest.approx(114.0)


def test_missing_time_period_for_a_present_direction_is_reported(tmp_path: Path) -> None:
    signup = [r for r in BASE_SIGNUP if r[:4] != ("010", "SOUTHBOUND", "0102", "AM PEAK")]
    results = run(tmp_path, signup=signup)
    stop = event(results, WEEKDAYS[0], "SB_AM", "0102")
    assert stop["unmatched_reason"] == "time_period_not_in_signup"


# ---------------------------------------------------------------------------
# 9, 10: calibration safeguards
# ---------------------------------------------------------------------------


def test_missing_ntd_total_leaves_the_group_uncalibrated(tmp_path: Path) -> None:
    ntd = [r for r in BASE_NTD if r[2] != "Saturday"]
    results = run(tmp_path, ntd=ntd)
    saturday = group(results, "Saturday")
    assert saturday["calibration_status"] == "not_calibrated"
    assert "ntd_total_missing" in saturday["not_calibrated_reasons"]
    events = results.events[results.events["service_period"] == "Saturday"]
    assert events["modeled_boardings"].isna().all()
    assert events["base_boardings_per_event"].notna().all()
    assert group(results, "Weekday")["calibration_status"] == "calibrated"


def test_positive_ntd_with_zero_modeled_denominator_is_not_calibrated(tmp_path: Path) -> None:
    signup = [
        r[:5] + (0, 2, 1) if r[4] == "Saturday" else r  # no Saturday boardings in the signup
        for r in BASE_SIGNUP
    ]
    results = run(tmp_path, signup=signup)
    saturday = group(results, "Saturday")
    assert saturday["uncalibrated_modeled_boardings"] == 0
    assert "zero_modeled_denominator" in saturday["not_calibrated_reasons"]
    assert pd.isna(saturday["calibration_factor"])


def test_negative_and_zero_ntd_totals_are_not_calibrated(tmp_path: Path) -> None:
    ntd = [
        ("010", "2026-01-01", "Weekday", -5, 5),
        ("010", "2026-01-01", "Saturday", 0, 1),
        ("010", "2026-01-01", "Sunday", 9, 1),
    ]
    results = run(tmp_path, ntd=ntd)
    assert "ntd_total_negative" in group(results, "Weekday")["not_calibrated_reasons"]
    assert "ntd_total_zero" in group(results, "Saturday")["not_calibrated_reasons"]
    assert group(results, "Sunday")["calibration_status"] == "calibrated"


def test_low_service_day_coverage_blocks_calibration(tmp_path: Path) -> None:
    plan = [p for p in base_plan() if p[0] not in WEEKDAYS[:2]]  # 3 of 5 NTD weekdays
    results = run(tmp_path, plan=plan)
    weekday = group(results, "Weekday")
    assert weekday["pct_ntd_service_days_observed"] == pytest.approx(60.0)
    assert "low_service_day_coverage" in weekday["not_calibrated_reasons"]
    lenient = run(tmp_path / "b", {"min_service_day_coverage_pct": 50.0}, plan=plan)
    assert group(lenient, "Weekday")["calibration_status"] == "calibrated"


def test_timepoint_only_events_block_calibration_by_signup_coverage(tmp_path: Path) -> None:
    visits, trips = tides_tables(base_plan())
    visits = visits[visits["stop_id"] != "S2"]  # AVL that records S1 and S3 only
    results = run(tmp_path, visits=visits, trips=trips)
    weekday = group(results, "Weekday")
    # Signup weekday boardings at 0101 and 0103 are 9 of 19.
    assert weekday["pct_signup_boardings_at_observed_strata"] == pytest.approx(100 * 9 / 19)
    assert "low_signup_boardings_coverage" in weekday["not_calibrated_reasons"]


def test_signup_rates_option_marks_uncalibrated_values(tmp_path: Path) -> None:
    ntd = [r for r in BASE_NTD if r[2] != "Saturday"]
    results = run(tmp_path, {"not_calibrated_groups": "signup_rates"}, ntd=ntd)
    saturday = results.events[results.events["service_period"] == "Saturday"]
    assert set(saturday["ridership_source"]) == {"signup_profile_uncalibrated"}
    assert saturday["modeled_boardings"].tolist() == pytest.approx([4.0, 0.0])
    weekday = results.events[results.events["service_period"] == "Weekday"]
    assert set(weekday["ridership_source"]) == {"signup_profile_calibrated_to_ntd"}


# ---------------------------------------------------------------------------
# 2, 3: stop keys and leading zeros
# ---------------------------------------------------------------------------


def test_stop_code_and_stop_id_keys_give_the_same_model(tmp_path: Path) -> None:
    by_code = run(tmp_path)
    by_id = run(tmp_path / "b", {"stop_key": "stop_id"})
    assert "stop_code" in by_code.events.columns
    assert "stop_code" not in by_id.events.columns
    assert set(by_id.events["stop_id"]) == {"S1", "S2", "S3"}
    keys = ["service_date", "trip_id_performed", "trip_stop_sequence"]
    left = by_code.events.set_index(keys)["modeled_boardings"].sort_index()
    right = by_id.events.set_index(keys)["modeled_boardings"].sort_index()
    pd.testing.assert_series_equal(left, right)
    assert set(by_id.facilities["stop_id"]) == {"S1", "S2", "S3"}


def test_stop_code_shared_by_two_stop_ids_cannot_become_a_stop_id(tmp_path: Path) -> None:
    paths = write_world(tmp_path)
    stops = paths["gtfs"] / "stops.txt"
    stops.write_text(
        stops.read_text(encoding="utf-8") + "S2B,0102,Second St Far Side,38.9,-77.01,0\n",
        encoding="utf-8",
    )
    results = mod.run_model(make_settings(paths, stop_key="stop_id"))
    assert "S2" not in set(results.facilities["stop_id"])
    s2 = results.events[results.events["stop_id"] == "S2"]
    assert set(s2["unmatched_reason"]) == {"stop_not_on_route_in_signup"}


def test_leading_zeros_survive_to_the_written_files(tmp_path: Path) -> None:
    paths = write_world(tmp_path)
    results = mod.run_model(make_settings(paths))
    mod.write_outputs(results, make_settings(paths))
    events = pd.read_csv(paths["out"] / mod.EVENTS_FILENAME, dtype=str)
    assert set(events["route"]) == {"010"}
    assert set(events["stop_code"]) == {"0101", "0102", "0103"}
    facilities = pd.read_csv(paths["out"] / mod.FACILITIES_FILENAME, dtype=str)
    assert list(facilities["stop_code"]) == ["0101", "0102", "0103"]


# ---------------------------------------------------------------------------
# 14, 15: duplicate strata and ambiguous mappings
# ---------------------------------------------------------------------------


def test_duplicate_signup_strata_stop_the_run_by_default(tmp_path: Path) -> None:
    signup = [*BASE_SIGNUP, ("010", "NORTHBOUND", "0101", "AM PEAK", "Weekday", 2, 0, 1)]
    with pytest.raises(mod.InputDataError, match="more than one row"):
        run(tmp_path, signup=signup)


def test_duplicate_signup_strata_can_be_summed(tmp_path: Path) -> None:
    signup = [*BASE_SIGNUP, ("010", "NORTHBOUND", "0101", "AM PEAK", "Weekday", 2, 0, 1)]
    results = run(tmp_path, {"duplicate_signup_strata": "sum"}, signup=signup)
    # (6 + 2) boardings over (1 + 1) serviced events.
    assert event(results, WEEKDAYS[0], "NB_AM", "0101")["base_boardings_per_event"] == (
        pytest.approx(4.0)
    )


def test_two_signup_directions_on_one_event_direction_are_ambiguous(tmp_path: Path) -> None:
    signup = [*BASE_SIGNUP, ("010", "NB", "0101", "PM PEAK", "Weekday", 1, 0, 1)]
    crosswalk = {**CROSSWALK, "NB": "0"}
    with pytest.raises(mod.InputDataError, match="direction mapping is ambiguous"):
        run(tmp_path, {"direction_crosswalk": crosswalk}, signup=signup)


def test_route_crosswalk_csv_overrides_the_global_crosswalk(tmp_path: Path) -> None:
    crosswalk = tmp_path / "directions.csv"
    crosswalk.write_text(
        "route,signup_direction,event_direction\n010,NORTHBOUND,1\n010,SOUTHBOUND,0\n",
        encoding="utf-8",
    )
    results = run(tmp_path, {"direction_crosswalk_path": crosswalk})
    # The swapped mapping sends northbound signup rates to direction 1 events.
    assert event(results, WEEKDAYS[0], "SB_AM", "0102")["base_boardings_per_event"] == (
        pytest.approx(2.0)
    )


def test_auto_route_key_flags_a_value_that_is_one_id_and_another_short_name(
    tmp_path: Path,
) -> None:
    paths = write_world(tmp_path)
    # Route 010's short name is "10"; a second route's id is also "10".
    (paths["gtfs"] / "routes.txt").write_text(
        "route_id,route_short_name,route_type\n010,10,3\n10,99,3\n", encoding="utf-8"
    )
    signup = pd.read_csv(paths["signup"], dtype=str)
    signup["ROUTE_NAME"] = "10"
    signup.to_csv(paths["signup"], index=False)
    ntd = pd.read_csv(paths["ntd"], dtype=str)
    ntd["route"] = "10"
    ntd.to_csv(paths["ntd"], index=False)
    results = mod.run_model(make_settings(paths, route_key="auto"))
    assert set(results.events["unmatched_reason"]) == {"ambiguous_route_mapping"}
    assert results.events["modeled_boardings"].isna().all()
    assert (results.qa["calibration_status"] != "calibrated").all()

    clean = tmp_path / "clean"
    paths = write_world(clean)
    for name, column in (("signup", "ROUTE_NAME"), ("ntd", "route")):
        frame = pd.read_csv(paths[name], dtype=str)
        frame[column] = "10"
        frame.to_csv(paths[name], index=False)
    results = mod.run_model(make_settings(paths, route_key="auto"))
    assert set(results.events["route"]) == {"10"}
    assert set(results.qa["calibration_status"]) == {"calibrated"}


def test_repeated_ntd_rows_are_ambiguous_not_summed(tmp_path: Path) -> None:
    ntd = [*BASE_NTD, ("010", "2026-01-01", "Weekday", 50, 5)]
    results = run(tmp_path, ntd=ntd)
    weekday = group(results, "Weekday")
    assert "ntd_duplicate_rows" in weekday["not_calibrated_reasons"]
    assert pd.isna(weekday["calibration_factor"])


# ---------------------------------------------------------------------------
# Denominator semantics
# ---------------------------------------------------------------------------


def test_invalid_denominator_stops_or_is_excluded(tmp_path: Path) -> None:
    signup = [r[:7] + (0,) if r[2] == "0101" and r[4] == "Saturday" else r for r in BASE_SIGNUP]
    with pytest.raises(mod.InputDataError, match="zero or blank AVG_SERVICED"):
        run(tmp_path, signup=signup)
    results = run(tmp_path / "b", {"invalid_denominator_rows": "exclude"}, signup=signup)
    stop = event(results, SATURDAY, "NB_MD", "0101")
    assert stop["unmatched_reason"] == "signup_stratum_invalid_denominator"


def test_denominator_summed_over_signup_days_fails_the_check(tmp_path: Path) -> None:
    # AVG_SERVICED written as a 20-day total instead of a per-day average.
    signup = [r[:7] + (20,) for r in BASE_SIGNUP]
    results = run(tmp_path, signup=signup)
    assert group(results, "Weekday")["events_per_signup_stop_event"] == pytest.approx(0.05)
    # The calibrated values are unchanged (a uniform scale cancels) ...
    assert results.events["modeled_boardings"].sum() == pytest.approx(128.0)
    # ... but the run stops, because the field does not mean what the method needs.
    with pytest.raises(mod.InputDataError, match="not the average number"):
        mod.check_denominator(results.qa, make_settings(write_world(tmp_path / "b")))
    lines = mod.check_denominator(
        results.qa, make_settings(write_world(tmp_path / "c"), denominator_check="warn")
    )
    assert "median events_per_signup_stop_event 0.050" in lines[0]


# ---------------------------------------------------------------------------
# 18: facility stop summary
# ---------------------------------------------------------------------------


def test_facility_summary_sums_signup_averages_by_stop_and_service_period(
    tmp_path: Path,
) -> None:
    results = run(tmp_path)
    table = results.facilities.set_index("stop_code")
    assert list(table.columns[:3]) == [
        "average_weekday_boardings",
        "average_saturday_boardings",
        "average_sunday_boardings",
    ]
    assert table.loc["0101", "average_weekday_boardings"] == pytest.approx(9.0)
    assert table.loc["0102", "average_weekday_boardings"] == pytest.approx(10.0)
    assert table.loc["0102", "average_weekday_alightings"] == pytest.approx(13.0)
    assert table.loc["0101", "average_saturday_boardings"] == pytest.approx(4.0)
    assert table.loc["0101", "average_sunday_boardings"] == pytest.approx(0.0)
    assert table.loc["0103", "average_sunday_alightings"] == pytest.approx(3.0)
    assert set(table["source"]) == {"signup_average_day"}


def test_facility_summary_leaves_an_absent_service_period_blank(tmp_path: Path) -> None:
    signup = [r for r in BASE_SIGNUP if r[4] != "Sunday"]
    ntd = [r for r in BASE_NTD if r[2] != "Sunday"]
    results = run(tmp_path, signup=signup, ntd=ntd)
    assert results.facilities["average_sunday_boardings"].isna().all()


# ---------------------------------------------------------------------------
# 16, 17: end-to-end runs from CSV and Parquet
# ---------------------------------------------------------------------------


def cli_args(paths: dict[str, Path]) -> list[str]:
    return [
        "--stop-visits",
        str(paths["visits"]),
        "--trips-performed",
        str(paths["trips"]),
        "--signup",
        str(paths["signup"]),
        "--ntd-monthly-long",
        str(paths["ntd"]),
        "--gtfs-path",
        str(paths["gtfs"]),
        "--output-dir",
        str(paths["out"]),
        "--route-key",
        "route_id",
    ]


def test_main_writes_every_output_from_csv_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "DIRECTION_CROSSWALK", CROSSWALK)
    paths = write_world(tmp_path)
    before = {p: p.stat().st_mtime_ns for p in paths["visits"].parent.glob("*.csv")}
    assert mod.main(cli_args(paths)) == 0
    out = paths["out"]
    for name in (
        mod.EVENTS_FILENAME,
        mod.QA_FILENAME,
        mod.UNMATCHED_FILENAME,
        mod.FACILITIES_FILENAME,
        mod.RUN_LOG_FILENAME,
    ):
        assert (out / name).is_file(), name
    assert {p: p.stat().st_mtime_ns for p in before} == before  # inputs untouched

    events = pd.read_csv(out / mod.EVENTS_FILENAME, dtype=str)
    assert set(events["ridership_source"]) == {"signup_profile_calibrated_to_ntd"}
    assert set(events["ridership_is_observed"]) == {"False"}
    # No modeled column could be mistaken for an observed passenger count.
    observed_names = {"boardings", "alightings", "boarding_1", "alighting_1", "departure_load"}
    assert not {c.casefold() for c in events.columns} & observed_names
    assert "modeled_load" not in events.columns

    log = (out / mod.RUN_LOG_FILENAME).read_text(encoding="utf-8")
    assert "MODELED, NOT OBSERVED" in log
    assert "CONFIGURATION (verbatim from source)" in log
    assert "SIGNUP_EVENT_DENOMINATOR_FIELD" in log
    assert str(paths["visits"].resolve()) in log
    assert "AM PEAK -> AM Peak" in log
    assert "010: NORTHBOUND -> 0" in log


def test_main_stops_without_outputs_when_the_denominator_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "DIRECTION_CROSSWALK", CROSSWALK)
    paths = write_world(tmp_path, signup=[r[:7] + (20,) for r in BASE_SIGNUP])
    assert mod.main(cli_args(paths)) == 1
    assert not paths["out"].exists()
    assert mod.main([*cli_args(paths), "--denominator-check", "warn"]) == 0


def test_main_reports_a_missing_gtfs_feed_as_a_settings_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "DIRECTION_CROSSWALK", CROSSWALK)
    paths = write_world(tmp_path)
    args = cli_args(paths)
    args[args.index("--gtfs-path") + 1] = ""
    assert mod.main(args) == 2


def test_parquet_inputs_give_the_same_events_as_csv(tmp_path: Path) -> None:
    pytest.importorskip("pyarrow")
    csv_results = run(tmp_path / "csv")
    parquet_results = run(tmp_path / "parquet", fmt="parquet")
    pd.testing.assert_frame_equal(csv_results.events, parquet_results.events)
    pd.testing.assert_frame_equal(csv_results.qa, parquet_results.qa)


def test_signup_files_by_service_period(tmp_path: Path) -> None:
    paths = write_world(tmp_path)
    signup = pd.read_csv(paths["signup"], dtype=str)
    by_period: dict[str, str] = {}
    for period in ("Weekday", "Saturday", "Sunday"):
        path = tmp_path / f"signup_{period}.csv"
        frame = signup[signup["SERVICE_PERIOD"] == period]
        frame.drop(columns="SERVICE_PERIOD").to_csv(path, index=False)
        by_period[period.upper()] = str(path)
    results = mod.run_model(make_settings(paths, signup_paths_by_service_period=by_period))
    assert group(results, "Weekday")["calibration_factor"] == pytest.approx(1.2)
    assert group(results, "Sunday")["calibration_factor"] == pytest.approx(3.0)


def test_unknown_signup_time_period_label_stops_the_run(tmp_path: Path) -> None:
    signup = [*BASE_SIGNUP, ("010", "NORTHBOUND", "0101", "OWL", "Weekday", 1, 0, 1)]
    with pytest.raises(mod.InputDataError, match="'OWL' matches no time period"):
        run(tmp_path, signup=signup)
