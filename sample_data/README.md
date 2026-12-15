# Sample data

Sample inputs for trying a script before you point it at your own data. They describe Mock DC Transit, an invented five-route agency, and their IDs match across files: TIDES trips and stops resolve against the GTFS feed and the TODS supplements.

The GTFS, TODS and TIDES files are copies of fixtures in [`tests/fixtures/`](../tests/fixtures/), written by `dev_tools/generate_mock_gtfs.py` and `dev_tools/generate_mock_tides.py`. Script tests read the fixtures, not these copies. `tests/test_sample_data.py` fails if a copy differs from its original, or if an example file below no longer reads the way its script expects, so after regenerating a fixture, copy it here again.

**Point the script at your file; don't overwrite the sample.** Change the path setting in the script's CONFIGURATION block, or pass the matching command-line flag where the script has one. Overwriting a sample fails that test and leaves you with local changes that conflict when you `git pull`.

| File | Contents | Source |
|---|---|---|
| `gtfs/current/dc_2026.zip` | Current GTFS feed, for 2026: route 10 (local), 20 (peak-only express), 30 (crosstown), 40 (diagonal, close stop spacing) and 50H (holiday-only loop). | Copy of `tests/fixtures/mock_gtfs_dc.zip` |
| `gtfs/historical/dc_2024.zip`, `gtfs/historical/dc_2025.zip` | The 2024 and 2025 editions of that feed. See [Historical editions](#historical-editions). | The `dc_2024/` and `dc_2025/` folders of `tests/fixtures/mock_gtfs_dc_archive.zip`, one ZIP each |
| `tods_current.zip` | TODS 2.1 supplements for `gtfs/current/dc_2026.zip`: garages, pull-outs, pull-backs and deadheads between trips. | Copy of `tests/fixtures/mock_tods_dc.zip` |
| `tides/stop_visits.csv`, `tides/trips_performed.csv` | TIDES tables for a sample of service dates from January to March 2026 on routes 10, 20 and 30, plus the 50H loop on January 1. Pull-outs, pull-ins and deadheads carry the TODS trip IDs. | Copies of `tests/fixtures/stop_visits.csv` and `tests/fixtures/trips_performed.csv` |
| `time_periods_example.txt` | Time-of-day periods for `ridership_from_tides.py` and `otp_runtime_from_tides.py` (`TIME_PERIODS_FILE`). | Moved from `scripts/ridership_tools/` |

The county FIPS list for the `uscensus_*` scripts is in [`planning_settings_example/county_fips.txt`](../planning_settings_example/county_fips.txt). `python run_planning_tools.py --init` writes an editable copy to `planning_settings/`.

## Route lists

These optional examples are lists of Mock DC Transit routes. `express_routes_example.txt` lists route 20 by its route ID in the current feed, `DC_R20`. In `gtfs_service_demographics_gpd.py`, point `EXPRESS_ROUTES_FILE` (or `--express-routes-file`) at it to label route 20 "express" in route mode; a relative path is read from the folder you run the script in. The non-revenue and event examples use invented route IDs that the current feed does not contain. In `trip_cut_savings.py`, point `NON_REVENUE_ROUTES` at `non_revenue_routes_example.txt` to remove test routes from baseline totals and cut screening. Point `OTHER_EXCLUDED_ROUTES` at `event_routes_example.txt` when event shuttles should remain in passenger-service totals and be excluded from cut proposals. Both settings accept absolute paths or paths relative to the script. Scripts can read these files with `load_express_route_ids`, `load_non_revenue_route_ids` or `load_event_route_ids` from `utils/gtfs_helpers.py`.

## Historical editions

Each edition is its own GTFS ZIP, so the scripts that compare feeds read them without unzipping. Point `gtfs_route_diff.py` at any two of the three feeds (the two historical editions and the current feed), `gtfs_route_timeline.py` at all three, oldest first, and `gtfs_service_change_dates.py` at `gtfs/historical/`. That script reads one folder, so to include the current feed, copy `dc_2026.zip` into a folder with the other two.

- `dc_2024` → `dc_2025`: service change only. Sunday service starts on routes 10, 30 and 40, and route 30 goes from every 20 to every 15 minutes on weekdays.
- `dc_2025` → `dc_2026` (current): fare change only. The local fare goes from $1.75 to $2.00, and route 50H moves to a new free fare.

Stops, shapes and routes are the same in every edition, so `gtfs_stop_diff.py` and `gtfs_linear_diff_gpd.py` find no differences between them.

## Seeded errors

Each GTFS feed also holds `fixture_manifest.json`, which lists errors planted on purpose for the stop data-quality scripts to find: stop names misspelled from the road they sit on (`stop_vs_roadname_checker_*.py`), and stops left in the roadbed (`stop_v_conflict_checker_*.py`). The road layers those scripts check against are in `tests/fixtures/output_road_shps_dc.zip`. GTFS readers ignore the file.
