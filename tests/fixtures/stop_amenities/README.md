# Stop amenities fixture

This is a synthetic test case for the [draft GTFS amenities proposal](https://github.com/google/transit/issues/608), reviewed December 17, 2026. Use it with the baseline feed in `tests/fixtures/gtfs/gtfs_basic/`, which stays unchanged. `tests/test_stop_amenities_helpers.py`, `tests/test_stop_upgrades_survey.py`, `tests/test_stop_upgrades_flagger.py` and `tests/test_run_planning_tools.py` use it.

## Contents and assumptions

- `stop_amenities.txt` contains long-form draft rows keyed by GTFS stop_id. S10 deliberately has no inventory.
- `stop_usage.csv` uses STOP_ID for public stop_code. XBOARDINGS represents synthetic average weekday boardings. Each code has exactly one row.
- `expected_shelter.csv` preserves the four draft states. One stop is a candidate and four require review at a threshold of 25.
- `expected_legacy.csv` is the same inventory in the wide layout the scripts already read. It treats seating as a proxy for BENCH and nearby as UNKNOWN for review. It explicitly marks all PAD entries unknown.
- `stop_improvement_standards.txt` illustrates the optional standards file with the default thresholds.

With all ten served stops, the shelter inventory reconciles to 3 present, 3 absent, 1 nearby and 3 unknown. S10 counts as unknown. At 25 boardings only S2 is a candidate, S3 is below the threshold, and S4, S5, S6 and S10 need review. At 26, S2 leaves the candidates and S6 leaves review. The inventory counts do not change.

## Import a completed checklist

Run this example from the repository root with Python and openpyxl installed.

```sh
python scripts/field_tools/import_stop_checklist.py \
  --feed tests/fixtures/gtfs/gtfs_basic \
  --inventory tests/fixtures/stop_amenities/stop_amenities.txt \
  --checklist tests/fixtures/stop_amenities/completed_checklist.xlsx \
  --output checklist-candidate
```

Compare the candidate inventory and review report in `checklist-candidate/` with
[expected_stop_amenities.txt](expected_stop_amenities.txt) and [expected_review.csv](expected_review.csv).
The [workbook](completed_checklist.xlsx) uses stop codes. The importer looks up each GTFS stop ID in the basic feed.

| Code | Stop | What to check |
| --- | --- | --- |
| 1001 | S1 | Entering N confirms the bench was removed. Seating changes from 1 to 2. |
| 1002 | S2 | The unchecked row produces no review entries, even with a prefilled Y. |
| 1004 | S4 | The cleared Y produces one review entry. Both status columns show 1 because seating stays on record. |
| 1010 | S10 | The first visit adds a nearby shelter (3) and explicitly unknown seating (0). |

Mark inspected stops with X. Leave unobserved amenities blank and enter N for a confirmed absence.
Use the original inventory when checking for cleared marks. Resolve flagged entries before publishing.
