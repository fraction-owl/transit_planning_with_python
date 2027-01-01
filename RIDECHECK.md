# Prepare aggregate ridership

Use one signup or month of Ridecheck-style exports. These are aggregate
measurements. The converter never infers service dates or creates stop events.
It runs with openpyxl and has no GIS, pandas or TIDES dependency.

## Prepare a folder

Keep a separate folder for each reporting window. A folder label such as
`2026_JUN` does not establish the dates sampled. Under it, use any combination
of the following report folders. Put one .xlsx file directly under each
available day folder (`WKDY`, `SAT`, `SUN`, `HOL`). Long day names also work.
For example, use `ridership_by_route_and_stop/WKDY/export.xlsx`.
The [synthetic generator](dev_tools/generate_mock_ridecheck.md) produces an
alternative layout. Extract its ZIP and point at `signup_01`. Both layouts use
the same checks. Excel lock files beginning with `~$` are ignored.

| Folder | Detail per route and direction | Measures |
| --- | --- | --- |
| statistics_by_route_and_trip | Trip number or serial, start time, block | MAX_LOAD, optionally MAX_LOAD_P and ALL_RECORDS_MAX_LOAD |
| ridership_by_route_and_trip | Trip number or serial, start time, block | PASSENGERS_ON, optionally PASSENGERS_OFF |
| ridership_by_route_and_stop | Stop, TIME_PERIOD, sequence if present | BOARD_ALL, ALIGHT_ALL |
| stop_usage_by_stop_id | Stop | XBOARDINGS, XALIGHTINGS |

Use one visible sheet, unique headers on row 1 and values only. Export detail
with no totals or overlapping time periods. Retain identifiers as text,
especially leading zeros. Defaults are ROUTE_NAME and STOP_ID. Select
`--route-field ROUTE_NUMBER` or `--stop-field STOP_KEY` when appropriate.
Keep DIRECTION_NAME for direction splits, TRIP_NUMBER or SERIAL_NUMBER and
BLOCK for trips and SORT_ORDER for repeat stop visits. Without these fields
the remaining keys must uniquely identify the rows. Use Excel times or
HH:MM[:SS] in TRIP_START_TIME. Observation counts are retained when supplied.

## Run

```shell
python scripts/conversion_tools/prepare_ridecheck.py --input-folder data/signup_01 --output-dir results/first
```

Use a fresh output folder. Edit the configuration in the script or pass
`--period-type month` for a monthly export. Set `--start-date YYYY-MM-DD` and
`--end-date YYYY-MM-DD` together only when confirmed for the entire batch.
Leave both blank for unknown dates.

The default `--units unconfirmed` preserves detail and withholds boarding
and alighting sums. After verifying that detail rows are additive and share
one basis across files, use `--units daily_average` or `--units period_total`.
Separate batches if there are different units, overlapping records, different
sample windows or inconsistent mappings. The tool never expands averages
by trip counts or service days. A sum covers only the supplied records.
Missing rows cannot be detected from an undated export alone.

## Review

- Check `inventory.csv` first. A missing combination is optional. A malformed
  file or multiple candidates block that combination and return exit code 2.
  Correct the identified workbook and rerun into a fresh folder. Usable
  combinations remain available. Each detail CSV retains source line numbers.
- `routes_by_day.csv` compares independent values. `boardings` and
  `alightings` use one source for the entire day type, in order of availability
  of the route-stop, stop-usage and trip files. A blocked source or missing
  key stays blank. To choose a stop report explicitly set
  `--stop-source route_stop` or `--stop-source stop_usage`.
- `stops_by_route_day.csv` compares the two stop exports by route and stop.
  Differences subtract stop usage from route-stop. An unknown contributing
  count withholds the corresponding sum. Zero remains zero. Inspect unpaired
  stops even when route totals match.
- The highest mean peak load and highest individual observation are separate
  measures. A missing load does not pass a crowding test.
- Preserve the original exports. Keep results, full paths and run logs private.
