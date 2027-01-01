# Planning batch runner

`run_planning_tools.py` sits at the repository root, beside the `scripts` and `sample_data` folders. `planning_settings_example/` shows the settings files that `--init` writes. `--init` creates your own copy in `planning_settings/`. That includes the county list for [raw Census preparation](#prepare-census-data-for-coverage). Git ignores `planning_settings/`, any other `planning_settings*` folder and `planning_runs/`, so local paths, results and agency-specific edits stay out of commits.

## First run

From the repository root, try the non-GIS reports on the repository's Mock DC Transit data.

```shell
python run_planning_tools.py --sample
```

For agency data, set `gtfs` in `planning_settings/input_paths.txt` to a ZIP or an extracted feed folder. Use plain paths, including UNC paths. Relative data paths resolve from the settings directory. Optional paths can stay blank. The file groups paths by data source. Where a group takes a prepared input or raw source files, fill in one and leave the other blank. Keys can appear in any order, so settings files from earlier versions still work. Use the Python environment that normally runs the repository scripts.

```shell
python run_planning_tools.py --init
python run_planning_tools.py --validate-only
python run_planning_tools.py
```

Initialization creates missing files without changing existing ones. Check the newest `planning_runs/run_*/run_summary.csv`. Validation writes a plan and settings snapshot. When selected, archive checks and raw CLEVER conversion run during validation so the runner can inspect the inputs. Each execution uses a new folder. For a quick review including the 1,000-foot spacing check, run the following.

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

## Run from one notebook cell

After creating the settings folder, paste the entire contents of `run_planning_tools.py` into one Jupyter cell. Set `PROJECT_FOLDER` to the repository root if your notebook starts elsewhere. Keep the scripts and settings on disk. The cell ignores kernel flags, shows up to six warning lines per job, and leaves `run_folder`, `run_summary` and `exit_code` available. Set `ONLY_JOBS` to a comma-separated list to narrow the run.

## Service change pre-check

Use `run_pre_service_change.py` for **two complete networks**. A proposal containing only edited routes makes every omitted route look eliminated. For that case, use `scripts/stop_analysis/gtfs_stop_diff.py` with `--scope after_routes` and review its route pairings.

Run from the repository root with pandas, NumPy and openpyxl installed. Try the bundled Mock DC change first.

```shell
python run_pre_service_change.py --before sample_data/gtfs/historical/dc_2024.zip --after sample_data/gtfs/historical/dc_2025.zip --out planning_runs/dc_change
```

Open `planning_runs/dc_change/review.md`. The example drops route 15 and adds route 40. On a representative Wednesday, 70 stops lose all trips, 176 gain service and 158 gain trips. The 2025 and 2026 feeds give a fare-only control with no stop service changes.

For agency data, supply GTFS ZIPs or extracted folders and a new or empty output folder outside both feeds. The pre-check reads agency settings only when given `--settings-dir`. In a notebook, run the following from the repository root.

```python
from run_pre_service_change import main

main(
    [
        "--before",
        "current.zip",
        "--after",
        "proposal.zip",
        "--out",
        "planning_runs/proposal",
        "--weekday",
        "friday",
        "--primary-stop-key",
        "stop_code",
        "--buffer-miles",
        "0.25",
    ]
)
```

- **Inventory.** The stop workbook compares all stops by `stop_id` by default. Use `stop_code` if codes are stable and IDs change. The chosen key must be populated and unique in both feeds. Check nearby ID matches and relocations before treating a loss as a closure.
- **Scheduled service.** The route workbook covers route changes across the feeds and schedule changes on a representative weekday. Choose Monday through Friday in lowercase. Each feed uses the middle date of the most common active service pattern for that weekday, including calendar exceptions.
- **Stop impacts.** `stop_impacts.csv` lists each added, removed, modified or flagged stop and each stop with a change in trips by route. A loop counts once per trip per stop. Calls prohibiting both pickup and drop-off are excluded. The route comparison's matched ID changes are respected. `redistributed` means the same total with a different route mix. Times can shift without changing these counts. Ridership and bus stop conflict checks remain [follow-up work](https://github.com/fraction-owl/transit_planning_with_python/issues/478).
- **Optional GIS.** Add `--buffer-miles 0.25` with the GeoPandas and Matplotlib stack in `requirements.txt` for `gis/map.png`, `gis/coverage.shp` and, when available, `gis/stops.shp`. Keep all shapefile companion files together. Each mapped stop has one point per feed where it has valid coordinates. All served stops contribute to the coverage calculation. Each network's buffers are dissolved in a common local UTM projection before comparison. Use this straight-line approximation for a local network. It cannot account for barriers or actual walking paths.

If either weekday lacks usable trips, has missing stop times or uses frequency templates, the review flags the skipped analysis and keeps both workbooks. Missing GIS packages or invalid served-stop coordinates skip the map and layers. A failed comparison returns a nonzero exit code and leaves no new review. Read the tool logs and rerun in a fresh folder.

### Route alignments and agency shapefiles

Add `--linear-diff` for a comparison of passenger route lines without stop buffers. The runner also includes this check with `--buffer-miles` unless you pass `--no-linear-diff`. The line and stop checks answer different questions. A bus can be rerouted between two unchanged stops.

- Open `alignments/routes_linear_changes.csv` for the route detail. The [linear comparison](scripts/stop_analysis/gtfs_linear_diff_gpd.py) uses all passenger trip patterns in each feed. Lines within 80 feet match by default. It drops overlay fragments under 150 feet and flags realignments at 500 feet of combined new and eliminated linework. The stop-set and weekday schedule checks keep their own rules.
- `linear_segments_*.shp` and the mileage summary count shared streets for each route. Use `linear_network_*.shp` to see where the combined network gains or loses streets. Empty classes have no file. Keep the companion files together. Check `geom_src` for paths estimated from straight lines between stops and review routes with missing geometry.
- If you have an agency line layer, add `--route-shapes routes.shp --shp-route-field ROUTE` to compare it with the **proposed** passenger GTFS. The field should match `route_short_name`. For one shapefile per route named by route, supply the directory or ZIP and omit the field. Include projection files. Supply a reference with the same passenger scope. The [reference comparison](scripts/stop_analysis/gtfs_shp_linear_diff_gpd.py) picks the most frequent pattern per direction using the selected weekday, with an all-trips fallback for routes absent that day. Check the date and selected patterns in `reference/` before interpreting differences.

Both line checks use the GeoPandas stack. Each is independent. If one fails, `review.md` links its console log and keeps the other results.

### Systemwide demographics and Title VI

Install the GeoPandas stack in the Python environment running the pre-check.

#### Native block groups for Title VI monitoring

The default Census input for the [standalone classifier](scripts/service_coverage/title_vi_minority_classifier_gpd.py) is **2019–2023 ACS five-year block groups**. This matches the geography and period used for transit service monitoring in the Fairfax County Title VI Program 2026–2029 (§3.3, pp. 64–65, footnote 22). The pre-service runner accepts the same folder and reads it once for both feeds.
Monthly coverage can also use [this folder](#prepare-census-data-for-coverage).

Put these downloads together in a dedicated folder such as `data/title_vi`. Keep their original names and use one copy of each file, either zipped or extracted.

1. Download [ACS five-year table B03002](https://data.census.gov/table/ACSDT5Y2023.B03002) for **all block groups** in the counties and independent cities served, including those outside the reference area. Use the data ZIP or `ACSDT5Y2023.B03002-Data.csv`. If using several downloads, select disjoint geographies.
2. Download [2023 TIGER/Line block groups](https://www.census.gov/cgi-bin/geo/shapefiles/index.php?layergroup=Block+Groups&year=2023) for each state or DC. For Virginia, use `tl_2023_51_bg.zip`. Keep shapefile sidecars together if extracting.

Run from the repository root. In a notebook, set `GTFS_PATH`, `CENSUS_BLOCKS_PATH` (the folder) and `OUTPUT_DIR` at the top of the classifier.

```shell
python scripts/service_coverage/title_vi_minority_classifier_gpd.py --gtfs-path current.zip --census-blocks-path data/title_vi --output-dir planning_runs/monitoring
python run_pre_service_change.py --before current.zip --after proposal.zip --out planning_runs/proposal --demographics data/title_vi
```

The classifier joins the 12-digit block-group GEOID directly. It calculates minority residents as total population (`B03002_001E`) minus non-Hispanic White alone (`B03002_003E`). Check `minority_areas.csv` for group counts and shares. The ACS rows define coverage. Review warnings about omitted groups and miles outside the layer. B03002 provides only the two population measures in the pre-check. For households, income and jobs, use the prepared-layer workflow below.

To select another five-year release, set `ACS_END_YEAR` or `--acs-end-year` in the classifier, or `title_vi_acs_end_year` in the runners' `agency_settings.txt`. Use the corresponding TIGER files. The reader checks the release in the download names and the geography in the records. It cannot authenticate renamed files. Leave `CENSUS_VINTAGE` blank for the ACS folder. Block groups can be aggregated to tracts but cannot support block-level classification.

**Benchmark choice.** The dataset alone does not reproduce Fairfax's classifications. The standalone default uses the served-stop buffer. For a county benchmark, supply a county polygon with `--service-area-method polygon --service-area-path county.gpkg` while retaining all served counties in the Census folder. The classifier computes the share from the supplied data and applies the selected route method to all routes. It does not fix the share at 52.5% or switch express routes to a stop count.

#### Prepared layers and general coverage

Supply a single joined Census block layer for both feeds, either on the command line or through [the existing coverage paths](#prepare-census-data-for-coverage) in `input_paths.txt`. With raw Census inputs, the runner prepares `census/joined.shp` once using the GeoPandas join and checks the selected counties. Read `census/console.log` for warnings. A command-line layer overrides profile data paths.

```shell
python run_pre_service_change.py --before current.zip --after proposal.zip --out planning_runs/proposal --settings-dir planning_settings --demographics data/joined.shp
```

Open `review.md` or `demographics.csv`. The five rows report estimated total population, minority population, households, low-income households and jobs. Net change equals after minus before. Percent change divides that difference by the unrounded before estimate and multiplies by 100. A zero baseline leaves the percentage blank. Missing or invalid measures have an explanation and blank values.

**Service definition.** This table covers stops with boarding or alighting on **any active service date** in each feed, including weekends and exceptions. The weekday stop report and optional map still use the selected weekday. Configure internal route exclusions in the profile. The runner calls the [base demographics script](scripts/service_coverage/gtfs_service_demographics_gpd.py) once per network through its `analyze_network` function. Both calls use the same projected Census layer. The function dissolves overlapping buffers and weights each source polygon by its covered fraction. The runner compares the results before the standalone script rounds them for Excel. A resident within reach of several routes counts once. The radius comes from `--buffer-miles`, then `coverage_miles`, then 0.25 miles. These estimates assume uniform distribution within each source polygon and do not measure walking access, frequency or actual riders.

**Optional daily minimum.** Leave `min_daily_trips =` blank in `service_standards.txt` to keep only the systemwide comparison. Enter a positive integer to check each stop on each feed's representative `--weekday` (Wednesday by default). A trip counts once per stop where boarding or alighting is allowed, across all passenger routes and directions. The runner never pools different days.

- `daily_trips.csv` lists all stops, trip counts and whether each stop meets the minimum before and after. This check works without Census inputs.
- With Census inputs, `demographics_min_daily_trips.csv` repeats the same comparison using only qualifying stops. If no stops qualify, known measures are zero. If the weekday cannot be evaluated, the review explains why and omits the daily check.
- The original systemwide table, Title VI reference and tags, weekday map, PVR and service hours keep their original scope.

**Census inputs.** Use a polygon shapefile, single-shapefile ZIP or single-layer GeoPackage. Include the full service area in both scenarios. Check the reported fraction of each buffer covered by the layer. Partial coverage limits estimates to the overlap. Use consistent data vintages.

| Measure | GeoPandas join | ArcPy join | Source |
| --- | --- | --- | --- |
| Population | `total_pop` | `POP_TOT` | Census population |
| Minority population | `minority` | `MINOR_CNT` | P9 total minus non-Hispanic White alone |
| Households | `total_hh` | `HH_TOT` | Block-level H9 occupied units |
| Low-income households | `low_income` | `HH_LOWINC` | ACS B19001 |
| Jobs | `tot_empl` | `EMP_TOT` | LODES workplace jobs |

The GeoPandas join records `hh_source` on new layers. When any intersecting block uses `HOUSING20`, the runner withholds the household estimate because vacant units are included. Check older layers for that fallback. Income bands can also use housing units as allocation weights. Check the join's geographic scope and allocation warnings before citing results.

**Optional agency settings.** Uncomment only adopted values in `agency_settings.txt`. The following example counts households earning strictly less than $50,000 and uses an agency polygon as a fixed benchmark.

```text
low_income_cutoff = 50000
title_vi_service_area = ../data/adopted_area.gpkg
title_vi_geography = block_group
```

Omit the cutoff to use the source's precomputed low-income count. The repository join uses under $60,000. To change it, use `low_income_cutoff` or override it for a run with `--low-income-cutoff`. Allowed B19001 boundaries in dollars are 10000, 15000, 20000, 25000, 30000, 35000, 40000, 45000, 50000, 60000, 75000, 100000, 125000, 150000 and 200000. All lower block-allocated bands must be present, starting with `sub_10k`, `10k_15k` and so on. Rebuild older layers for the upper bands. The runner never prorates a partial income band.

**Title VI monitoring.** For a prepared layer include `GEOID20` or `FIPS` and the population and minority counts. The general Census join allocates tract P9 counts to blocks, so within-tract shares may be identical. The ACS folder default never relabels a prepared layer. The [existing classifier](scripts/service_coverage/title_vi_minority_classifier_gpd.py) compares each block group, tract or block (`block_group`, `tract` or `block`) with the minority share of the same reference area in both runs. Supply an adopted polygon relative to the settings folder, or the runner uses the before network's dissolved buffer. The reference area only sets the classification benchmark.

Routes qualify when at least one-third of trip-weighted revenue miles cross areas above the benchmark. The classifier counts each scheduled trip once across active service IDs. Stops use the classifier's surrounding-area test. The review skips classification for frequency templates. Read `title_vi/before` and `title_vi/after` for source tables, methods, maps and logs.

Filter `title_vi_routes.csv` or `title_vi_stops.csv` on `impacted_minority` to find changed features that qualified in either feed. Route changes follow the route workbook, including rekeys. Stops use the selected stop key, inventory changes, weekday service changes and changes to the set of routes across all service days. A blank classification means no active service on that side. The paired tables mark features outside Census coverage as unclassified. These are screening groups for monitoring. A formal equity analysis also needs the agency's policies, affected users and impact tests.

### Optional Title VI thresholds

Set each adopted threshold independently in `agency_settings.txt`. Use numbers
greater than zero and at most 100, without a percent sign. Omit a key or leave it
blank to disable that test. These values are illustrative.

```text
major_service_change_pct = 25
disparate_impact_pct_points = 10
disproportionate_burden_pct_points = 10
```

The pre-service review lists configured thresholds for reference. It does not
compute policy impacts or change the existing schedule and alignment flags.

For a calculated measure, call `title_vi_threshold_met(cfg, key, value)` in
`run_planning_tools.py` with a validated profile. Equality counts. A disabled
rule returns `None`. For major changes, pass the signed percent change for each
agency-defined measure separately. Both a 25% gain and a 25% cut meet the
example threshold. Handle zero baselines according to agency policy before calling.
For equity tests, pass the signed difference in percentage points with positive
values indicating adverse effects. For example, if a cut affects a route with a
60% minority share against a 50% benchmark, pass 10. Reverse the subtraction for
a benefit under a policy that tests for underrepresentation among beneficiaries.

### Optional agency rules and operating checks

Create a profile with `python run_planning_tools.py --init` or use an existing one. The pre-check reads `agency_settings.txt`, `service_standards.txt`, the two non-revenue route lists and optional Census inputs. The feeds still come from the command line. Use `--primary-stop-key` to override the profile's `stop_key`.

```shell
python run_pre_service_change.py --before current.zip --after proposal.zip --out planning_runs/review --settings-dir planning_settings
```

List all internal routes in `non_revenue_routes.txt`. The runner removes their trips from the passenger comparisons and coverage while keeping the full physical stop inventory. Repeat only actual operating work in `operating_non_revenue_routes.txt` to count it in peak vehicle requirement (PVR) and scheduled trip hours. Test routes belong only on the first list. A route may exist in just one feed. The runner uses the profile's `route_key` and records resolved IDs and effective rules in the run logs.

The new rules in [agency_settings.txt](planning_settings_example/agency_settings.txt) and [service_standards.txt](planning_settings_example/service_standards.txt) are optional. Existing profiles work unchanged. Copy the lines you need into older profiles. Remove the leading `#` from a commented example to enable it.

| File | Setting | How the runner uses it |
| --- | --- | --- |
| `agency_settings.txt` | `fiscal_year_start_month` | Omit to keep calendar dates only. Set 1–12 to add `fiscal_year` to `operating_days.csv`, labeled by ending year. With 7, July 1, 2026 through June 30, 2027 fall in FY2027. Dates, hours and PVR stay unchanged. |
| `agency_settings.txt` | `layover_in_revenue_hours` | Defaults to `true`. Set to `false` to omit same-place layover from vehicle revenue hours in both the pre-check and the batch hours report. |
| `service_standards.txt` | `min_daily_trips` | Blank by default. A positive integer enables the [per-stop minimum and additional coverage comparison](#systemwide-demographics-and-title-vi). |
| `service_standards.txt` | `min_layover_minutes`, `min_interline_minutes` | Separate minimums for same-route and route-changing turns. Each applies only when supplied. |
| `service_standards.txt` | `recovery_basis` | `running_time` (default) divides the layover by the preceding trip duration. `cycle_time` divides by that duration plus layover. Multiply by 100 to get percent. |
| `service_standards.txt` | `min_recovery_pct`, `target_recovery_pct`, `max_recovery_pct` | Set any combination in increasing or equal order. The target has its own comparison. Unset rules leave checks blank. |

Open `operating_days.csv` for each active service date, including weekends and calendar exceptions. PVR is the maximum number of vehicles needed at the same time to run scheduled service. It excludes spares. The pre-check counts each block from first departure to last arrival. A block ending as another starts counts once. Scheduled trip hours include designated internal trips. Vehicle revenue hours exclude those trips. Blocks can include long gaps, and GTFS may omit garage movements. Use the standalone PVR and hours reports with TODS for detailed movement analysis.

Open `layovers.csv` for consecutive passenger trips on the same block. Each combination of active service IDs is evaluated once per feed. Join on `feed` and `service_ids` to identify the dates. Only a common stop ID or identical coordinates establish a layover. Other gaps remain unresolved. These checks screen the vehicle schedule and cannot establish operator break compliance.

The review explains skipped checks. Frequency templates prevent operating estimates for the affected feed. Missing blocks, overlapping trips, shared internal blocks and discontinuous internal work prevent estimates for the affected service pattern. Passenger results remain available.

## Service change post-check

Use `run_post_service_change.py` for observed stop ridership. Supply one `--period LABEL STOPS WORKBOOK` per period in chronological order. Labels must be unique and contain only letters, digits, underscores or hyphens, starting with a letter or digit. Use comparable workbooks with the same units, day types, duration and route scope. The runner sums the supplied counts without adjusting for reporting days.

```shell
python run_post_service_change.py --period spring old.zip spring.xlsx --period summer new.zip summer.xlsx --out planning_runs/observed
```

Use a new or empty output folder and install the GeoPandas and Excel dependencies. Each stops input can be the applicable GTFS ZIP, a feed directory, `stops.txt` or a point layer. The workbook columns default to `STOP_ID`, `ROUTE_NAME`, `XBOARDINGS` and `XALIGHTINGS`. Match workbook IDs to GTFS `stop_code` by default, to `stop_key` from `--settings-dir`, or explicitly via `--primary-stop-key stop_id`. The profile supplies the GTFS key only. Point layers use the joiner's `StopId` and `StopNum` fields. Route labels are matched as trimmed text. Check changed identifiers before drawing conclusions.

- Open `review.md` for matched boardings and the number of comparable stops. Each pair can have different matched stops. These estimates cover observed stops and cannot establish causation or changes in unique riders.
- Check `periods/<label>/` for reconciliation, unmatched rows and count issues. The [stop ridership joiner](scripts/ridership_tools/stops_ridership_joiner_gpd.py) prepares each workbook once. Its cell policies still apply. By default a blank count cell on an observed row counts as zero and malformed values stop the run. A missing observation or inventory match at either endpoint leaves the change blank.
- `overall/` compares the first and last periods. With three or more inputs, `pairs/01/`, `pairs/02/` and so on compare each consecutive pair. Tables show boardings, alightings and combined activity, with net and percent changes. Percentages require a positive baseline. The CSV retains unlocated rows. Maps use the latest usable location. Moves over 75 feet between successive available locations are flagged by default. Use `--move-threshold-ft` to adjust the distance.
- Use `--no-split-by-route` to omit route-stop tables or `--no-gpkg` to omit maps. The standalone joiner still accepts `PERIOD_INPUTS` for its original first-to-last report.

The current post-check covers ridership workbooks. [Delivery checks](https://github.com/fraction-owl/transit_planning_with_python/issues/473) and [observed operating performance](https://github.com/fraction-owl/transit_planning_with_python/issues/474) remain separate follow-ups.

## Check a historical archive

Set `gtfs_current` to the current feed or a folder with exactly one feed. The existing `gtfs` setting still works. Set `gtfs_historical` to a separate folder of prior ZIPs or extracted feeds to enable the history profile. The archive compares complete schedules, including internal routes. Set `archive_operating_days` to seven flags starting with Monday, for example `1111100` for weekday service.

An optional `gtfs_expected_periods` CSV can identify a missing revision hidden by a long-running calendar. Use ISO dates in `start_date` and optional columns `end_date_inclusive`, `feed_version`, `review_date` and `note`. The runner does not look up service changes online.

Run `python run_planning_tools.py --only archive --validate-only` first. Read `archive/archive_issues.csv`. For a blocked archive, verify dates against the published changes and correct a copy of the feed. Check the weekday ranges in `calendar.txt`, additions and removals in `calendar_dates.txt`, and dates in `feed_info.txt`. Rerun the check before comparing routes. To diagnose separately, run `scripts/field_tools/gtfs_service_change_dates.py` with `--current`, `--feeds-dir`, `--output-dir` and `--check-only`. A review note flags a date that needs human verification.

## Analyze prepared TIDES data

Set both paths in `input_paths.txt` and leave `clever_folder` blank. A path names one table file, or a folder of [monthly files](#use-monthly-files). Keep alternate copies in separate directories to avoid ambiguous folder discovery. CSV remains supported without PyArrow. Parquet requires PyArrow in both the runner and the interpreter running each report.

```text
trips_performed = ../archive/trips_performed.parquet
stop_visits = ../archive/stop_visits.parquet
```

Use the standalone converter for native CSVs, XLSX tables or completed CLEVER output. The following commands assume a directory with the two standard CSV filenames. Use fresh output directories and keep the original exports until the archive and a restore have been checked.

```shell
python scripts/conversion_tools/tides_to_parquet.py --input-path exports --output-dir archive
python scripts/conversion_tools/tides_to_parquet.py --mode verify --input-path archive
python scripts/conversion_tools/tides_to_parquet.py --mode restore --input-path archive --output-dir restored
python run_planning_tools.py --only tides_qaqc,otp
```

Archive mode checks each table after writing. It preserves ordered text fields including leading zeros. It cannot recover identifiers Excel has already rounded or converted to numbers. Verify against the summary supplied with the archive. A restore produces CSV files. Analysis reads the Parquet tables directly. File size and elapsed time depend on the data, storage and report workload.

Review `tides_qaqc/analysis_readiness.csv` for each route before reading OTP. Supply a full date range to expose days with no observations. To analyze a subset of routes, set `tides_routes` in `run_settings.txt` to their GTFS `route_id` values. It limits QA, OTP, runtime and ridership the same way for prepared TIDES and raw CLEVER exports. Leave it blank to check every route the route lists keep. QA reports a listed route with no TIDES records as missing rather than dropping it. Missing records alone cannot establish canceled service. QA can run alone with just trips. Pass `--no-events` and the intentionally omitted route IDs to standalone `scripts/operations_tools/tides_qaqc.py` for partial event exports. The automatic profile skips ridership for a matched pair without APC counts. Explicit ridership requests report the missing counts.

### Read the OTP target report

Use `otp/otp_target.csv` to compare observed performance and decide whether the
available observations support an assessment. Each row covers one OTP day type
for one route or the system. Check `window_start`, `window_end` and
`otp/date_classification.csv` for the included service dates. With no explicit
period the audit runs between the first and last dates in the selected export.

- **Observed result.** `on_time / evaluated` counts scored visits. The runner
  compares the unrounded percentage with the target in `result`. A route with
  no scored visits gets NO DATA and a blank percentage.
- **Schedule coverage.** `recorded_trips / scheduled_trips` counts dated GTFS
  departures with a record. Explicit cancellations count as records and also
  appear in `canceled_trips`. `trips_with_scores` counts observed trips with
  an evaluated visit. Missing records alone cannot establish a missed trip.
- **Call coverage.** `linked_timepoints / expected_timepoints` comes from
  `tides_qaqc/avl_coverage.csv` for the same routes and classified dates.
  Expected calls use explicit GTFS timepoints and omit explicit cancellations.
  The scorer can evaluate visits that QA cannot link to scheduled calls. A
  difference warrants review. Missing evidence stays blank.
- **Readiness.** The `qa_all_days_*` columns give broader route context from
  `tides_qaqc/analysis_readiness.csv`. The system row lists the contributing
  route statuses. An assessment requires passing route QA, matching day-type
  evidence, agreement between linked and scored counts, and no timepoint flags.
  Otherwise `assessment` is WITHHELD. See `reason` for the relevant check.
  Running OTP alone leaves measured results UNCHECKED.

The runner enables `--include-unobserved-routes` in OTP so scheduled routes
without records still count in coverage. Route filters and exclusions still
apply. Standalone OTP retains its original route scope by default.

### Use monthly files

Standalone `clever_to_tides.py` defaults to one Parquet file per table and service
month, such as `stop_visits_2026-01.parquet`. Point both settings at the folder.

```text
trips_performed = ../monthly
stop_visits = ../monthly
```

QA (including `--data-folder`), OTP, ridership and `runtime_by_route.py` combine every
file whose name contains the table name, including unsuffixed files such as
`trips_performed.csv`. Subfolders are not searched. Keep one format per table in a
folder. To add a month, convert it with `--start`
and `--end` into a new folder, then copy its two tables in.

Each file needs `service_date` and `trip_id_performed`. Exports can use different
date formats, such as `2026-01-05` and `2/2/2026`. The reports warn about overlapping
service dates. Ridership, OTP and runtime drop exact copies. QA marks repeated trip
keys as ambiguous. If two versions of a trip or stop sequence disagree on fields
used by `runtime_by_route.py`, that report stops and identifies the conflicting key.
Keep only the authoritative export for that record before rerunning.

Monthly conversion reads each source file once, stages normalized rows in temporary
files beside the destination and processes one service month at a time. Allow disk
space for those rows and the final tables. Each individual source file must fit in
memory. Single and route exports combine the selected dates in memory. The runner
explicitly requests one CSV per table when converting raw CLEVER.

### Check for missing months

`route_month.csv` has one row per route and calendar month in the period.
`schedule_flag` compares trip records with GTFS.

| Flag | Meaning |
| --- | --- |
| NO_RECORDS | The route has no trip records that month |
| UNMATCHED_RECORDS | Trips exist but none match the scheduled trips. Check the feed version and trip IDs |
| LOW_COVERAGE | Fewer scheduled trips are recorded than `--min-coverage` (90% by default) |
| MISSING_DAYS | Coverage passes, but at least one scheduled day has no records |
| NOT_SCHEDULED | GTFS has no service for the route that month |
| NOT_COMPARED | Records exist, but no GTFS was supplied to judge them |

`visit_flag` checks separately whether recorded trips have stop visits.
Set both dates, or a month missing from every route at the start or end of the
period cannot be seen. Without GTFS, a route absent from the whole export is listed only if
named in `--routes`, and `NO_RECORDS` may just mean there was no service.
`days_without_records` counts scheduled days with GTFS and all calendar days without it.

### Check AVL coverage on one service day

With GTFS, TIDES `trips_performed` and `stop_visits`, the QA job writes
`avl_coverage.csv` for each service date in one table. To try a single day
with the partial sample export, run this from the repository root.

```shell
python scripts/operations_tools/tides_qaqc.py --data-folder sample_data/tides --gtfs sample_data/gtfs/current/dc_2026.zip --service-date 2026-01-05 --min-days 1
```

Filter `avl_flag` to `NO_OBSERVATIONS` and `LOW_COVERAGE`. Compare `route`,
`timepoint` and `hour` rows with `route_timepoint` and `route_hour` to see
which routes share a gap. Each level counts the same calls from a different
angle, so total only one level at a time. The hour comes from the scheduled
timepoint departure (arrival if blank), including hours 24 and later.

Coverage is the share of expected GTFS timepoint calls with an actual arrival
or departure. Only explicit `timepoint=1` calls count. A trip missing entirely
from TIDES stays in the denominator. `no_trip_record` counts how many missing
calls have no linked trip record. Explicitly canceled trips and routes with
planned event omissions are excluded from expected calls. A blank percentage
means no calls were expected.

The default flags coverage **below 90%** with at least **five** expected calls.
Zero observations always get a separate flag when service was expected. Smaller
nonzero samples show `SMALL_SAMPLE`. Adjust `--min-coverage` (shared across QA)
and `--min-avl-expected` after reviewing comparable weekdays or weekends.

Use `--check-stop-ids` when TIDES uses GTFS stop IDs. Otherwise the script can
also match a vendor timepoint by a unique scheduled time on the linked trip.
Check the feed version, identifiers, clocks and export scope before drawing
conclusions. A flag alone cannot distinguish missed service from a recording gap.

### Investigate a recurring departure

Run the standalone OTP exporter with monthly reports and the `route_stop` level.

```shell
python scripts/operations_tools/otp_runtime.py --trips-performed trips_performed.parquet --stop-visits stop_visits.parquet --output-dir reports --measures otp --levels route route_direction route_stop --monthly-reports
```

In `otp/monthly`, compare `otp_monthly_direction_stop.csv` with
`otp_monthly_direction_stop_start.csv`. The second table separates departures by
scheduled service-day start minute, falling back to the first scheduled visit
when the trip start is missing. Both tables pool each candidate visit once.
A blank OTP means zero evaluated visits. Coverage measures the share of
candidate visits that could be scored. Compare the median arrival deviation
with the departure-first deviation to investigate dwell. The two medians may
use different samples.

A trip missing entirely from TIDES will have no visit to count. Check
`block_date.csv` from `tides_qaqc.py` for gaps across scheduled blocks.
For multiple feeds, pass the standalone QA tool a `--gtfs` CSV with fields
`signup,start_date,end_date,gtfs`. Use a unique signup name per row, inclusive
YYYY-MM-DD windows covering every analysis date exactly once, and ZIP or
feed directory paths relative to the CSV. Use the feed versions that produced
the scheduled trip IDs. A replacement feed with different identifiers can
create false gaps. A missing record alone cannot establish cancellation.

### Investigate a timepoint by route pattern

The runner's `otp` job writes the tables under `otp/otp/monthly/patterns/`.
Start with `pattern_index.csv`. Find the route, direction and pattern, then
use its `file_stem` to open the matching stop-order tables. A short turn can
have different running times from the full trip even where the two serve the
same stop. On a loop, compare the same occurrence of the stop.

To draw charts for the sample data, run this command from the repository root.

```shell
python scripts/operations_tools/otp_runtime.py --gtfs sample_data/gtfs/current/dc_2026.zip --stop-visits sample_data/tides/stop_visits.csv --trips-performed sample_data/tides/trips_performed.csv --output-dir reports --measures otp --levels route_stop --time-cuts month --monthly-reports --timepoint-charts --charts
```

Standalone results are in `reports/otp/monthly/patterns/`. The runner skips
charts. For a targeted investigation add `--rdt "DC_R10,0,70"` to the command.
Use the **scheduled stop sequence** printed in `timepoints.csv`. A stop ID can
occur twice and the sequence numbers can have gaps.

| Historical report | Current output and use |
| --- | --- |
| `variation_index.csv` | `pattern_index.csv` lists route, direction, TIDES pattern ID, first and last candidate month, row count, evaluated visits, trip counts and coverage. File stems apply to this run only. |
| `*_processed.csv` | `monthly.csv` has one row per pattern, service month, scheduled sequence and stop ID. Compare early, on-time and late counts and percentages with candidate and evaluated counts. |
| `*_cnt.csv` and `*_pct.csv` | `pattern_NNNN_cnt.csv` and `pattern_NNNN_pct.csv` show evaluated visits and percent on time by month. Columns are in numeric sequence order and include stop IDs. Zero means a measured count or share of zero. A blank means no corresponding row or no denominator. |
| `*_timepoints.csv` | `timepoints.csv` combines lookups for all selected patterns, including stop names when supplied and chart filenames when selected. |
| `*_summary.csv` | `summary.csv` shows pooled `pct_on_time` alongside the historical `avg_*` fields. Pooled OTP gives each scored visit equal weight. The historical mean gives each month with scores equal weight. |
| `*_otp_line.png` | `pattern_NNNN_otp_line.png` shows mean monthly shares along the pattern. Add `--timepoint-charts` for one monthly OTP and sample chart per selected stop occurrence. Missing months break the line. |

**Read the denominators first.** The index separates three questions.

- How many scheduled visits present in TIDES could be scored? `visit_coverage_pct`
  divides evaluated visits by candidate visits in the selected stop rows.
- How many trips are represented? `observed_trips` counts eligible, non-canceled
  TIDES trip records, including those without a stop visit. `scored_trips` counts
  the trips with at least one evaluated visit. These counts cover the entire
  pattern, even with stop filters. Patterns without candidate rows have no file
  stem in an unfiltered index.
- How much of the schedule is represented? `trip_coverage_pct` divides
  `matched_trips` by `scheduled_trips` across the included dates. A dated
  scheduled departure counts once even if two vehicles covered it. Cancellations
  remain in the scheduled denominator. The default warning threshold is 90%
  (`--monthly-coverage-warn-pct`). In the sample, 40 of 40 candidate visits
  on `DC_R10_shp_0` scored, but just 20 of 1,346 scheduled trips matched.

GTFS has no standard pattern ID. The report links eligible trips using service
date, route and `trip_id_scheduled`. Within the governing feed it assigns
unobserved service to a unique pattern for that scheduled trip ID, then checks
for a unique match on GTFS route, direction and the entire ordered stop list.
Two variants can share the same stops. Check assignments against the agency's
pattern definitions. The report leaves coverage blank when GTFS links are
unavailable or the route still has unassigned scheduled trips.
`unassigned_route_trips` repeats a route total on each pattern row. Use
`tides_qaqc` to check whole routes absent from TIDES.

The trip's `pattern_id` takes precedence. A unique label from its visits fills
a blank. Review warnings about `(blank)` patterns before comparing short
turns. A visit with a missing or invalid `scheduled_stop_sequence` stays in the
standard OTP reports and is omitted from ordered detail. Check for changes to
a pattern's stops between signups and split the date range if necessary.

#### Move saved timepoint commands

Use the original paired TIDES tables or convert the underlying events.
Replace `--input` and `--outdir` with `--stop-visits`, `--trips-performed`
and `--output-dir`. Set `--measures otp --monthly-reports --levels route_stop`.
Use `--routes-include` with exact route IDs in place of `--routes`. Translate
month bounds to inclusive `--start-date` and `--end-date` service dates.
Use `--no-charts` to skip plots. The lookup is included automatically.

`--timepoints 1 70` selects sequence numbers across patterns. With `--rdt`,
quote semicolon-separated route, direction and sequence triples. Use exact
IDs, including leading zeros. The filters intersect. `--top-patterns 3` (also `--top-variations 3`)
keeps the three patterns with the most evaluated visits per route and direction
after selection. These three options affect only the pattern reports. The
reference OTP calculation, route totals and runtime reports stay unchanged.

### Update saved operations commands and notebooks

The runner job is still `otp`. Existing runner settings, flags and standard
report paths work as before. Change the script paths in standalone commands,
scheduled jobs and notebook imports.

| Previous script | Current script |
| --- | --- |
| `scripts/operations_tools/otp_by_timepoint_from_avl.py` | [Pattern reports](#investigate-a-timepoint-by-route-pattern) in `scripts/operations_tools/otp_runtime.py` |
| `scripts/operations_tools/otp_runtime_from_tides.py` | `scripts/operations_tools/otp_runtime.py` |
| `scripts/conversion_tools/trip_runtime_diagnostics_from_avl.py` | `scripts/operations_tools/trip_runtime_diagnostics.py` |

Run this example from the repository root with your input paths. Restart
the notebook kernel if the old modules are loaded.

```python
from scripts.operations_tools import otp_runtime, trip_runtime_diagnostics

otp_runtime.main(
    [
        "--stop-visits",
        "tides/stop_visits.csv",
        "--trips-performed",
        "tides/trips_performed.csv",
        "--gtfs",
        "schedule.zip",
        "--output-dir",
        "reports",
        "--measures",
        "otp",
        "--monthly-reports",
        "--no-charts",
    ]
)
```

Update any log readers to use `otp_runtime_runlog.txt`. The OTP tool uses
TIDES for observed visits and the applicable GTFS feed for scheduled service
and coverage checks. Use vendor converters before analysis.

For trip diagnostics, convert raw trip CSVs with
`scripts/conversion_tools/convert_to_tides_trips_performed.py`. For paired
CLEVER reports, use `clever_to_tides.py` and check the
[terminal timing policy](#trip-times-for-planning). Match the historical
trip clock with `--no-planning-times` when comparing older runs. Set
`INPUT_ROOT_DIR` to the folder containing TIDES `trips_performed` CSV or
Parquet files. Keep one copy of each export. Set `OUTPUT_ROOT_DIR`,
`DATE_START`, `DATE_END`, `EXCLUDE_DATES` and `SERVICE_DAY_FILTER` in the
script, then run `python scripts/operations_tools/trip_runtime_diagnostics.py`
or call `trip_runtime_diagnostics.main()`. Use exact TIDES IDs in
`ROUTES_TO_INCLUDE` and downstream folder lookups. Routes `007`, `7` and
`R-7` stay separate. Filters follow `service_date`, including trips after midnight.

Trip diagnostics count evaluable trip starts and retain their historical
−1 to +6 minute window. Set `OTP_LATE_MIN = 5` to match the timepoint
threshold. Timepoint OTP counts scheduled visits, including terminals, with
an inclusive −1 to +5 minute window by default. Each departure falls back
to its arrival when missing. A visit needs both a scheduled and an observed
time to enter the denominator. Even with matching windows the two reports
measure different events.

### Reproduce a historical timepoint report

Keep the original export, settings, service dates and script revision together.
The timepoint script has been retired. For a vendor summary CSV, use its
original revision, filters and a fresh output folder. For example, create a
separate checkout with `git worktree add --detach ../historical-otp 6c7e877`.
From that checkout, with the historical input file available, run

```shell
python scripts/operations_tools/otp_by_timepoint_from_avl.py --input historical.csv --outdir historical-reports --start-month 2025-01 --end-month 2025-03
```

The processed CSV contains monthly counts and percentages. The variation index
lists route, direction, pattern, sample size and months. Per-pattern files
include stop-order count and percentage tables, the timepoint lookup,
a summary averaging monthly percentages and an optional line plot.
Vendor totals are already classified. Aggregate counts cannot reconstruct
individual visits or support rescoring with another window or terminal policy.

For comparisons using TIDES events, use the same service dates, trips, routes,
timepoints and terminal policy. Match the window with `--early-min` and
`--late-min` in `otp_runtime.py` and `OTP_EARLY_MIN` and `OTP_LATE_MIN` in
the historical script. Use 6 for the late limit only when the original run
allowed six minutes. Check early, on-time, late and evaluated counts before
comparing percentages. Keep repeated stops in scheduled sequence and compare
short turns separately. Use the same joined visits after removing duplicates,
canceled trips and non-revenue trips.

The regression fixture `tests/fixtures/tides/timepoint_otp_reference.csv`
captures the joined sample's processed output from `6c7e877` with the default
window and both terminals included. It uses the new column names. Across 38
monthly rows there are 184 evaluated visits, one early, 154 on time and 29 late.

### Verify whole-trip runtimes

The planning runner and the standalone `otp_runtime.py` and
`runtime_by_route.py` reports check whole-trip observations before trimming.
Select the first and last scheduled stops before looking for actual times.
The departure and arrival schedule must match `schedule_trip_start` and
`schedule_trip_end`, including the date. The trip record must have both actual trip times in chronological
order. Runtime comes from the stop events, so small differences between trip
and stop clocks are fine. A partial trip can still contribute stop OTP and
segment observations.

Review the exclusion count in the log. Matching schedule times alone cannot
distinguish two stops assigned the same time. For historical comparisons
or feeds without these timestamp columns, the standalone reports accept
`--no-require-complete-trips` or `REQUIRE_COMPLETE_TRIPS = False`. This
explicitly allows partial runtimes between the first and last available events.

### Build a runtime workbook from TIDES

For observed trips and segments, pass both files. Each path can also point to
a folder containing monthly files of one format. Use local dated timestamps,
preserve identifiers as text and keep only one version of each export.
Conflicting records for a trip or stop sequence stop the run.

```shell
python scripts/operations_tools/runtime_workflow.py --trips-performed trips_performed.parquet --stop-visits stop_visits.parquet --stages 2 3 --output reports
```

For schedule tables and recommendations, add `--gtfs feed.zip` and
`--gtfs-service-date YYYY-MM-DD` and select `--stages 1 2 3 4`. In a notebook
set `TRIPS_PERFORMED_PATH` and `STOP_VISITS_PATH` to the two paths. The
prepared-file flags remain available for historical runs. Use one source
format per run. TIDES errors never trigger a vendor-file fallback.

The workflow joins on service date and performed trip ID. Stage 2 leaves
the runtime blank if either endpoint fails verification. Compare **N listed**
(eligible TIDES trips with valid schedules) with **N incomplete** and
**N before trim** in the workbook. The daily trip CSV records the reason
in `runtime_status`. Trips absent from TIDES require a separate GTFS coverage
check. A missing observation alone cannot establish a missed trip.

Stage 3 uses
departure to departure and ends at the final arrival. Intermediate dwell
is included. Skipped or untimed timepoints remain gaps. Without a unique
GTFS match the workflow reports source timings and conservatively omits
intervals across gaps in the supplied stop sequence. Stage 4 only recommends
changes for matched GTFS patterns. Check `run.log`, `settings.json` and
the daily CSVs in the run's `data` folder alongside the workbooks.

## Check dates and service scope

Open `run_scope.csv` beside `run_summary.csv` before comparing results. The
`scope_file` column links each job to this table. Filter by job and status. READY
rows describe intended inputs during validation. SUCCESS rows describe a completed
job. Each row distinguishes the requested dates, GTFS source and range, analysis
window, representative date, day type and service IDs where applicable. The private
run log retains the full source paths.

With both reporting dates set, the runner uses the same calendar selection for
the day-type summary, weekday headways and typical route profiles. It applies GTFS
additions and removals, keeps service IDs with retained trips, and excludes listed
holidays from candidate dates. An exception date still qualifies if service runs
and the date is absent from `holidays.txt`. The most frequent set of active IDs
wins within each day type. A tie goes to the first set encountered. The middle
date of that set represents it, using the later middle date for an even count.
Check `service_patterns` and `candidate_dates` for periods spanning a change.
Use separate runs to compare schedules on either side of the change.

A missing day type gets a blank date. If no weekday qualifies, the runner blocks
headways and points to the gap. The full-feed calendar service summary remains
available. With both dates blank, calendar and headways keep their feed-wide
selection and federal holiday reference. Route profiles use the listed holidays.
Review differences on Sources. Standalone script defaults stay unchanged.

- **Schedule totals and GIS** use the selected period or feed range. For hours,
  `service_hours_by_period.csv` contains the period totals. The typical service
  sets in `service_hours_by_day_type.csv` use the full feed. Explicit
  `coverage_service_ids` still limit network coverage. Annual hours use a separate
  fiscal year. Interlining and route-stop inventories retain full-feed scope.
- **TIDES** uses the selected dates or the available observations. Review
  `date_classification.csv` for included dates and day-type assignments. An
  observation window can be shorter than the schedule period.
- **Workbooks** have independent dates. The NTD job validates a full month.
  The runner leaves the dates of a prepared load workbook unconfirmed. Verify
  the export window with its source. A TIDES filter cannot establish those dates.

## Check monthly NTD route productivity

Set `ntd_workbook` in `input_paths.txt` to one .xlsx or .xlsm file. Set `period_start` and
`period_end` in `run_settings.txt` to the first and last days of the same month. The
automatic profile picks up the workbook independently of TIDES and APC.

```sh
python run_planning_tools.py --only ntd --validate-only
python run_planning_tools.py --only ntd
```

Supply one values-only detail sheet with headers in row 1. Remove titles, totals and
footers. Keep one row per ROUTE_NAME and SERVICE_PERIOD (Weekday, Saturday, Sunday or
Holiday). For split service use distinct SCHEDULE_NAME values with nonoverlapping days.
Keep route identifiers as text. Include MTH_YR, for example October 2026, or identify
one month in the filename if the column is blank or absent. The runner checks the month
and rejects duplicate keys and total service days exceeding the month by more than 0.05.
Use numbers or US numeric text such as `1,234.56`. Malformed comma groups stay invalid.

MTH_BOARD is a monthly count and DAYS may be fractional. These are required columns.
The runner sums inputs within each route and day type before dividing. It leaves each
ratio blank if any contributing row lacks a valid input for that ratio.

| Measure | Divide the sum of MTH_BOARD by |
| --- | --- |
| Daily boardings | Sum of DAYS |
| PPH | Sum of MTH_REV_HOURS |
| PPT actual | Sum of daily ACTUAL_TRIPS multiplied by DAYS |
| PPT scheduled | Sum of daily ASCH_TRIPS multiplied by DAYS |
| PPM | Sum of daily REV_MILES multiplied by DAYS |

Confirm units before using productivity. For normalized monthly vehicle revenue miles,
supply MTH_REV_MILES in place of REV_MILES. If both are present, the runner reports
that it used daily REV_MILES and ignored MTH_REV_MILES throughout the workbook.
Actual PPT gets no scheduled fallback.

Optional MTH_PASS_MILES supplies monthly passenger miles for two additional measures.

| Measure | Ratio of monthly totals | Interpretation |
| --- | --- | --- |
| Avg trip length mi | Passenger miles ÷ boardings | Miles per unlinked trip. A transfer counts as another boarding. |
| Avg onboard load | Passenger miles ÷ vehicle revenue miles | Average passengers aboard, weighted by distance. |

For example, 1,200 passenger miles, 300 boardings and 10 daily vehicle revenue miles
over 20 days yield 4 miles per boarding and 6 passengers aboard. PPM is 1.5 boardings
per vehicle revenue mile. Peak load and seat utilization require other data.

Use one consistent service scope and units across rows. The runner cannot verify the
dates behind differently named schedules. Confirm they cover disjoint days. Missing
passenger miles leave both new measures blank with a reason and preserve the five
boarding measures. Zero passenger miles are valid. Zero boardings with service get a
review flag and leave trip length blank. Only daily inputs need valid DAYS to scale.

Open `ntd/ntd_flags.csv` for workbook, worksheet, Excel row and cell, field, reason and
affected measures. Validation also writes this file. A full run adds three tables.

- `ntd/ntd_detail.csv` retains the source rows and adds monthly vehicle revenue miles
  and the two distance measures.
- `ntd/ntd_by_day.csv` combines additive schedules by route and day type. Filter Match
  to Passenger for unique GTFS matches. Review missing inputs and route keys here.
- `ntd/ntd_totals.csv` divides unrounded sums for each route across day types, each
  day type across routes and all reported service. It shows contributing totals, the
  number of routes and included and omitted groups. Each group is one source route
  label and day type. Excluded, ambiguous, overlapping and unmatched keys stay out
  of the sums. The standalone script without a GTFS roster labels its scope unchecked.
  A missing input in any included group withholds its total and dependent ratios.

These totals describe the reported subset. On the system row for all days, compare
included routes with the non-excluded GTFS roster. The roster may include inactive
routes. A match alone cannot establish complete reporting for the month.
This screen is independent of the historical NTD trend and outage reports.

## Aggregate ridership without TIDES passenger counts

Add one line to `input_paths.txt`. Point at one signup or month. The
[aggregate ridership guide](RIDECHECK.md) lists supported folder names,
day types, required fields and source selection rules.

```ini
ridecheck_folder = ../data/signup_01
```

Set the following in `run_settings.txt`. Keep the usual reporting dates for
other jobs. No date is inferred from the folder name or the monthly GTFS.

```ini
profiles = auto
include = route_profile
ridecheck_period_type = signup
ridecheck_units = unconfirmed
ridecheck_start_date =
ridecheck_end_date =
```

With unconfirmed units, the converter keeps individual rows but withholds
boarding and alighting sums. Set `ridecheck_units = daily_average` or
`period_total` only after confirming the common basis of the detailed rows.
Use `ridecheck_period_type = month` for a monthly batch. Enter both dates
as YYYY-MM-DD when known. Defaults are `ridecheck_route_field = ROUTE_NAME`,
`ridecheck_stop_field = STOP_ID` and `ridecheck_stop_source = auto`.
Choose ROUTE_NUMBER or STOP_KEY if needed. To choose an authoritative
stop report explicitly use route_stop or stop_usage.

For a focused check with the GTFS feed and exports alone, run these commands
from the repository root.

```shell
python run_planning_tools.py --only ridecheck,route_profile --validate-only
python run_planning_tools.py --only ridecheck,route_profile
```

- Validation reads the files, retaining an inventory and route matches without
  passenger figures. A missing combination is optional. If some exports fail,
  the job reports PARTIAL and the batch returns 2. Valid combinations remain
  available. Check `ridecheck/inventory.csv` for files, sheets and row errors.
- The Ridecheck tab in `route_profile/route_profile.xlsx` uses only unique
  matches under the agency's route_key. Review unmatched names, multiple
  labels and exclusions in `ridecheck/route_matches.csv`. The tab shows
  its own scope, dates and units. These figures never replace NTD or TIDES
  boardings and never weight OTP. The runner can still evaluate TIDES
  operations when its automatic ridership job skips missing passenger counts.
- `ridecheck/trips_by_hour.csv` groups reported trips by start hour and
  direction. No scheduled trip match is assumed. `ridecheck/load_checks.csv`
  uses the existing seat and express/local limits. Compare Above limit with
  Measured loads. Blank loads stay unknown. The single-workbook max_load
  job remains independent.
- To supply `stop_flags` in the same batch, also select it, supply the
  amenity inventory and leave `stop_ridership` blank. Set
  `ridecheck_stop_flags = true` only for a complete stop export covering
  the reporting dates. Enter matching dates and use daily_average. Select
  the weekday, Saturday or Sunday threshold metric. The configured stop
  field must match GTFS stop_key. Unresolved identifiers block the handoff.
  Stops with incomplete boardings are omitted from `ridecheck/stop_ridership.csv`
  and remain unobserved. Verify coverage before using the findings. A
  missing route or day in the source cannot be reconstructed.

## Check monthly trip loads

Run the synthetic example from the repository root.

```shell
python run_planning_tools.py --sample --only max_load
```

The [Statistics by Route and Trip fixture](tests/fixtures/avl_apc_exports/mock_statistics_by_route_and_trip_dc.xlsx) has ten scheduled trip rows. Seven exceed their limits with the example settings. Route 20 is express. Open `max_load/load_flags.txt` in the newest run folder to find each flagged departure. The fixture's `MAX_LOAD` is the mean of the maximum loads observed across runs of a scheduled trip. `ALL_RECORDS_MAX_LOAD` is the highest single observation. Check how your export defines these fields.

### Set up an agency run

1. Supply the matching GTFS feed and set `max_load_workbook` in `input_paths.txt` to one Statistics by Route and Trip `.xlsx` file. Prepare the month and day type in the export. This job uses the workbook’s reporting window. The TIDES date and route filters do not apply.
2. Keep one detail sheet with headers in row 1, one row per reported trip, no totals and no repeated rows. Keep `SERIAL_NUMBER`, `ROUTE_NAME`, `DIRECTION_NAME`, `TRIP_START_TIME`, `BLOCK`, `MAX_LOAD`, `MAX_LOAD_P` and `ALL_RECORDS_MAX_LOAD`. Use GTFS short names for `ROUTE_NAME` and store leading zeros as text. Use Excel times or HH:MM[:SS]. Keep `TRIP_NUMBER` and `TRIPS_COUNT` when available so planners can see the departure identifier and number of observations.
3. Set `bus_seats` in `agency_settings.txt` to the seated capacity to use for every trip. The example uses 39. This screen assumes one bus size across the agency.
4. List express routes in `express_routes.txt` using the configured `route_key`. An empty list gives every route the local limit. Set `express_load_factor_limit` and `local_load_factor_limit` in `service_standards.txt`. The defaults are 1.00 and 1.25 passengers per seat. Older settings folders can add these keys directly. Running `--init` preserves existing files.

```shell
python run_planning_tools.py --only max_load --validate-only
python run_planning_tools.py --only max_load
```

Validation checks the workbook without writing trip reports. Resolve unmatched route names and express list entries before running. When a short name covers several route IDs, they must agree on express status and exclusions. Invalid inputs block the load check. Independent jobs can still run.

### Read the results

The check divides `MAX_LOAD` by `bus_seats` and compares the unrounded ratio with the applicable limit. A value exactly at the limit passes. Each higher value gets a review flag. A blank load is `UNKNOWN` and appears separately. Zero is a measured load. Correct negative or malformed counts in a clean copy before rerunning.

`run_summary.csv` shows how many rows exceeded their limits, how many were measured and how many lacked a load. A successful job can have flags. In `max_load/`, open `load_flags.txt` for the affected trips, the processed CSV or workbook for all rows, and the route workbooks for direction detail. Each row represents a reported trip. A flag alone cannot establish how often crowding occurred or whether a peak-hour standard was breached.

For [standalone use](scripts/ridership_tools/load_factor_monitor.py), set `BUS_CAPACITY` and the two load factor limits in the script. Set `EXPRESS_ROUTES_FILE` to a text file of exact workbook route names, one per line, or leave it blank to use `LOWER_LIMIT_ROUTES`. The standalone script has no GTFS lookup. Only the runner translates GTFS route IDs to short names.

## Convert raw CLEVER exports

In `input_paths.txt`, set `clever_folder` to the folder containing Event Runtime Analysis and optional Stop Visit Events CSVs. Leave `stop_visits` and `trips_performed` blank. Add the new keys manually to existing settings files if needed. Relative paths start at the settings folder.

```ini
gtfs_current = ../current/gtfs.zip
clever_folder = ../exports
clever_crosswalk =
```

In `run_settings.txt`, set both period dates for a bounded run. Optionally set `clever_routes` to a comma-separated list of route IDs. This limits which records are converted. Set `tides_routes` to the same list to limit the analysis too. Otherwise QA checks every route the route lists keep and reports the others as missing. The GTFS reports still use the supplied feed and their normal exclusions. The converter expects the route label before the spaced dash in CLEVER to match GTFS `route_id` after removing whitespace. It preserves internal hyphens and leading zeros.

The runner applies `non_revenue_routes.txt` to raw CLEVER conversion and passenger
analysis. It resolves entries according to `route_key`. Use `route_id` or `auto`
to include internal route IDs that appear only in CLEVER. A trailing `*` on this
list selects all routes with the given prefix. Other route lists still use exact
matches. Check the resolved IDs before using a broad prefix.

The runner converts raw exports when diagnostics or OTP is selected. The automatic profile selects both for raw exports and skips it when only runtime records are available. Explicitly requesting OTP without timepoint visits blocks that job. A GTFS-only selection skips conversion. Timepoint reports do not contain APC counts. Use separate TIDES inputs with boarding and alighting fields for ridership.

To run just the combined converter, choose a new output directory outside the raw tree.

```shell
python scripts/conversion_tools/clever_to_tides.py --folder exports --gtfs current/gtfs.zip --output converted --start 2026-01-05 --end 2026-01-11
```

The converter reads nested CSVs by header, warns about any Excel files it skips, checks service dates inside the files, and removes exact duplicates. A vehicle ID is required for the paired join. Check `source_files.csv` for missing vehicles and out-of-period data. See [overlapping exports](#overlapping-clever-exports) for repeated trips and timepoints.

For a standalone run, download just `clever_to_tides.py`. Set the paths and export
switches at the top or pass flags. Install PyArrow with `python -m pip install pyarrow`
for the default Parquet output. For CSV alone use `--csv --no-parquet`.
GTFS is optional. With `GTFS_PATH = None` and no `--gtfs`, the converter warns
once, leaves scheduled trip IDs blank and skips schedule reports. It still logs
input gaps and duplicate removals. It never searches for a nearby feed. Use
`--no-gtfs` to ignore a configured path. A supplied path must be readable.
With only stop events, GTFS can check daily volumes by route. Verifying
individual scheduled trips requires runtime records.

```shell
python scripts/conversion_tools/clever_to_tides.py --folder exports --output visits --no-trips-performed
python scripts/conversion_tools/clever_to_tides.py --folder exports --output archive --gtfs feeds --start 2026-01-01 --end 2026-12-31 --min-coverage 80
python scripts/conversion_tools/clever_to_tides.py --folder exports --output combined --output-grouping single --csv --no-parquet
python scripts/conversion_tools/clever_to_tides.py --folder exports --output by_route --output-grouping route --routes 01 02
```

### Exclude non-revenue routes

The standalone converter defaults to `NON_REVENUE_ROUTES = []`. Set it to a list
such as `["9999*", "TEST"]` or to `Path("non_revenue_routes.txt")`. Use a full
path if the file is outside the working directory. The corresponding command-line
options are `--non-revenue-routes "9999*" TEST` and
`--non-revenue-routes-file non_revenue_routes.txt`. Either option replaces the
configured list. A missing or unreadable file stops the run.

Use one case-sensitive route ID per line in a UTF-8 file. Blank lines and text
after `#` are ignored. Only a single trailing `*` after a nonempty prefix is
allowed. For example, the following list excludes `9999`, `9999A` and `9999B`
along with any other ID starting with `9999`. It keeps `09999` and `TEST2`.

```text
9999*  # Internal series
TEST
```

Exclusions take precedence over `ROUTES` and apply to runtimes, timepoints and
GTFS before date inference, duplicate checks, schedule matching and grouping.
They also work without GTFS. An excluded route does not need an output file.
If no requested routes remain, conversion fails. Routes still in scope with
timepoint trips and no GTFS links still fail the paired conversion with GTFS.

With diagnostics enabled, `excluded_routes.csv` lists matched IDs and raw
runtime rows, visit rows and GTFS trip definitions removed. These counts
precede date and inclusion filters and include repeated exports. GTFS counts
come from the feeds read, before expansion by service date.
`source_files.csv` shows the excluded row count for each CLEVER file.

### Choose output grouping

Set `OUTPUT_GROUPING` or `--output-grouping` for both tables.

| Grouping | Example file | Equivalent flag |
| --- | --- | --- |
| `month` (default) | `trips_performed_2026-01.parquet` | `--by-month` |
| `single` | `trips_performed.parquet` | `--no-by-month` |
| `route` | `trips_performed_route_01.parquet` | `--by-route` |

The route filter works with every grouping. Route filenames escape special characters
such as `/` as `%2F`. Route splitting uses the CLEVER route internally so the
`stop_visits` columns stay unchanged. The converter still accepts runtime-only folders.

An empty run returns exit code 1 and creates no TIDES files. An empty month in
the reporting period or a missing route in route mode also returns 1. The error
identifies the missing table and group. Valid groups remain available and the
converter skips empty files. With no route filter, route mode expects all routes
scheduled by the supplied GTFS plus those present in the data. Without GTFS,
list expected routes with `--routes` to discover routes absent from every export.
Malformed feeds and failed validation prevent publication of the TIDES tables.
Use a fresh destination when rerunning.

By default the converter omits the driver IDs mapped by `COLUMN_MAP["operator"]`
(default `Operator`) from every output file, including runner conversions. The
`operator_id` column stays but is blank. Rows that differ only by driver then merge
as duplicates instead of stopping the run as a conflict. To keep driver IDs, pass
`--no-drop-operator`, or set `DROP_OPERATOR = False` in the script to apply it to
runner conversions too. Vehicle, block and trip times
remain, so anyone holding the driver roster could still link a trip to a driver. The
source exports and earlier outputs are not changed.

Use `--no-stop-visits` for runtime alone. Parquet needs PyArrow and tries Zstandard,
Snappy, gzip and finally uncompressed output.

For a year spanning multiple schedules, point the converter to a folder with
GTFS ZIPs covering non-overlapping dates. Put the ZIPs directly in that folder.
For example, use the following notebook settings or pass `--gtfs feeds` with the
same start and end dates.

```python
GTFS_PATH = Path("feeds")
START_DATE = "2026-01-01"
END_DATE = "2026-12-31"
```

Calendars and exceptions determine service dates. For a folder of ZIPs or a list
of feeds, the log flags dates outside every feed's range separately from dates
with scheduled service and no matches. Feed ranges come from `feed_info.txt`
when available, otherwise from the calendar and exception dates. Overlapping
feeds count once if their service IDs and trip matching fields agree for the
selected routes. Resolve conflicts with a dated signup CSV using confirmed dates.

You can also supply a single ZIP, an extracted feed or an explicit list such as
`GTFS_PATH = [Path("feeds/winter.zip"), Path("feeds/summer.zip")]`. The CLI
equivalent is `--gtfs feeds/winter.zip feeds/summer.zip`. In a notebook, check
`exit_code` after running the cell. Use a fresh output folder after a failed run.

Diagnostics include `rejected_runtime.csv` and `rejected_visits.csv` when missing
vehicles exclude rows. The converter counts these rows before deduplication, so
overlapping exports can repeat them. The log shows how many duplicate normalized
source rows were removed from each retained report.

### Overlapping CLEVER exports

Route exports and systemwide samples can share an input folder. Repeated trips
are compared by service date, CLEVER trip token and vehicle. Visits also use
timepoint sequence. A repeated key can come from a single export. The converter
keeps one equivalent record. If one version fills blanks in another, it must
contain every supplied value and agree on all populated fields to be retained.

When only the two actual timestamps differ, the converter checks for separate,
positive, non-overlapping intervals against a common scheduled start and finish.
It keeps one trip for coverage and visit matching. With diagnostics enabled,
`runtime_intervals.csv` preserves the original timestamps and a source file for
each distinct version.

- `single_interval_in_schedule` keeps the only interval overlapping the scheduled
  trip when every earlier interval ended by the scheduled departure.
- `multiple_intervals_in_schedule` means every interval overlaps scheduled
  service. Both raw timestamps stay blank because the gap's meaning is unknown.
  With planning times enabled, matched terminal visits can still establish the
  departure, arrival and runtime.

Other disagreements stop conversion by default (`CONFLICT_POLICY = "error"`).
For a test run, set `CONFLICT_POLICY = "quarantine"` or pass
`--conflict-policy quarantine` with diagnostics enabled to continue without any
version of a disputed key. Check `trips_conflicts.csv` and
`visits_conflicts.csv` for the differing fields and a representative source
filename for each version. Check `unmatched_visits.csv` for visits left without
a runtime trip. The excluded records cannot count as matched GTFS service.
An empty output group still returns an error.

### Collect missing CLEVER reports

Start with `data_collection_checklist.csv` in the output folder. With diagnostics
enabled, the converter writes one row per calendar date in the requested or
inferred window, regardless of output grouping. Filter to your intended sample
dates and use `recommended_action` to decide which exports to check next.
`runtime` means Event Runtime Analysis and `visits` means Stop Visit Events.
The two reports have separate statuses, coverage percentages and route lists.

| Status | What the collector should check |
| --- | --- |
| `MISSING` | No scheduled route has usable input for this report. Check the date and export filters. |
| `PARTIAL` | Some scheduled routes have usable input. Check the remaining IDs in `runtime_missing_routes` or `visits_missing_routes`, even when the daily percentage passes. |
| `REVIEW` | All routes have input, but daily coverage is below the configured threshold or a route has zero matches. Check the detailed audits before downloading again. |
| `OK` | All scheduled routes have input and at least one observation counted toward coverage. Daily coverage passes for each measurement basis. Individual routes may still be below threshold. |

`scheduled_routes` counts routes with active service after route filters.
`runtime_routes_present` counts those with retained runtime records, and
`visits_routes_present` counts those with actual timepoint observations before
trip matching. The two `*_unmatched_routes` columns list supplied routes with
zero linked observations. A date can need both collection and review. Route
lists use ` | ` between IDs. Import these columns as text to keep leading zeros.
Check `source_files.csv` for rejected inputs before concluding an export was
omitted. An absent record does not prove a trip was canceled.

For example, if runtime passes and just two of 88 scheduled routes have visits,
obtain the missing stop events. If all 88 have visits and daily coverage is 79%
at an 80% threshold, review the coverage and matching details first.

Visits alone use `volume` comparison. If the date mixes timepoint calls and
trips with visits, `visits_basis` is `mixed`. The combined percentage stays
blank and `daily_coverage.csv` gives the separate rates. A disabled report is
marked `DISABLED`. Without GTFS, the checklist shows only `PRESENT` or `MISSING`
for each enabled report, with no expected route counts or percentages.
`OUTSIDE_GTFS` means check feed dates first. `NOT_SCHEDULED` means no selected
service is scheduled on a date within the feed.

### Check CLEVER coverage against scheduled service

Supply `--gtfs`, `--start` and `--end` to audit the full period, including the
first and last days of a sparse sample. Otherwise the date range runs from the
first retained service date through the last. The GTFS calendar and exceptions
determine which trips count. Restrict the comparison with `--routes` if you only
exported selected routes.

For each enabled report, the log lists all calendar dates with no retained
CLEVER rows, including gaps between months. Both reports use the same inclusive
window. Inferred dates span the earliest and latest retained dates in either
report. The log also flags days with visit rows but no usable actual times.
These checks can include days without scheduled service. Without GTFS, the
converter checks for missing days only and computes no coverage percentages.
Disable an intentionally omitted report with `--no-stop-visits` or
`--no-trips-performed`.

- `daily_coverage.csv` gives the scheduled and observed totals for each service
  date, report and measurement basis. The log lists dates with zero coverage
  separately from dates with positive coverage below `MIN_COVERAGE_PCT`
  (default 80). Exactly 80% passes at the default. Setting the threshold to
  zero keeps the missing-day warnings. The same rules apply to each route.
- `timepoints_by_date.csv` checks stop events by route and date. For paired
  reports, `observed` counts distinct GTFS calls marked `timepoint=1` with
  an actual arrival or departure on a matched trip. A unique stop ID identifies
  a call. For repeated stops the converter and TIDES QA first look for a
  unique scheduled time at that stop. CLEVER numbers timepoints and GTFS
  numbers all stops, so the same number can refer to different calls. Sequence
  breaks ties among calls at the matching time or serves as a fallback when
  no scheduled time matches.
  A vendor stop ID can match a unique scheduled time. Two vehicles reporting
  the same call count once. `input_events` counts distinct CLEVER observations
  before linking to runtime records, so you can distinguish missing inputs from
  failed links.
  - If a route has no explicit GTFS timepoints that day, `trips_with_visits`
    compares trips with at least one actual observation to scheduled trips.
    Daily totals keep trips and timepoint calls separate.
  - For visits alone, `comparison=volume` compares distinct observed CLEVER
    events or trip tokens with the corresponding scheduled count. This ratio
    can exceed 100% and cannot prove individual calls matched.
- `schedule_by_date.csv` divides distinct matched GTFS trips by scheduled trips
  for each route and service date. Two vehicles reporting the same departure
  count once. `NO_RECORDS` means zero matches. Check `runtime_records` for trips
  that failed to match. Positive coverage below `--min-coverage` gets
  `LOW_COVERAGE`. A route with records but no scheduled service
  gets `NOT_SCHEDULED` and a blank percentage. The console summarizes each warning
  with up to five examples when diagnostics are saved. Low coverage alone does
  not suppress output or prove a cancellation. The separate TIDES QA tool retains
  its 90% default. Pass `--min-coverage 80` to that tool to compare the same threshold.
- `coverage_by_service.csv` groups scheduled trips by signup and GTFS `service_id`.
  To combine IDs manually, set `SERVICE_GROUPS = {"01": "Weekday", "02": "Weekday"}`
  or pass `--service-group 01=Weekday --service-group 02=Weekday`. Command-line
  entries replace the configured mapping. Unmapped IDs keep their own names.
  The report lists contributing IDs and counts each service date once per group.
  `coverage_pct` uses all scheduled trips. `coverage_on_data_days_pct` uses only
  dates with at least one retained runtime record anywhere in scope. A blank
  sampled percentage means no such dates. Compare both percentages when testing
  a sample such as one weekday per month.

### Trip times for planning

When both reports are present the converter uses the same planning fields in
Parquet and CSV. It keeps the original Event Runtime Analysis timestamps in
`raw_actual_trip_start` and `raw_actual_trip_end`. Schedules and trip identifiers
are unchanged. Set `PLANNING_TIMES = False` or pass `--no-planning-times` to
restore the previous columns and timing definitions. Runtime-only exports
continue to use the original trip clock.

- `actual_trip_start` uses Departure Time at sequence 1. `actual_trip_end`
  uses Arrival Time at the last timepoint with sequence greater than 1.
  Each visit must uniquely match the corresponding scheduled timestamp,
  including the date. An intermediate timepoint cannot fill a missing terminal.
- `planning_runtime_min` is the difference in minutes. Filter
  `trip_timing_status` to `complete` for full-trip analysis. Other values are
  `missing_departure`, `missing_arrival`, `missing_both` and `invalid_order`.
  A lone usable endpoint remains available. If arrival is at or before
  departure, both planning timestamps are blank. Coverage can vary by route.
- Visit fields `arrival_time_source` and `departure_time_source` identify
  the original field used. The generic Actual Time fallback remains visible
  on visits. It does not qualify as a direct terminal event. Trip fields
  `actual_trip_start_source` and `actual_trip_end_source` show the source or
  the reason for a blank. `no_terminal` indicates no unique scheduled match.
- Check endpoint coverage before interpreting percentiles. A usable
  intermediate stop observation can still support stop or segment analysis
  even if the trip has no verified full runtime.

### How to interpret matches

The performed key uses service date, CLEVER trip token and vehicle. It stays the same when a GTFS trip is assigned. The schedule lookup checks the active service, including calendar exceptions and scheduled times beyond midnight. Runtime starts before 03:00 belong to the preceding service day by default. Stop Visit Events must carry the operating date in `Date`.

The converter first checks the GTFS ID, then an optional feed-specific crosswalk, then a unique exact scheduled start and finish on the same route and date. A conflicting time or block prevents assignment. The crosswalk must match `feed_info.feed_version` and needs these CSV headers.

```csv
feed_version,route,tsde_trip_id,gtfs_service_id,gtfs_trip_id,gtfs_block_id
```

Use the CLEVER token in `tsde_trip_id` only when that identifier relationship is known. Without a usable crosswalk the converter still checks IDs and times. Expand frequency-based schedules before matching.

Review the following files in the run's `clever` directory before interpreting OTP.

- `trip_match_summary.csv` and `trip_match_audit.csv` show which assignments succeeded or conflicted. Unresolved scheduled IDs stay blank. For a unique candidate, compare the proposed GTFS trip and block with the reported block. The start and end differences are CLEVER minus GTFS in whole seconds. Exact time comparisons avoid floating-point rounding without allowing real discrepancies.
- `daily_coverage.csv` summarizes [scheduled service coverage](#check-clever-coverage-against-scheduled-service). See `schedule_by_date.csv` for trips, `timepoints_by_date.csv` for visits and `coverage_by_service.csv` for service groups.
- `route_coverage.csv` separates runtime-only routes from routes with linked timepoints. When GTFS is supplied, conversion fails if no GTFS trips match or if a route with visits has no GTFS-linked timepoint trips.
- `runtime_by_date.csv` compares durations for trips with valid scheduled and actual times. Inspect coverage before generalizing to a full service period.

## Review stop amenities

The facilities profile runs two existing scripts. `stop_survey` (`stop_upgrades_survey.py`) counts amenity status for every served stop. `stop_flags` (`stop_upgrades_flagger.py`) lists stops whose ridership meets a standard but lack the amenity. Either reads the proposed GTFS `stop_amenities.txt` or a one-row-per-stop CSV or Excel inventory. The proposal is experimental and may change. See [google/transit#608](https://github.com/google/transit/issues/608).

Set these in `input_paths.txt`. Leave `stop_amenities` blank to read `stop_amenities.txt` from the GTFS feed folder or ZIP. A file named here takes precedence, and the run log names the file used.

```text
stop_amenities = C:\Data\stop_amenities.txt
stop_ridership = C:\Data\stop_ridership.csv
```

`stop_ridership` is a CSV with a `stop_key` column, `stop_code` by default, and one row per stop. Name its boardings column for the units of the thresholds, for example:

```csv
stop_code,average_weekday_boardings
1001,30
1002,25
```

To change a threshold, remove the `# ` in front of that line in `stop_improvement_standards.txt`. A missing, empty or comment-only file keeps the defaults. A partial file changes only the keys it supplies.

```text
ridership_metric = average_weekday_boardings
shelter_min_boardings = 25
```

Thresholds stay outside the GTFS feed. A repeated or unknown key, a monthly or other unsupported metric, or a negative, non-numeric or infinite threshold blocks `stop_flags` with the file, line and correction. The survey and other jobs still run. Each run copies the file to `settings` and records the values in effect and their source lines in `run_summary_runlog.txt`. The automatic profile skips `stop_flags` without `stop_ridership`. Missing ridership never makes a stop a candidate.

How the draft is read:

- Status 1 is present and 2 is absent. Status 0, a blank and a stop with no record are unknown, and 3 (nearby, not part of the stop) needs review. The original code stays in `*_RAW` columns, and every served stop stays in the denominator.
- Shelter maps to SHELTER and waste containers to TRASHCAN. Seating stands in for BENCH: any seating counts. Other types, such as lighting, keep their own status columns. The pad is evaluated only from local data, never inferred from the feed.
- IDs are checked against `stops.txt` before the reporting key is applied. A record on a station (`location_type = 1`) applies to its child stops. A child's own record takes precedence, and a difference is listed for review. Repeated records that agree count once. Platforms that share a stop code keep one status when their records agree and become `conflicting` otherwise.
- Orphan IDs, invalid statuses, duplicates and shared codes are listed with their line numbers in `stop_amenity_issues.csv` and the Inventory Issues sheet.

## Monthly route profile

Add `route_profile` to `include` in `run_settings.txt` to run the profile last.
Keep `profiles = auto` for the usual reports. Set both period dates to the
month under review. The profile needs a fixed-schedule GTFS feed, pandas
and openpyxl. For a focused run, choose one command.

```shell
python run_planning_tools.py --only route_profile
python run_planning_tools.py --only coverage,ntd,route_profile
python run_planning_tools.py --only coverage,title_vi,route_profile
python run_planning_tools.py --only coverage,title_vi,tides_qaqc,otp,ridership,route_profile
```

Open `route_profile/route_profile.xlsx`. Each tab has a matching CSV. The first
command needs only schedule data. The other commands add indicators when the
corresponding inputs are available. The job reads successful reports from the
same run by exact `route_id`. Missing, ambiguous or unavailable evidence leaves
the affected indicators blank. Check Sources and the job logs before comparing
routes. A numeric zero is a reported value.

- **Routes** retains every row from GTFS routes.txt, including idle and internal
  routes. Excluded routes retain scheduled trips and have blank passenger KPIs.
  Period trips and days in service account for additions and removals.
  Service days shows the weekdays with any service. List agency holiday
  dates in `holidays.txt` as YYYY-MM-DD, one per line. Holidays served lists
  the dates with trips, and Holiday trips counts them across all listed dates
  in the period. They are already in the period totals. If no holiday was
  configured in the window both fields are blank. The Sources tab identifies
  each date's active service IDs. Other calendar exceptions can be special
  events or partial changes and do not automatically become holidays here.
  The ridership job supplies average weekday boardings per observed day.
  The OTP job supplies weekday on-time share of evaluated visits and the
  median and 85th percentile of observed trip runtimes. Review the sample counts.
- **Typical service** uses the most common service set by day type in the
  reporting window, excluding configured holidays. Span is the time from first
  to last departure. The daily headway averages directional means and includes
  service breaks. **By period** shows departure counts, intervals and median
  scheduled runtimes by direction. A single departure has no headway.
  Service times can exceed 24 hours. CSV departure times are fractions of a day.
- **Annual hours** applies the feed to the fiscal year containing the first
  reporting date. Set `fiscal_year_start_month = 7` in `agency_settings.txt` for
  July through June. The default is January. Check `layover_in_revenue_hours`.
  The profile uses the scheduled-hours calculation at full-year scope. It
  assigns pull-outs to the following route and layovers and inter-trip
  deadheads to the preceding route. Partial-year feeds leave totals blank.
  Keep `tods_movements_complete = false` unless all movements are supplied.
  The report separates recorded non-revenue trip hours, unresolved gaps and
  excluded GTFS trips. These figures cannot establish actual vehicle hours.
- **Data quality** shows the TIDES readiness report for the whole period. Record
  coverage compares recorded and scheduled trips across all day types. The
  weekday performance columns use their own samples. Missing records do not
  prove that trips were cancelled. Review the QA columns in Routes before
  using an observed result. Unchecked means there was no matching QA report.
- **Network** shows the single dissolved passenger footprint when coverage
  succeeds. A stop shared by several routes contributes to each route but only
  once to the network. Never sum the route estimates. GeoPandas and ArcPy use
  the same active passenger calls and the same population geography for jobs.
  Review individual mapped shares and missing measures in
  `coverage/route_coverage.csv`. The original four columns are still available
  in `coverage/route_residents.csv`.
- **NTD by day** preserves the validated service-period results from the
  optional `ntd` job, including flags and source rows. Routes uses only
  unambiguous passenger weekday matches. The NTD columns give daily boardings,
  boardings per revenue hour, per actual trip and per revenue mile, average
  unlinked trip length and distance-weighted onboard load. TIDES weekday
  boardings remain separate. Each metric retains its own denominator checks.
- **NTD totals** shows the inputs to the two passenger-mile ratios by route,
  by day type and across reported service. Check the omissions before using
  system results. For example, a partial route workbook covers only a subset.
- **Sources** lists the reporting window, selected dates, calculation rules
  and inputs. The independent `title_vi` job supplies the minority-route flag.
  A blank means no classification.

Excel shows one decimal for hours, minutes, average boardings, PPH, PPT,
average trip length, average onboard load, OTP and record coverage. PPM and the stop radius retain two. Trips and
estimated people and jobs use whole numbers. These formats leave stored
values, CSV precision and QA thresholds unchanged.

## Monthly network coverage and Title VI monitoring

Use `--only coverage` to estimate the population and jobs served across the network.
Use `--only title_vi` for the optional route and stop classifications. To run both
in one batch, use `--only coverage,title_vi`. Each job has its own inputs, output
folder and status. Both use the reporting period in `run_settings.txt` or the
full feed span when both dates are blank. The calendar includes service additions
and removals. The runner excludes internal routes, optional event exclusions and
calls that allow neither pickup nor drop-off.

### One network estimate

Provide a prepared regional demographics layer or the paired Census inputs
described below. Include every jurisdiction served. Use the finest reliable
geography available for each measure. Allocating a tract estimate to blocks
does not create observed block counts.

The runner buffers the active passenger stops by `coverage_miles`, dissolves
overlaps once and allocates each polygon's counts by area. Use a blank
`coverage_service_ids` for every active service or enter a comma-separated list
to narrow the selection. Either way, `coverage/coverage_summary.csv` has **one
data row**. The pre-service setting `min_daily_trips` has no monthly effect.
Use `coverage/coverage_stops.csv` to audit the stops. The estimate measures
straight-line proximity, without accounting for barriers or service frequency.

The summary lists residents, minority residents, households, low-income households
and jobs. A blank means unavailable. A zero means the estimate rounded to zero.
`layer_coverage_pct` measures the share of the dissolved buffer mapped by the
input polygons. It cannot certify the completeness of individual counts. If
less than 99.99% is mapped, the run summary flags partial coverage. Partial
figures describe only the overlap. No overlap leaves all counts blank.

With an explicit `low_income_cutoff`, GeoPandas sums the B19001 bands below
that boundary when available. For a prepared count, provide matching
`cutoff_usd` metadata on every polygon. ArcPy requires that metadata for an
explicit cutoff. Without a cutoff the summary uses the source definition.
Review `income_definition`, `unavailable` and the job log before comparing runs.

### Jobs served on the population geography

If a prepared population layer already contains `tot_empl`, `EMP_TOT` or
`C000`, leave `employment_csv` blank. This also applies to raw Census joins
that include employment. Without either source, jobs stay blank. Existing
settings folders can omit this key.

For a separate workplace table add the following paths in `input_paths.txt`.
Use paths relative to the settings directory or absolute paths.

```ini
demographics = ../data/population.gpkg
employment_csv = ../data/workplace_counts.csv
```

Provide full polygons with unique Census GEOIDs, stored as text with leading
zeros. Supply a complete CSV with one nonnegative whole count per area.
For LODES workplace area characteristics use a single year, all jobs (JT00),
all workers (S000) and the C000 count. Join the workplace rows to the full
list of corresponding Census blocks first. Fill verified zero-job blocks
only after checking the file coverage and vintage for each state. A sample
of the prepared table follows.

```csv
GEOID20,C000,jobs_year
010010001001001,23,2024
010010001001002,0,2024
010010001002001,14,2024
```

The runner accepts `GEOID20`, `GEOID`, `GEOID10`, `w_geocode`, `GEO_ID` or
a full-length `FIPS`. The optional `jobs_year` must identify one year.
The population IDs determine the geography independently of Title VI settings.

| Population layer | GEOID length | Workplace allocation |
| --- | --- | --- |
| Census blocks | 15 | Match each block directly |
| Block groups | 12 | Sum by the first 12 digits |
| Tracts | 11 | Sum by the first 11 digits |

Counts at the same level are accepted directly. Duplicate IDs, mixed levels,
a coarser employment source, missing population keys or two jobs sources stop
coverage with a diagnostic in `coverage/console.log`. Extra areas outside the
population layer are ignored and counted in the log. Matching the parent
GEOIDs alone cannot establish that every child block was supplied.

For each route and the network, multiply people and jobs by the same share
of each full polygon inside the dissolved buffers. Round once after summing.
A partial footprint leaves the jobs estimate blank and flags the mapped
population. Jobs served measures workplace proximity. Uniform allocation can
overstate or understate nearby jobs in areas with concentrated employment.
Record the source year and geography when comparing schedules. The runner
does not download data or modify input layers.

### Review ArcGIS coverage and repeat a run

Set `projected_epsg` in the agency settings to a projected coordinate system
appropriate for the service area. ArcPy projects a private copy of the Census
polygons before calculating the original areas. A source with a defined
projection can have a zero factory code. The worker checks the projection
and linear units of the saved outputs and tests one stop before the network
dissolve. A first stop outside the supplied Census area is allowed.

For long coverage and monitoring jobs the runner shows elapsed time for
the current job and the latest log message every minute. Several messages
can repeat during a single ArcGIS operation. See `coverage/console.log` or
`title_vi/console.log` for the complete sequence.

- `coverage/network_area_audit.csv` compares the saved network footprint
  with the sum of clipped areas and the area of their union. An inconsistent
  network stops coverage. The worker writes a valid network summary before
  calculating route estimates.
- `coverage/route_area_audit.csv` repeats the check within each route when
  `route_profile` is selected. A discrepancy above the 0.01% tolerance
  between the sum and union, or excess area above the footprint tolerance,
  puts that route in **Review**. Check its `issue` column. Its counts stay
  blank while other routes can still have results. Different routes can
  legitimately serve the same people and jobs.
- Both checks use planar square metres from the stored geometries.
  The geodesic columns and `old_method_would_fail` are diagnostic only.
  A flag in that column alone does not withhold an estimate.

ArcPy stores the checked network polygon in `coverage/footprint.gdb` with
`coverage/verified_footprint.json`. A later run under the same output root
can reuse the dissolve after verifying stop IDs and buffer geometry, radius,
projection, ArcGIS version, worker code and saved polygon geometry.
`coverage/footprint_source.txt` identifies the earlier run on reuse.
The runner recalculates the demographic overlay, route coverage and any
requested monitoring results. Choose a new output root for a fresh dissolve.
Keep all local run folders private.

### Optional monitoring

Set `title_vi_census` in `input_paths.txt` to the monitoring Census folder
or prepared classifier layer. Set `title_vi_service_area` in
`agency_settings.txt` to the adopted reference polygon. Both paths may be
relative to the settings folder. Check `title_vi_acs_end_year`,
`title_vi_geography` and `projected_epsg`. Use scheduled trips with shapes.
The monthly job follows `gis_backend` and `gis_python_exe`. Both backends
write the three classification CSVs under `title_vi/`. The standalone
classifier and pre-service change workflow still use GeoPandas.

- **ArcPy** requires a prepared shapefile with its sidecars or a single-layer
  polygon GeoPackage for each input. Use a known CRS and unique text
  `GEOID20`, `GEOID` or `FIPS` values of sufficient detail. Pair `POP_TOT` and
  `MINOR_CNT`, or `total_pop` and `minority`, with actual counts. Null,
  negative or inconsistent counts block this job. The worker reads features
  without editing them. Review its settings and counts in `title_vi/console.log`.
- **GeoPandas** also reads native ACS folders and zipped shapefiles and
  produces catchment statistics and map layers. Auto mode prefers ArcPy
  for prepared layers and uses GeoPandas for folder or ZIP inputs when
  installed. An explicit selection never switches engines.

For prepared inputs, optionally label the source with
`title_vi_census_vintage` in `agency_settings.txt`. The default area rule is
strictly above the population-weighted minority share of the reference
polygon. Set `title_vi_area_minority_pct` only for a published inclusive
cutoff in percent. For example, `52.5` means at least 52.5 percent.
The polygon is still required and the calculated reference share is recorded.

The default route test is at least one third of scheduled revenue miles.
The screen allocates lengths by the overlap of 100-foot strips on each
side of pieces up to 500 feet long. Stops qualify when at least half the
covered portion of a 100-foot circle is in minority areas after rounding
to three decimals. Inspect areas close to a threshold. Projection, curve
and buffer differences can change results across GIS engines.

If the agency uses a separate stop rule, verify `express_routes.txt` and set
`title_vi_express_by_stops = true`. Each distinct passenger stop on an
identified route counts once. Ties qualify. An unknown stop withholds the
vote. See `route_method`, `note`, and the outside-Census shares in the CSVs.
Running `python run_planning_tools.py --only title_vi --validate-only` checks
the selected interpreter and paths. Omit `--validate-only` to read features
and measure routes. Include `route_profile` in the same run to populate its
minority-route column.

The monitoring job uses all active passenger service in the period, independent
of the planning service ID filter. It runs the existing classifier on each
eligible trip template once. It does not weight mileage by the number of service
dates. Join `title_vi/minority_routes.csv` by `route_id` and
`title_vi/minority_area_stops.csv` by `stop_id`. Keep missing classifications
separate. The reference polygon sets the monitoring benchmark and never clips the
planning totals. These classifications support screening. The pre-service runner
validates the separate service-change thresholds.


## Prepare Census data for coverage

Set the current GTFS feed and choose one input method in `input_paths.txt`. Use paths relative to the settings directory or absolute paths.

- **Prepared layer.** Set `demographics` to a shapefile with its SHX, DBF and PRJ sidecars, or a GeoPackage with one polygon layer. Export just the desired layer if a GeoPackage contains several. Use the field names expected by the selected backend. For example, use `total_pop` and `minority` for GeoPandas, or `POP_TOT` and `MINOR_CNT` for ArcPy.
- **Native ACS block groups.** Set `demographics` to the [B03002 and TIGER folder](#native-block-groups-for-title-vi-monitoring). Set `title_vi_acs_end_year` in `agency_settings.txt` for another five-year release. The default is 2023. The `census` job reuses the classifier's reader and writes `census/joined.shp` with the original 12-digit GEOIDs and counts. It needs GeoPandas in the GIS or regular Python interpreter even if ArcPy runs coverage. Only population and minority population are available from this table. See `census/console.log` for source details.

For either option, leave `census_csv` and `census_shp` blank. The supplied layer or ACS table defines the study area. The runner ignores `county_fips.txt` for these inputs. Reuse an ACS result by setting `demographics` to its joined shapefile with the same backend. The block-level `--resume-coverage` option remains specific to the paired downloads below.

```ini
demographics = ../data/title_vi
census_csv =
census_shp =
```

To use a prepared GeoPackage instead, change the first line to `demographics = ../data/coverage.gpkg`. Run `python run_planning_tools.py --only coverage --validate-only` to check input paths, layer metadata and filenames. Remove `--validate-only` to process the actual data. This job measures service coverage. It does not run the Title VI classifier.

**Paired raw downloads.** Leave `demographics` blank and supply both directories. If the settings and Census directories are siblings, use the following entries.

```ini
demographics = ""
census_csv = ../Census/census_csv
census_shp = ../Census/census_shp
```

The runner searches nested directories for Census tables (CSV, CSV.GZ or ZIP) and extracted TIGER blocks named `tl_*_*_tabblock20.shp`. Include each state once, with its sidecars. A ZIP may stay beside its extracted copy. ArcPy requires block-level P1. GeoPandas uses TIGER POP20. Supply block-level H9 for household counts. Without it GeoPandas uses housing units, including vacant units. Review optional table warnings before interpreting the results.

Edit `county_fips.txt` in your settings directory. Enter one five-digit county or independent city code per line. Preserve leading zeros. The runner reads the first word, ignores names and comments, and removes duplicates. All example entries are commented out. For example, these two entries include Fairfax County and the independent City of Fairfax.

```text
51059 Fairfax County
51600 Fairfax city
```

A missing or empty list blocks raw coverage by default. For an intentional all-county run, leave the list empty and set `allow_unfiltered_census = true` in `run_settings.txt`. Active codes still apply. Malformed codes block preparation in either mode. Existing settings directories can add the new keys by hand. `--init` only creates missing files.

```shell
python run_planning_tools.py --only coverage --validate-only
python run_planning_tools.py --only coverage
```

Validation checks paths, filenames, sidecars, code format and package availability. It does not open the Census tables or run a spatial join. Verify the listed counties in `run_summary.csv`. During execution the `census` step prepares `census/joined.shp` for `coverage` in the same run folder and GIS environment. ArcPy selects features on each source layer. GeoPandas reads one layer at a time and retains matching rows before combining them. Review `census/console.log` for retained counts. Zero matching blocks fail preparation. Before coverage, the runner checks the completed layer against every selected county. Other eligible reports can run independently.

### Retry coverage after a completed join

Keep `joined.shp` and its sidecars together. You can rerun only coverage without editing the raw paths or rebuilding the layer. Replace `run_example` with the previous run folder. These command paths resolve from the repository root.

```shell
python run_planning_tools.py --coverage-log planning_runs/run_example
python run_planning_tools.py --resume-coverage planning_runs/run_example/census/joined.shp --validate-only
python run_planning_tools.py --resume-coverage planning_runs/run_example/census/joined.shp
```

For a pasted notebook cell, set `RESUME_COVERAGE` near the top of the runner to the joined shapefile path. Leave `ONLY_JOBS` blank or set it to `coverage`. Clear `RESUME_COVERAGE` after the retry. To read a prior log without running a report, call `show_coverage_log(Path("planning_runs/run_example"))` in a subsequent cell. Failed Census and coverage jobs show the last 40 log lines in the notebook.

A retry uses the current GTFS and coverage settings and writes a fresh run folder. It checks the saved block geography and the population field for the selected GIS backend. Use the same backend that produced the layer. The saved counties must match the active list exactly. If you explicitly allow an empty list, the runner reports the counties found and cannot check for omitted counties. Rebuild after changing data vintages or geographic scope. To adopt a layer permanently as an ordinary prepared input, set `demographics` and clear the raw paths.

ArcPy uses a private temporary file geodatabase for the working copy and projections. Before calculating areas, it verifies the copy's location, record count and fields. If the copy remains unreadable or incomplete after brief retries, it attempts a separate export. If both attempts fail, check the coverage log for both errors. The original layer remains unchanged. Temporary files are removed at the end of the run when ArcGIS releases its locks.

For a prepared ArcPy layer, check the count fields named in `coverage/console.log`. The Census join marks allocated block counts with `CNT_ALLOC`. Other sources can provide direct counts without that field. Confirm that each count describes its own polygon. To guard against older block joins that repeat whole tract totals, the script prefers a rate times its total on unmarked layers when both fields exist. It warns when that choice replaces an available count.

### Check whether Dissolve lost any coverage

ArcPy screens buffers with WITHIN. A buffer can span two pieces of a dissolved area or lie along a slightly shifted boundary. The screen alone does not measure missing area. The tool measures each flagged buffer against the combined footprint and saves a CSV for each attempt. During a long check, `coverage/console.log` shows the attempt, checked and total buffers, how many used a local clip, how many exceed tolerance and elapsed time. The tool logs progress and flushes the CSV every 50 buffers, after a buffer finishes if at least a minute has passed since the last update, and at the end. The first message gives the CSV path.

For at least 50 flagged buffers and one projected dissolved feature, nearby checks can reuse a local clip of the footprint. Each window extends past the whole buffer. The tool verifies that the clip adds no area. It accepts only a zero remainder from this shortcut and measures any positive remainder again against the original footprint, including tiny slivers. If the first 50 checks all require the full calculation, the tool stops making clips for that attempt. Unusable clips, geographic coordinates and multi-feature dissolves use the full calculation. These clips are only for verification. The original dissolved geometry still determines the area used to estimate demographics.

- `COVERED` means no measurable area remains.
- `WITHIN_TOLERANCE` means the uncovered area fits both bounds. It cannot exceed the buffer perimeter times the dataset XY tolerance or 0.001 percent of the original buffer area. This is a numerical allowance for this check.
- `LOSS` means the uncovered area exceeds at least one bound. When Pairwise Dissolve and overwriting are available, the script makes one new dissolve from the original buffers and checks it again. If verification still fails, the analysis stops before clipping or estimating demographics.

Review `*_dissolve_standard.csv` and, if generated, `*_dissolve_pairwise.csv`. Each row shows a buffer identifier, stop ID when available, original and uncovered square metres, uncovered percentage and the allowed area. Overlapping buffers can share the same uncovered area. Summing the rows would double count those gaps. A passing retry uses the recalculated service area. The original audit stays available.

## Which analyses will run?

Choose comma-separated profiles in `run_settings.txt`. The default `auto` selects QA and scheduled reports. Either TIDES path adds operations and ridership. Setting `ntd_workbook` adds monthly NTD route productivity. Setting `max_load_workbook` adds [crowding](#check-monthly-trip-loads) independently of TIDES. A proposed feed adds changes. A demographics layer or either raw Census path adds coverage. Setting `title_vi_census` adds monitoring. Add `route_profile` to `include` for the consolidated workbook.

The `auto` profile adds facilities when you set `stop_amenities` or `stop_ridership`, or when the GTFS folder or ZIP contains `stop_amenities.txt`. An explicit `stop_amenities` path takes precedence. Without `stop_ridership`, `auto` runs `stop_survey` and skips `stop_flags`.

Add `spacing` to `include` for regular spatial QA. Use `all` to assess every registered job. Individual `exclude` entries take precedence over `include`. Command-line `--only` overrides both. Run `--list` for the current registry.

| Profile | Jobs | Main output or assumption |
| --- | --- | --- |
| history | archive | Feed periods, calendar issues, trip counts by date and route changes |
| qa | calendar | Service IDs, calendar and representative day counts |
| scheduled | headways, route_stops, interlining, hours | Representative weekday headways and span, stop lists, shared blocks and scheduled service hours |
| operations | tides_qaqc, otp | Route readiness and coverage checks, OTP, trip and segment runtime tables, and an agency target comparison |
| ridership | ridership | TIDES ridership and load summaries where counts are available |
| ntd | ntd | [Monthly route productivity](#check-monthly-ntd-route-productivity) from one NTD workbook |
| ridecheck | ridecheck | [Aggregate ridership](#aggregate-ridership-without-tides-passenger-counts) from one signup or month |
| crowding | max_load | Trip load flags from one prepared Statistics by Route and Trip workbook |
| spatial | spacing | Pattern-based spacing using GTFS shapes and the configured projected CRS |
| coverage | coverage | Network coverage using quarter-mile stop buffers and prepared or raw Census inputs |
| title_vi | title_vi | Optional monitoring classifications by route and stop |
| route_profile | route_profile | [One route profile workbook](#monthly-route-profile) and matching CSVs |
| changes | route_diff, stop_diff | Two GTFS feeds. The default assumes a complete proposed network |
| facilities | stop_survey, stop_flags | Amenity status of every served stop, and stops whose daily average boardings meet a standard but lack the amenity |

The runner dispatches only the registered jobs. It never discovers and executes arbitrary scripts. It uses native CLI flags when available. Service hours, trip loads, spacing and ArcPy coverage use small adapters in isolated child processes. Keep the repository and interpreter paths trusted. No agency input or repository script is rewritten.

## Settings that affect results

- **Scope.** Use inclusive ISO dates for the reporting period. The runner selects representative schedules within this period. The calendar service summary still covers the feed. Check `run_scope.csv` before comparing outputs from different jobs.
- **Holidays.** GTFS determines scheduled service, including date exceptions. The TIDES scripts infer a separate Holiday category when regular service is replaced. Add dates to the optional `holidays.txt` if you want a date in that category even when ordinary service runs. Dates in this file also label the service-hours calendar. That report uses weekday/weekend labels otherwise, so add any dates you want explicitly labeled Holiday there. The runner disables the automatic federal holiday list for hours. The calendar service summary retains its federal holiday reference for QA. Listed holidays remain in period totals and are excluded from typical dates when a period is set.
- **Route lists.** One route per line. `route_key` in `agency_settings.txt` sets how each line is read. `auto`, the default and the value used when the key is missing, matches `route_id` or `route_short_name` and rejects a line that matches more than one route. `route_id` and `route_short_name` match only that field, and a short name can select several route IDs. Each run writes `route_lists.csv` with every entry, its status (`matched`, `no match` or `ambiguous`) and the matched route IDs and short names. [How route lists reach each report](#how-route-lists-reach-each-report) shows what each report receives. Event routes stay in service unless `exclude_events = true`. The express list supplies the trip load screen and GeoPandas coverage. Both express and local coverage use the same distance. The two feed comparisons examine full inputs. Change `stop_scope` to `after_routes` for a partial proposal in the stop comparison. Route comparison still assumes complete feeds. Duplicate or empty stop codes block stop comparison only. There is no automatic switch to stop_id.
- **Schedule tables.** Where exclusions apply, the runner saves `schedule_tables.zip` for calendar, hours and interlining. It contains only the tables these tools need. Never publish it as a GTFS feed. If excluded trips share blocks with retained trips, check the blocked reports before using block-based results. The other filtered jobs use native route selectors.
- **Internal operating work.** List internal routes in `non_revenue_routes.txt` and repeat only the routes to retain in hours in `operating_non_revenue_routes.txt`. These must occupy isolated, continuous blocks. Inspect `hours/operating_non_revenue_by_date.csv` for recorded movements. These durations do not establish pay.
- **TODS.** Supply a matching TODS 2.1 movement supplement folder or ZIP. Only use `tods_movements_complete = true` when every pull-out, pull-in and deadhead is present. Shared block IDs alone cannot prove completeness. Without confirmation, total vehicle and non-revenue hours stay blank. A configured invalid supplement blocks hours instead of falling back silently.
- **OTP.** The 85% target is a performance benchmark. The child script retains its default scoring window and timepoint rules. The runner compares counts before rounding, by day type and route, in `otp/otp_target.csv`. Check coverage warnings and the number of evaluated observations. The time periods use the repository's sample split and cover 24 hours. The timezone setting records agency context. Supply times already in local service time.
- **GIS.** The short-spacing test flags distances below 1,000 ft. The existing long-gap check uses a separate 1,500 ft threshold and its own nearby-stop logic. Network coverage combines all service IDs unless `coverage_service_ids` is set. Configure [Census inputs](#prepare-census-data-for-coverage) for coverage. GIS defaults to EPSG 2248 (NAD83 / Maryland, US feet), the repository's DC-area default. Auto prefers ArcPy if installed, then GeoPandas. Set `gis_python_exe` to a specific Python executable to run GIS in a separate environment. Use python.exe rather than a .bat launcher.

## Export a stop inventory

Set `route_stop_inventory = all` in `run_settings.txt` and run
`python run_planning_tools.py --only route_stops`. The runner uses `gtfs_current`
(or legacy `gtfs`) from `input_paths.txt`, the agency's `stop_key` and the usual
route exclusions. The job still writes its two route reports.

| Setting | Rows in the additional `route_stops/stop_inventory.csv` |
| --- | --- |
| `off` (default) | No additional CSV. Existing settings folders keep this behavior. |
| `served` | Boarding stops served by selected passenger trips. |
| `passenger` | All boarding stops except those used exclusively by routes in `non_revenue_routes.txt`. |
| `all` | All boarding stops, including stops with no selected passenger trips. |

Use `route_stop_inventory = passenger` for a passenger stop list that retains
unscheduled stops. This checks every trip in the feed before route and calendar
filters. A shared stop stays in the inventory even if its passenger trips fall
outside the selection. The log lists the omitted stop IDs. For a standalone
export, use `--stop-inventory all --inventory-non-revenue-ids R1 R2` with the
exact GTFS route IDs for your system.

Each row contains the configured `stop_code` or `stop_id`, stop name, routes and
directions, X (longitude) and Y (latitude) in WGS 84 decimal degrees. Import the
identifier column as text to preserve leading zeros. The key must be populated
and unique among exported stops. GTFS joins always use `stop_id`.

For example, `10 (0) Northbound | 20 (1) Westbound` lists two routes with their
GTFS direction IDs in parentheses. Each distinct trip headsign appears only at
stops that trip visits. Missing directions and headsigns are omitted.

The inventory omits trips whose headsign is exactly “Not In Service” (ignoring
case and outer whitespace). In `all` mode, stops with only these trips show
“Non-revenue trips only”, or “Test trips only” if all corresponding route long
names contain the word “test”. “No selected service” means the stop has stop
times outside the selection. “No scheduled trips” means it has no stop times.

In `all` and `passenger` modes, the exporter keeps boarding stops missing from the full
`stop_times.txt` and logs a warning with the count and up to five stop keys
and names. Event or seasonal stops may be valid even when this feed has no
trips for them. Route and calendar filters alone never trigger this warning.

To run the exporter directly, use a feed folder or ZIP and choose either
`--all-routes` or an explicit route list. This example includes every route
and uses the repository's sample feed.

```sh
python scripts/gtfs_exports/route_stops_exporter.py --gtfs-path sample_data/gtfs/current/dc_2026.zip --output-dir planning_runs/stops --all-routes --stop-inventory all --primary-stop-key stop_code
```

## How route lists reach each report

The runner resolves each list to `route_id` values once, then passes each report what its script matches on.

| Job | Exclusions passed as |
| --- | --- |
| calendar, interlining, hours | A filtered copy of the schedule tables (`schedule_tables.zip`), by `route_id` |
| headways | `--filter-out` with short names |
| route_stops | `--routes` with the kept `route_id` values. The exporter matches each against short names and route IDs. |
| tides_qaqc | `--routes` with the kept `route_id` values, or the `tides_routes` list when set |
| otp, ridership | `--routes-exclude` with `route_id` values, and `--routes-include` with the `tides_routes` list when set |
| ntd | Matches route ID or public short name. Excluded routes are labeled in the output. |
| max_load | Exclusions and express classifications use GTFS short names matched to `ROUTE_NAME`. |
| spacing | `FILTER_OUT_LIST` with `route_id` values |
| coverage (GeoPandas) | `--routes-exclude` with short names. `--express-routes` takes `route_id` values. |
| coverage (ArcPy) | `GTFS_ROUTE_SHORT_NAMES` with the kept short names |
| title_vi | Active passenger trips by route ID |
| route_profile | Full route inventory with passenger exclusions applied to KPI joins |
| route_diff, stop_diff | None. They compare full feeds. |
| stop_survey | `ROUTE_BLACKLIST` with short names |
| stop_flags | None. It reads the stops in `stop_ridership`. |

Where a script matches short names, the report is blocked rather than run when that matching can't be exact:

- headways, max_load, stop_survey and GeoPandas coverage block when an excluded route's short name is blank or shared with a kept route.
- route_stops blocks when an excluded route's short name equals a kept route's ID.
- ArcPy coverage blocks when a kept route's short name is blank or shared with an excluded route.

## Troubleshooting and verification

The runner checks core columns, calendar bounds, block availability, route lists, selected keys, observation joins, time periods, APC availability, supplement overlap and package discovery. A problem with the GTFS core tables or a setting every report shares stops the whole run. A problem with any other input, a route list, `holidays.txt` or a setting that only some reports read blocks only those reports, with the reason in `run_summary.csv`. Full GTFS validation, ArcGIS licensing, Census field suitability and complete operations coverage still need separate review. The scripts may surface additional findings at runtime. Each child has its own `console.log`. Warning counts are counts of log lines containing “warning”, not counts of data problems.

Review `run_summary.csv` and `run_summary_runlog.txt`. Exit codes are 0 for success, 1 for a runtime failure, 2 for a configuration problem or blocked job, and 130 for interruption. Independent jobs continue after a failure. To reproduce settings, pass a previous run's `settings` folder with `--settings-dir`, repeating any `--only` selection. Original input files must still be accessible. Run folders contain local paths and can include schedule data.

Validated with repository revision `90f2cf3`. Run the regression checks with `python -m pytest tests/test_run_planning_tools.py -o addopts=""`. Python 3.9 and 3.12 were exercised. GeoPandas ran end to end. ArcPy settings were tested without a licensed ArcGIS installation.
