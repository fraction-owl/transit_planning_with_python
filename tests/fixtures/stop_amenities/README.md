# Stop amenities fixture

This is a synthetic test case for the [draft GTFS amenities proposal](https://github.com/google/transit/issues/608), reviewed December 17, 2026. Use it with the baseline feed in `tests/fixtures/gtfs_basic/`, which stays unchanged. `tests/test_stop_amenities_helpers.py`, `tests/test_stop_upgrades_survey.py`, `tests/test_stop_upgrades_flagger.py` and `tests/test_run_planning_tools.py` use it.

## Contents and assumptions

- `stop_amenities.txt` contains long-form draft rows keyed by GTFS stop_id. S10 deliberately has no inventory.
- `stop_usage.csv` uses STOP_ID for public stop_code. XBOARDINGS represents synthetic average weekday boardings. Each code has exactly one row.
- `expected_shelter.csv` preserves the four draft states. One stop is a candidate and four require review at a threshold of 25.
- `expected_legacy.csv` is the same inventory in the wide layout the scripts already read. It maps GTFS seating to the legacy BENCH field as a compatibility proxy and treats nearby as UNKNOWN for review. It explicitly marks all PAD entries unknown.
- `stop_improvement_standards.txt` illustrates the optional standards file with the default thresholds.
- `gtfs_basic` has no stations. Tests of station and child records add one to a temporary copy of its `stops.txt`. A station and child that disagree become `conflicting` and are reviewed, never flagged.

With all ten served stops, the shelter inventory reconciles to 3 present, 3 absent, 1 nearby and 3 unknown. S10 counts as unknown. At 25 boardings only S2 is a candidate, S3 is below the threshold, and S4, S5, S6 and S10 need review. At 26, S2 leaves the candidates and S6 leaves review. The inventory counts do not change.
