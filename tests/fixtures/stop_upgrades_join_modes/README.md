# Stop-improvement join-key fixtures

Two deliberately adversarial, minimal GTFS Schedule feeds for integration-testing
`scripts/facilities_tools/stop_upgrades_flagger.py` with the **existing**
`tests/fixtures/avl_apc_exports/stop_usage_by_stop_id_sample.csv`.

| GTFS fixture | Field in `stops.txt` that matches ridership `STOP_ID` | Set `AMENITY_JOIN_FIELD` |
| --- | --- | --- |
| `gtfs_stop_code_join.zip` | `stop_code` | `stop_code` |
| `gtfs_stop_id_join.zip` | `stop_id` | `stop_id` |

Both ZIPs contain a small, internally consistent GTFS feed (`agency.txt`,
`calendar.txt`, `routes.txt`, `trips.txt`, `stops.txt`, `stop_times.txt`) and an
**experimental** `stop_amenities.txt` following google/transit issue #608.
That amenity table is not yet an official GTFS Schedule requirement.

**Why these feeds are not just a simple renaming exercise:** Both `stop_id` and
`stop_code` contain all five ridership stop IDs, but one column's values are
cyclically assigned to the *wrong* stops. If a caller uses the wrong join field,
the join still returns plausible rows. The resulting improvement flags are
incorrect instead of simply missing. This catches a particularly dangerous bug.
The synthetic feeds are *not* intended to represent real Fairfax stops;
stop coordinates are invented.

The five `STOP_ID` values in the AVL/APC fixture are `1257`, `2169`, `9839`,
`8434`, and `5572`. Each physical stop has the same amenity statuses in both
feeds; they are always referenced by GTFS `stop_id` inside `stop_amenities.txt`.
An extra inventory-only stop `9000` tests the Missing Ridership sheet.
`expected_flags.csv` provides the complete five-stop expected decision matrix.

## Expected behavior with correct joins

The default thresholds are shelter >=25, bench >=10, waste container >=10,
boarding pad >=1 **average weekday boardings**. The existing fixture's
`XBOARDINGS` is *assumed* to represent this metric for testing; its actual
measurement basis should be confirmed before using it to make real decisions.

For stop `5572` (`XBOARDINGS` approximately 12.354):

- Seating absent (`amenity_status=2`): `FLAG_BENCH=True`.
- Waste container nearby (`amenity_status=3`): `REVIEW_TRASHCAN=True`.
- Shelter absent, but below its threshold: `FLAG_SHELTER=False`.
- `PAD` remains `not_evaluated`: the proposed GTFS amenity table does not
  establish a boarding pad. Do not equate it with `ramps`.

The other four sample stops are all below the bench, waste-container, and
shelter thresholds, so they have no confirmed amenity upgrade flags.
The `Missing Ridership` worksheet should contain `9000` and `Inventory Issues`
should be empty. With the wrong join field, stop `5572` incorrectly appears to
have seating, and its bench flag disappears.

## Regenerate and test

From the repository root:

```bash
python dev_tools/generate_stop_upgrade_join_fixtures.py
python -m pytest tests/test_stop_upgrade_join_fixtures.py -q
python dev_tools/run_stop_upgrade_fixture_demo.py --output-dir stop_upgrade_demo
```

The last command creates two Excel workbooks and two text summaries using the
script's existing outputs. The tests deliberately do **not** rewrite the
existing AVL/APC ridership fixture or change the flagger's thresholds.

These fixtures cover alternative **ridership-to-GTFS** joins. Both feeds always
obey the same GTFS rule: `stop_amenities.stop_id` references `stops.stop_id`.
The `STOP_KEY` field in the APC sample is not used, because its semantics do not
match `STOP_ID` and have not been established independently.
