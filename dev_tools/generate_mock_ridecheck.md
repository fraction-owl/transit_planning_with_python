# Synthetic Ridecheck exports

Use [generate_mock_ridecheck.py](generate_mock_ridecheck.py) locally to make a ZIP of test workbooks. The script needs only table headers. A one-line CSV for each report is enough. It runs independently of GTFS, TIDES and the monthly runner.

## Quick start

Use Python 3.12 with Faker and openpyxl. From the repository root, put one example per report in a separate folder and run the following commands.

```powershell
python -m pip install Faker openpyxl
python dev_tools/generate_mock_ridecheck.py --input "C:\Ridecheck\Templates" --day-type all --output "C:\Testing\mock_01.zip"
```

Four signup templates produce 16 new workbooks under signup_01, grouped by weekday, Saturday, Sunday and holiday. A single file works too. To generate a second signup with the same route and stop identifiers and different counts, use the same seed and dimensions with `--signup 2` and a fresh ZIP name.

For Jupyter, import the module from the repository root. The script can also run on its own with the constants in CONFIGURATION.

```python
from dev_tools import generate_mock_ridecheck as ridecheck

inputs = ["--input", r"C:\Ridecheck\Templates", "--output", r"C:\Testing\mock_02.zip"]
size = ["--routes", "5", "--trips", "24", "--stops", "16", "--seats", "39"]
ridecheck.main([*inputs, *size, "--signup", "2", "--day-type", "all"])
```

## Template selection

Use XLSX with one visible detail sheet or comma-separated UTF-8 CSV. Headers default to row 1. Set `--header-row 3` for two title rows. A folder search includes subfolders. Keep unrelated tables outside that folder.

| Report | Fields used for detection |
| --- | --- |
| Statistics by Route and Trip | TRIP_START_TIME and MAX_LOAD |
| Ridership by Route and Trip | TRIP_START_TIME and PASSENGERS_ON |
| Ridership by Route and Stop | STOP_ID, BOARD_ALL and ALIGHT_ALL |
| Stop Usage by Stop ID | STOP_ID, XBOARDINGS and XALIGHTINGS |
| NTD Ridership by Route | SERVICE_PERIOD and MTH_BOARD |

When a trip export has both MAX_LOAD and PASSENGERS_ON, put `ridership` in its filename to select the ridership report. Otherwise the tool selects statistics. Include the full headers expected by the reader you plan to test. The tool preserves omissions so missing-column checks can still be tested.

- With distinct files for each day type, omit `--day-type all`. Auto mode reads day labels from the filename and subfolders below the input directory. Unlabeled tables go under `unspecified`. You can set one day explicitly, for example `--day-type holiday`. Supply one signup at a time. Repeated reports for the same day type stop the batch.
- Each NTD template produces one independent workbook under `monthly` in sorted input order, starting in synthetic January 2026. Up to 12 are supported. ASCH_TRIPS and ACTUAL_TRIPS are daily values in these test tables. NTD totals are generated independently from signup averages.
- `--routes`, `--trips` per route and `--stops` per route control size. The same Faker version, seed and settings reproduce the cell values. Workbook timestamps can differ.

## Before sharing

Open the new ZIP and check its contents. Share only that ZIP if its schema is suitable for release. Keep the source folder and local console log private. The console includes local filenames.

The workbooks use a fixed set of supported field names in input order. Names are capitalized and spaces and hyphens become underscores. Unsupported columns become blank numbered EXTRA fields. Source rows, original file and sheet names, hidden worksheets, links, formulas, document properties and comments are excluded. The ZIP reveals the selected report types, recognized columns, column positions and day labels.

The four signup tables use a shared fictional set of trips. Boardings and alightings reconcile across trip and stop reports. Counts represent simulated daily averages. No source record counts, missing-value patterns, unusual cells or real demand distributions are modeled. To reproduce a specific exception, introduce a fictional example in a copy of the generated workbook. The fictional identifiers have no link to a live feed.
