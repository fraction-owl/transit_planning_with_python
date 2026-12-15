# Planning batch runner

`run_planning_tools.py` sits at the repository root, beside the `scripts` and `sample_data` folders. `planning_settings_example/` shows the settings files that `--init` writes. `--init` creates your own copy in `planning_settings/`. That includes `county_fips.txt`, the county list for the `uscensus_*` Census scripts, which the runner itself never reads. Git ignores `planning_settings/`, any other `planning_settings*` folder and `planning_runs/`, so local paths, results and agency-specific edits stay out of commits.

## First run

From the repository root, try the seven non-GIS reports on the repository's Mock DC Transit data.

```shell
python run_planning_tools.py --sample
```

For agency data, set `gtfs` in `planning_settings/input_paths.txt` to a ZIP or an extracted feed folder. Use plain paths, including UNC paths. Relative data paths resolve from the settings directory. Optional paths can stay blank. Use the Python environment that normally runs the repository scripts.

```shell
python run_planning_tools.py --init
python run_planning_tools.py --validate-only
python run_planning_tools.py
```

Initialization creates missing files without changing existing ones. Check the newest `planning_runs/run_*/run_summary.csv`. Validation writes a plan and settings snapshot without starting report scripts. Each execution uses a new folder. For a quick review including the 1,000-foot spacing check, run the following.

```shell
python run_planning_tools.py --only calendar,headways,interlining,hours,spacing
```

In Jupyter, start from the repository root or add it to your Python path.

```python
from run_planning_tools import main

main(["--sample"])
main(["--validate-only"])
# After reviewing the preflight, run the configured profiles.
main([])
```

For a second project, use `--settings-dir planning_settings_summer --init`, edit the new files and pass that same settings directory on future calls. A relative settings directory resolves against `--repo-dir`. An explicit `--output-dir` resolves against the working directory.

## Which analyses will run?

Choose comma-separated profiles in `run_settings.txt`. The default `auto` selects QA and scheduled reports. Either TIDES path adds operations and ridership. A proposed feed adds changes. A demographics layer adds coverage. Add `spacing` to `include` for regular spatial QA. Use `all` to assess every registered job. Individual `exclude` entries take precedence over `include`. Command-line `--only` overrides both. Run `--list` for the current registry.

| Profile | Jobs | Main output or assumption |
| --- | --- | --- |
| qa | calendar | Service IDs, calendar and representative day counts |
| scheduled | headways, route_stops, interlining, hours | Representative weekday headways and span, stop lists, shared blocks and scheduled service hours |
| operations | otp | OTP, trip and segment runtime tables, and an agency target comparison |
| ridership | ridership | TIDES ridership and load summaries where counts are available |
| spatial | spacing | Pattern-based spacing using GTFS shapes and the configured projected CRS |
| coverage | coverage | Network coverage using quarter-mile stop buffers and a compatible Census polygon shapefile |
| changes | route_diff, stop_diff | Two GTFS feeds. The default assumes a complete proposed network |

The runner dispatches only these 11 jobs. It never discovers and executes arbitrary scripts. It uses native CLI flags when available. Service hours, spacing and ArcPy coverage use small adapters in isolated child processes. Keep the repository and interpreter paths trusted. No agency input or repository script is rewritten.

## Settings that affect results

- **Scope.** GTFS is required. Supply one TIDES stop-visits CSV and one trips-performed CSV for observations. The optional period uses inclusive ISO dates and applies to TIDES and service hours. Leave both dates blank to use all observations and the full GTFS calendar range for hours. Set both dates for monthly totals. The other jobs retain their own representative-day or all-service logic.
- **Holidays.** GTFS determines scheduled service, including date exceptions. The TIDES scripts infer a separate Holiday category when regular service is replaced. Add dates to the optional `holidays.txt` if you want a date in that category even when ordinary service runs. Dates in this file also label the service-hours calendar. That report uses weekday/weekend labels otherwise, so add any dates you want explicitly labeled Holiday there. The runner disables the automatic federal holiday list for hours. The calendar inspector retains its own federal holiday reference for QA. No listed date is dropped or assigned a different schedule.
- **Route lists.** One route per line. `route_key` in `agency_settings.txt` sets how each line is read. `auto`, the default and the value used when the key is missing, matches `route_id` or `route_short_name` and rejects a line that matches more than one route. `route_id` and `route_short_name` match only that field, and a short name can select several route IDs. Each run writes `route_lists.csv` with every entry, its status (`matched`, `no match` or `ambiguous`) and the matched route IDs and short names. [How route lists reach each report](#how-route-lists-reach-each-report) shows what each report receives. Event routes stay in service unless `exclude_events = true`. The express list is resolved and passed to GeoPandas coverage. Both express and local coverage use the same distance. The two feed comparisons examine full inputs. Change `stop_scope` to `after_routes` for a partial proposal in the stop comparison. Route comparison still assumes complete feeds. Duplicate or empty stop codes block stop comparison only. There is no automatic switch to stop_id.
- **Schedule tables.** Where exclusions apply, the runner saves `schedule_tables.zip` for calendar, hours and interlining. It contains only the tables these tools need. Never publish it as a GTFS feed. If excluded trips share blocks with retained trips, check the blocked reports before using block-based results. The other filtered jobs use native route selectors.
- **TODS.** Supply a matching TODS 2.1 movement supplement folder or ZIP. Only use `tods_movements_complete = true` when every pull-out, pull-in and deadhead is present. Shared block IDs alone cannot prove completeness. Without confirmation, total vehicle and non-revenue hours stay blank. A configured invalid supplement blocks hours instead of falling back silently.
- **OTP.** The 85% target is a performance benchmark. The child script retains its default scoring window and timepoint rules. The runner compares counts before rounding, by day type and route, in `otp/otp_target.csv`. Check coverage warnings and the number of evaluated observations. The time periods use the repository's sample split and cover 24 hours. The timezone setting records agency context. Supply times already in local service time.
- **GIS.** The short-spacing test flags distances below 1,000 ft. The existing long-gap check uses a separate 1,500 ft threshold and its own nearby-stop logic. Network coverage combines all service IDs unless `coverage_service_ids` is set. Use a compatible unzipped demographics shapefile with SHX, DBF and PRJ files. GIS defaults to EPSG 2248 (NAD83 / Maryland, US feet), the repository's DC-area default. Auto prefers ArcPy if installed, then GeoPandas. Set `gis_python_exe` to a specific Python executable to run GIS in a separate environment. Use python.exe rather than a .bat launcher.

## How route lists reach each report

The runner resolves each list to `route_id` values once, then passes each report what its script matches on.

| Job | Exclusions passed as |
| --- | --- |
| calendar, interlining, hours | A filtered copy of the schedule tables (`schedule_tables.zip`), by `route_id` |
| headways | `--filter-out` with short names |
| route_stops | `--routes` with the kept `route_id` values. The exporter matches each against short names and route IDs. |
| otp, ridership | `--routes-exclude` with `route_id` values |
| spacing | `FILTER_OUT_LIST` with `route_id` values |
| coverage (GeoPandas) | `--routes-exclude` with short names. `--express-routes` takes `route_id` values. |
| coverage (ArcPy) | `GTFS_ROUTE_SHORT_NAMES` with the kept short names |
| route_diff, stop_diff | None. They compare full feeds. |

Where a script matches short names, the report is blocked rather than run when that matching can't be exact:

- headways and GeoPandas coverage block when an excluded route's short name is blank or shared with a kept route.
- route_stops blocks when an excluded route's short name equals a kept route's ID.
- ArcPy coverage blocks when a kept route's short name is blank or shared with an excluded route.

## Troubleshooting and verification

The runner checks core columns, calendar bounds, block availability, route lists, selected keys, observation joins, time periods, APC availability, supplement overlap and package discovery. A problem with the GTFS core tables or a setting every report shares stops the whole run. A problem with any other input, a route list, `holidays.txt` or a setting that only some reports read blocks only those reports, with the reason in `run_summary.csv`. Full GTFS validation, ArcGIS licensing, Census field suitability and complete operations coverage still need separate review. The scripts may surface additional findings at runtime. Each child has its own `console.log`. Warning counts are counts of log lines containing “warning”, not counts of data problems.

Review `run_summary.csv` and `run_summary_runlog.txt`. Exit codes are 0 for success, 1 for a runtime failure, 2 for a configuration problem or blocked job, and 130 for interruption. Independent jobs continue after a failure. To reproduce settings, pass a previous run's `settings` folder with `--settings-dir`, repeating any `--only` selection. Original input files must still be accessible. Run folders contain local paths and can include schedule data.

Validated with repository revision `90f2cf3`. Run the regression checks with `python -m pytest tests/test_run_planning_tools.py -o addopts=""`. Python 3.9 and 3.12 were exercised. GeoPandas ran end to end. ArcPy settings were tested without a licensed ArcGIS installation.
