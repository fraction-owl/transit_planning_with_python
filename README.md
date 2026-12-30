# Transit Planning with Python

Transit Planning with Python is an **open-source transit planning and performance analysis suite** for planners and analysts at small and medium-sized transit agencies. A planning team can use shared settings to run a network-wide review, then open individual reports to investigate a route, trip, or stop. The tools use open standards such as GTFS, TODS, and TIDES so agencies can repeat the same analyses across different vendor systems.

## Three core planning workflows

The project is being organized around three recurring responsibilities of a transit planning department:

| Workflow                        | Purpose                                                                                                                                                                 |
| ------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Monthly System Health Check** | Monitor ridership, reliability, productivity, service delivery, coverage, and stop conditions. Identify trends, anomalies, and problems that warrant investigation.     |
| **Service Change Pre-Check**    | Compare existing and proposed service, evaluate demographic and geographic impacts, assess operational feasibility, and review proposed stop and facility improvements. |
| **Service Change Post-Check**   | Determine whether changes were implemented as planned, assess operational performance, and evaluate their effects on ridership, reliability, and other outcomes.        |

The existing planning batch runner already brings together scheduled service, operations, ridership, data quality, facilities, and geographic analyses. Work to [integrate the three workflows](https://github.com/fraction-owl/transit_planning_with_python/issues/450) is underway. All three workflows are intended to share agency settings, data definitions, and business rules, such as on-time performance thresholds, stop spacing standards, service coverage distances, and route classifications.

## From reactive to proactive transit planning

A rider complaint can tell you where to investigate. A monthly review can also uncover problems on routes where no one has reported a delay. For example, a route can still meet its on-time performance (OTP) target while riders experience increasingly unreliable service.

| What to check | Planning question | Example |
| --- | --- | --- |
| Standards | Where does service fall short? | Weekday OTP is 79% against an 85% target. |
| Trends | Where is service getting worse? | Weekday OTP falls from 94% to 86% over six months, still above the 85% target. |
| Anomalies | What changed unexpectedly? | Median evening running time between two stops jumps 50% in one month. |

### Where to start after a run

Open `run_summary.csv` in the newest [planning runner](PLANNING_RUNNER.md) output folder to see which reports ran and which had warnings. If you ran the operations reports with TIDES data, you can investigate reliability in three steps.

1. Check `tides_qaqc/analysis_readiness.csv` for gaps in the route's observations.
2. Open `otp/otp_target.csv` to compare OTP with the agency target by route and day type. Check how many timepoint visits were evaluated.
3. For a route that warrants investigation, use the trip and segment reports under `otp/` to see whether delays start at the terminal or build up between stops.

The runner produces these reports today. Planned work includes [automated monthly flags for trends and unusual changes](https://github.com/fraction-owl/transit_planning_with_python/issues/259) and [a findings summary that links each flag to the supporting reports](https://github.com/fraction-owl/transit_planning_with_python/issues/436).

To investigate a late start on a specific vehicle block, run the [turnaround audit](scripts/operations_tools/block_turnarounds_from_tides.py) separately. Include all routes on the block and use the GTFS feed in effect on the service dates.

```sh
python scripts/operations_tools/block_turnarounds_from_tides.py --gtfs feed.zip --block-id 0123 --trips-performed trips_performed.parquet --stop-visits stop_visits.parquet --late-min 6 --output-dir results
```

In `block_turnarounds.csv`, filter to `source=GTFS` and `status=matched` for verified connections. Among rows with `arrival_on_time=True`, `flagged=True` identifies a late departure by the same vehicle. Early terminal arrivals count as on time. Compare `trip_flagged` to see whether trip end and start times tell the same story. Rows marked `TIDES_only` fall outside the feed dates and may omit intervening trips. Elapsed time alone cannot explain a delay.

For a [service change pre-check](PLANNING_RUNNER.md#service-change-pre-check), compare two complete GTFS feeds with `run_pre_service_change.py`. Start with the stop and route review. Add a buffer distance for a coverage map and [route alignment shapefiles](PLANNING_RUNNER.md#route-alignments-and-agency-shapefiles). Add [an agency profile](PLANNING_RUNNER.md#optional-agency-rules-and-operating-checks) for daily peak vehicle requirements, scheduled hours and layover checks. Supply [Census inputs](PLANNING_RUNNER.md#systemwide-demographics-and-title-vi) to compare systemwide demographics and flag affected minority routes and minority-area stops.

For a [ridership post-check](PLANNING_RUNNER.md#service-change-post-check), use `run_post_service_change.py` with stop inventories and comparable ridership workbooks in chronological order. It reports stop and route-stop changes across each consecutive pair and over the full span.

## Open data standards and portability

The project's analytical tools are built around common, documented data structures wherever possible.

| Standard  | Role                                                                        |
| --------- | --------------------------------------------------------------------------- |
| **GTFS**  | Routes, stops, trips, schedules, calendars, and service patterns            |
| **TODS**  | Scheduled operating movements, including pull-outs, pull-ins, and deadheads |
| **TIDES** | Observed vehicle operations, stop events, and ridership                     |
| **GBFS**  | Shared mobility and bikeshare data                                          |

The repository also supports an **experimental stop-amenities extension to GTFS** through the proposed `stop_amenities.txt` format, for documenting facilities such as shelters, seating, lighting, and waste containers. This [proposal](https://github.com/MobilityData/gtfs/issues/608) is still under discussion and is **not part of the official GTFS Schedule specification**; separate agency stop-inventory files remain supported.

Census datasets, GIS layers, NTD reports, stop inventories, and other agency data supplement these standards. Vendor-specific exports can be converted into standardized formats before analysis. This helps separate the analytical methods from the software an individual transit agency uses.

**Not every dataset is required.** GTFS alone supports numerous analyses. Additional operational, ridership, geographic, and facilities data enable more comprehensive assessments. Missing information should limit only the analyses that depend on it, with those limitations clearly identified. The goal is to provide an adaptable analytical foundation that agencies can use regardless of their scheduling, AVL, APC, or GIS vendors.

## Getting started

There are two ways to use the repository:

- **Planning batch runner:** Run multiple coordinated analyses using shared settings and data inputs. Best for recurring system monitoring or a broader planning assessment.

- **Standalone scripts:** Run one analysis to answer a specific question or automate a specific task, such as identifying stop-spacing problems, exporting schedules, joining Census TIGER shapefiles and table demographic data, calculating revenue hours, or analyzing ridership trends.

Both approaches support interactive use in Jupyter notebooks. A command-line interface is available but is not required.

### 1. Download the repository

On the [GitHub repository page](https://github.com/fraction-owl/transit_planning_with_python), select **Code → Download ZIP**, then extract the ZIP file to a folder on your computer. We recommend downloading the entire repository, even if you intend to use only one tool. The planning batch runner calls other scripts in the repository, and some analyses use supporting configuration files and data. The download includes example settings, fictional sample datasets, documentation, and the analysis scripts.

### 2. Configure the planning batch runner

For a first run with your own agency's data:

1. Make a copy of `planning_settings_example` and name it `planning_settings`.

2. Open `planning_settings/input_paths.txt` and enter the file/folder paths to your available datasets, beginning with your GTFS feed. Optional inputs may remain blank.

3. Review `agency_settings.txt`, `service_standards.txt`, and `run_settings.txt` for your agency's standards and business rules and the reports you want to run.

4. Save the settings files.

These are ordinary text files. You do not need to edit the analytical code to change most runner settings.

### 3. Run the analyses in Jupyter

The batch runner can be executed from a Jupyter notebook without using a command prompt.

Open `run_planning_tools.py` in a text editor, copy its entire contents, and paste them into one Jupyter notebook cell.

Near the beginning of the pasted script, set `PROJECT_FOLDER` to the extracted repository folder on your computer:

```python
PROJECT_FOLDER = r"C:\TransitPlanning\transit_planning_with_python"
```

Run the cell.

The runner reads your settings, checks the available data, runs the applicable analyses, and writes results to a new folder under `planning_runs/`.

The notebook displays a summary of completed, skipped, blocked, or failed analyses. Review the warnings and detailed reports before drawing conclusions.

See [Planning Runner](PLANNING_RUNNER.md) for detailed configuration instructions and troubleshooting.

### 4. Run an individual script instead

You do not need to use the batch runner for every question. Browse the `scripts/` folder, select the tool relevant to your task, and read its opening documentation to understand the required inputs and expected outputs. Most scripts have a clearly marked `CONFIGURATION` section near the top. Edit the file paths, thresholds, and other settings for your analysis. You can then copy the script into a Jupyter notebook cell and execute it. Scripts with command-line options can also be run directly. Some tools require additional Python packages or supporting datasets. Keeping the complete repository on your computer makes these easier to manage.

See [Getting Started](GETTING_STARTED.md) for setting up Python, Jupyter, and required libraries, including guidance for ArcGIS Pro users.

#### Import a completed bus stop checklist

Use [import_stop_checklist.py](scripts/field_tools/import_stop_checklist.py) to prepare a draft `stop_amenities.txt` for staff review. Enter observations directly in Excel or transcribe paper forms into the first worksheet. Use this column order, with `stop_id` or `stop_code` stored as text and one column per surveyed amenity.

| stop_code | stop_name | X | Y | shelter | seating | waste-containers | lighting | checked | notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0042 | Main St & 3rd Ave | -77.0365 | 38.8977 | Y | N | | nearby | X | Bench removed |

Mark each visit with an `X` in `checked`. The importer skips unchecked rows, including prefilled marks. Enter `Y` for present, **`N` for confirmed absence or removal**, `nearby` for nearby, or `unknown` to record uncertainty. A blank keeps the existing record or leaves it out if none exists. Clearing a prefilled `Y` flags it for review.

```bash
python scripts/field_tools/import_stop_checklist.py --gtfs-path feed.zip --checklist visits.xlsx --output-dir candidate
```

Use the same GTFS folder or ZIP and inventory that supplied the prefilled marks. Pass `--inventory path/to/stop_amenities.txt` for a separate draft inventory. A first survey can start without one. Check `candidate/review.csv` for worksheet rows, notes, changes and unresolved observations. Correct the workbook and rerun before publishing `candidate/stop_amenities.txt`. The source feed stays untouched.

### Optional: Command-line use

For users comfortable with a terminal, the planning runner can also be started directly.

Try the fictional sample agency:

```bash
python run_planning_tools.py --sample
```

Initialize and validate settings for your own agency:

```bash
python run_planning_tools.py --init
python run_planning_tools.py --validate-only
python run_planning_tools.py
```

The repository supports both notebook-based and command-line workflows. Neither is required for every tool.

## 🤝 Contributing

Contributions are welcome - bug reports, new scripts, or improvements to existing ones. Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request; it covers branch naming, commit message conventions, testing requirements, and code style expectations.

## 📄 License

This repository is licensed under the [GNU General Public License v3.0](https://choosealicense.com/licenses/gpl-3.0/).
You are free to use, modify, and distribute the tools within this repository, as long as you adhere to the license terms.

We hope these tools speed up and simplify your transit planning workflows! If you encounter issues or have questions, feel free to open an issue or contact us. 🚍
