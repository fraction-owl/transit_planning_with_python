# Sample data

Sample inputs for trying a script before you point it at your own data. They describe Mock DC Transit, an invented five-route agency, and their IDs match across files: TIDES trips and stops resolve against the GTFS feed and the TODS supplements, and the NTD workbooks list routes by GTFS `route_id`.

The GTFS, TODS, TIDES and NTD files are copies of fixtures in [`tests/fixtures/`](../tests/fixtures/), written by `dev_tools/generate_mock_gtfs.py`, `dev_tools/generate_mock_tides.py` and `dev_tools/generate_mock_ntd.py`. Script tests read the fixtures, not these copies. `tests/test_sample_data.py` fails if a copy differs from its original, or if an example file below no longer reads the way its script expects, so after regenerating a fixture, copy it here again.

**Point the script at your file; don't overwrite the sample.** Change the path setting in the script's CONFIGURATION block, or pass the matching command-line flag where the script has one. Overwriting a sample fails that test and leaves you with local changes that conflict when you `git pull`.

| File | Contents | Source |
|---|---|---|
| `gtfs/current/dc_2026.zip` | Current GTFS feed, for 2026: route 10 (local), 20 (peak-only express), 30 (crosstown), 40 (diagonal, close stop spacing) and 50H (holiday-only loop). | Copy of `tests/fixtures/mock_gtfs_dc.zip` |
| `gtfs/historical/dc_2024.zip`, `gtfs/historical/dc_2025.zip` | The 2024 and 2025 editions of that feed. See [Historical editions](#historical-editions). | The `dc_2024/` and `dc_2025/` folders of `tests/fixtures/mock_gtfs_dc_archive.zip`, one ZIP each |
| `tods_current.zip` | TODS 2.1 supplements for `gtfs/current/dc_2026.zip`: garages, pull-outs, pull-backs and deadheads between trips. | Copy of `tests/fixtures/mock_tods_dc.zip` |
| `tides/stop_visits.csv`, `tides/trips_performed.csv` | TIDES tables for a sample of service dates from January to March 2026 on routes 10, 20 and 30, plus the 50H loop on January 1. Pull-outs, pull-ins and deadheads carry the TODS trip IDs. | Copies of `tests/fixtures/stop_visits.csv` and `tests/fixtures/trips_performed.csv` |
| `ntd/ntd_ridership_by_route_*.xlsx` | Monthly NTD ridership-by-route workbooks, one per month from January 2024 to December 2026. See [NTD workbooks](#ntd-workbooks). | Extracted from `tests/fixtures/mock_ntd_dc.zip` |
| `ntd/ntd_monthly_config_example.txt` | Settings for `ntd_monthly_summary.py` that run it on those workbooks. | Edited from `tests/fixtures/ntd_monthly_config_example.txt` |
| `time_periods_example.txt` | Time-of-day periods for `ridership_from_tides.py` and `otp_runtime_from_tides.py` (`TIME_PERIODS_FILE`). | Moved from `scripts/ridership_tools/` |

The county FIPS list for the `uscensus_*` scripts is in [`planning_settings_example/county_fips.txt`](../planning_settings_example/county_fips.txt). `python run_planning_tools.py --init` writes an editable copy to `planning_settings/`.

## Route lists

These optional examples are lists of Mock DC Transit routes. `express_routes_example.txt` lists route 20 by its route ID in the current feed, `DC_R20`. In `gtfs_service_demographics_gpd.py`, point `EXPRESS_ROUTES_FILE` (or `--express-routes-file`) at it to label route 20 "express" in route mode; a relative path is read from the folder you run the script in. The non-revenue and event examples use invented route IDs that the current feed does not contain. In `trip_cut_savings.py`, point `NON_REVENUE_ROUTES` at `non_revenue_routes_example.txt` to remove test routes from baseline totals and cut screening. Point `OTHER_EXCLUDED_ROUTES` at `event_routes_example.txt` when event shuttles should remain in passenger-service totals and be excluded from cut proposals. Both settings accept absolute paths or paths relative to the script. Scripts can read these files with `load_express_route_ids`, `load_non_revenue_route_ids` or `load_event_route_ids` from `utils/gtfs_helpers.py`.

## Historical editions

Each edition is its own GTFS ZIP, so the scripts that compare feeds read them without unzipping. Point `gtfs_route_diff.py` at any two of the three feeds (the two historical editions and the current feed), `gtfs_route_timeline.py` at all three, oldest first, and `gtfs_service_change_dates.py` at `gtfs/historical/`. That script reads one folder, so to include the current feed, copy `dc_2026.zip` into a folder with the other two.

- `dc_2024` → `dc_2025`: service change only. Sunday service starts on routes 10, 30 and 40, and route 30 goes from every 20 to every 15 minutes on weekdays.
- `dc_2025` → `dc_2026` (current): fare change only. The local fare goes from $1.75 to $2.00, and route 50H moves to a new free fare.

Stops, shapes and routes are the same in every edition, so `gtfs_stop_diff.py` and `gtfs_linear_diff_gpd.py` find no differences between them.

## NTD workbooks

Each workbook holds one row per route and service period (Weekday, Saturday, Sunday) that ran that month, with monthly totals (`MTH_BOARD`, `MTH_REV_HOURS`, `MTH_PASS_MILES`) and per-service-day averages. `ROUTE_NAME` holds the GTFS `route_id`, such as `DC_R10`.

- **Service** comes from the GTFS edition for the workbook's year. `DAYS` counts the dates the route ran. Revenue hours and miles are the scheduled trips' running time and distance, without layovers or deadheads. Only route 50H runs on the feeds' holidays, so the other routes' Weekday `DAYS` leave those dates out. A route and service period with no service has no row: route 20 has only Weekday rows, route 50H appears only in months with a holiday, and no route has Sunday rows in 2024.
- **Boardings** are invented. They start from about the TIDES tables' average boardings per trip, change by year and season, and vary a few percent from month to month. They scale with scheduled trips, so route 30's weekday boardings rise with its 2025 frequency increase. In the year-over-year chart from `ntd_monthly_trends_export.py`, that puts route 30 above the systemwide band through 2025 and the other weekday routes below it.
- **Events** are seeded for the scripts' checks to find. Service runs as scheduled through each.
  - Route 10 boardings fall 20% from October 2026. `ntd_monthly_summary.py` lists route 10 in `NegativeTrendFlags.txt`.
  - Route 40 boardings rise 30% from March 2026. No script flags a rise. In the year-over-year chart and table from `ntd_monthly_trends_export.py`, route 40's rolling line passes above the systemwide band in late 2026.
  - Route 20 reports zero weekday boardings for June 2025, an outage. `ntd_monthly_trends_export.py` flags it as `zero_ridership_nonzero_days`, and `ntd_anchor_builder.py --grain panel` drops that route and month.

To try the scripts:

- `ntd_monthly_summary.py`: pass `--config sample_data/ntd/ntd_monthly_config_example.txt`. Its output goes to `planning_runs/ntd_monthly_summary_sample/`, which Git ignores.
- `ntd_anchor_builder.py`: pass `--data-root sample_data/ntd` and an `--output-dir` of your choice.
- `ntd_monthly_trends_export.py`: set `DATA_ROOT` to `sample_data/ntd` and `ROUTES` to route IDs. For service change markers, run `gtfs_service_change_dates.py` on a folder holding all three GTFS ZIPs and point `SERVICE_CHANGES_CSV` at its `service_changes.csv`. The script flags each month and service period a route has no row for as `missing_service_period`.

## Seeded errors

Each GTFS feed also holds `fixture_manifest.json`, which lists errors planted on purpose for the stop data-quality scripts to find: stop names misspelled from the road they sit on (`stop_vs_roadname_checker_*.py`), and stops left in the roadbed (`stop_v_conflict_checker_*.py`). The road layers those scripts check against are in `tests/fixtures/output_road_shps_dc.zip`. GTFS readers ignore the file.
