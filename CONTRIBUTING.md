# Contributing to This Repository

This project is built for transit planners, transit analysts, and civic technologists who want readable,
self-contained Python scripts for transportation planning. We value clarity, consistency, and user-friendliness
in our scripts to make them usable by a wider audience. Please follow these principles when contributing:

## 👥 How to Contribute

Participation is welcome from anyone, whether you’re new to Python, an experienced GitHub user, or a seasoned developer:
- **Beginners:**  
  - Feel free to copy, modify, and use scripts without any expectation of interaction.
- **Intermediate Users:**  
  - Create a GitHub Issue to report bugs, request new features, or ask questions.
  - Clearly describe your issue, including error messages, expected vs. actual results, and steps to reproduce the issue.
- **Advanced Users:**  
  - Submit Pull Requests (PRs) with proposed improvements or fixes.
  - Follow the instructions below to ensure your PRs meet project standards.

## 🧱 Code Structure

- Scripts **must be modular**, with a clearly defined `main()` function.
  - `main()` returns an `int` process exit code, and the module guard is
    `if __name__ == "__main__": raise SystemExit(main())`. Convention: `0` = success, `1` = runtime
    failure, `2` = configuration error (e.g. placeholder paths still unset). Returning the code —
    rather than calling `sys.exit()` inside `main()` — keeps `main()` traceback-free when called
    from a notebook cell, while shell callers, cron jobs, and Makefiles still see failures.
    Enforced in two places: `dev_tools/check_style.py` (`exit_code_contract` check) grades the
    shape — the `-> int` annotation, no bare `return`, a guard that propagates the value — and
    `tests/test_exit_code_contract.py` runs every script's `main()` against its shipped
    placeholder CONFIGURATION and asserts it returns `2`. Scripts that do not yet comply are
    listed in that test's `KNOWN_VIOLATIONS`; the list is strict-xfailed, so fixing one fails
    the suite until its entry is removed.
- Include a clear **configuration section at the top** of each script, headed by a banner
  comment spelling out `CONFIGURATION` in full caps (`# CONFIGURATION`). Rule characters and a
  trailing note are fine — `# ==== CONFIGURATION ====` and `# CONFIGURATION -- notes` both
  count — but not `# CONFIG` or `# Config`: the abbreviation is reserved for the
  `# === BEGIN CONFIG ===` / `# === END CONFIG ===` markers inside the section, which
  `extract_config_block` matches literally.
  - Inline variables are the **primary** interface: notebook users edit constants and never see a flag.
  - New scripts should *additionally* mirror those constants with `argparse` flags whose defaults
    **are** the constants, via a `build_arg_parser()` that sets
    `formatter_class=argparse.ArgumentDefaultsHelpFormatter` (so `--help` shows every default).
    Parse strictly with `parser.parse_args(notebook_safe_argv(argv))`, copying `notebook_safe_argv`
    from `utils/cli_helpers.py` — it keeps a notebook kernel's injected argv from aborting the
    script while letting shell typos fail loudly. See `scripts/operations_tools/otp_by_route.py`
    for the reference shape.
- Use intuitive success messages (`logging`) at the end of script execution.
- Scripts that write an output file **must** also write a `_runlog.txt` sidecar next to that file. The sidecar captures the CONFIGURATION block verbatim (bounded by `# === BEGIN CONFIG ===` / `# === END CONFIG ===` markers) plus a timestamp and source-script path. This creates a drift-proof record that lets anyone reconstruct exactly what settings produced a given output. See `scripts/ridership_tools/data_request_by_stop_processor.py` for the reference implementation (`extract_config_block` / `write_run_log`).
  - The sidecar should also work as an input: scripts should accept their settings either from the CONFIGURATION block or from a `.txt` file in the sidecar's format, so a previous run's `_runlog.txt` can be passed back in to repeat that run without re-editing the script. No script follows this pattern yet and there is no canonical helper; see issue #224. The closest is `scripts/ridership_tools/ntd_monthly_summary.py`, which can repeat a run from its own `_runlog.txt` via `--config`, but keeps all its settings in a separate INI-style `.txt` file rather than in the CONFIGURATION block.
- Do **not import** functions from the shared `utils/` directory at runtime.
  - Instead, **copy the relevant helper functions** into your script.
  - This keeps each script self-contained and easier for beginners to understand, run, and modify.
- The `utils/` directory holds the **canonical version** of shared functions. Any differences between a script’s local copy and the canonical version will be flagged in CI.

## 🗂️ Data Standards

For scheduled service and observed operations/ridership, analysis scripts should use standard data models wherever available. Vendor-specific AVL and APC handling belongs in converters.

| Data category | Preferred standard |
|---|---|
| Scheduled service | GTFS |
| Observed operations and ridership | TIDES |
| Scheduled operational movements | TODS |
| Operational data storage | Parquet or CSV |
| AVL/APC vendor exports | Conversion tools only |

- **AVL and APC exports go through a converter.** A script that reads an AVL or APC export (CLEVER, for example) is a converter: it goes in `scripts/conversion_tools/` and writes TIDES (see File Organization). Analysis scripts read the TIDES tables, not the export.
- **The runner converts, checks, then analyzes.** When the selected jobs need raw exports converted, `run_planning_tools.py` runs the converter first, then TIDES QA/QC (`tides_qaqc`), then the analysis. It does this for CLEVER today.
- **One OTP calculation.** `otp_runtime_from_tides.py` is the reference for on-time performance. Other scripts that score OTP should give the same result for the same TIDES input.
- **Keep the vendor input until the TIDES path matches it.** When an analysis script moves from a vendor export to TIDES, keep the vendor input working until a test shows that the TIDES path produces the same outputs, for example by converting a sample export and comparing the two runs. Then retire the vendor input and remove vendor terms such as `_from_avl` from the script's name.
- For new timepoint analyses use `otp_runtime_from_tides.py` with monthly reports at the `route_stop` level. `otp_by_timepoint_from_avl.py` is deprecated. Retain its historical summary input and legacy outputs until migration is verified. Vendor totals cannot reconstruct TIDES event records.
- Keep vendor compatibility paths separate during migration. `runtime_workflow.py` supports prepared CLEVER reports. Stage 1 uses GTFS. `trip_runtime_diagnostics_from_avl.py` supports TIDES `trips_performed` alongside vendor trip CSVs. Use the TIDES input for new work.

### Handling agency exports

- **Document the input before adding a workaround.** Say what one row represents, which columns
  and units are required, what makes a row unique, which identifiers to use, and how to prepare a
  clean example. For monthly NTD inputs, use one workbook per month with one detail sheet, column
  names in row 1, and no subtotals, footers or repeated data.
- **Normalize formatting only when the meaning is clear.** Preserve source identifiers as text.
  Use documented aliases or explicit mappings. Keep vendor-specific parsing in converters.
  Preserve the actual detail of aggregate reports. Never invent individual events from averages.
- **Report ambiguity before it affects a result.** If several files, worksheets or column mappings
  could supply the same records, stop the affected analysis and explain how to select a single
  authoritative input. Do not guess a direction, replace an unknown count with zero, or sum
  duplicate rows unless the documented input rules establish that the rows are additive.
- **Make problems easy to correct.** Identify the file, sheet, row or record key, field, and
  corrective action where available. Record any exclusions and their effects on coverage.
  Mark affected measures as incomplete or unavailable. Keep independent checks running.
- **Test the boundary.** Use synthetic examples for a valid export, a harmless format variation
  and an ambiguous or invalid export. Verify the resulting totals and the diagnostic message.

## ⚙️ Runtime Behavior

- **Never modify input data, in any way.** Don't edit, overwrite, delete, move or rename a file the script reads, or change its attributes (such as a read-only flag). Don't add fields, rows or a spatial index to an input shapefile or feature class: do that work on a copy (`in_memory`, a scratch GDB, a DataFrame). Logs are exempt: a script may write or overwrite a log, including a `_runlog.txt` passed back in as settings. When an input needs fixing, the script may tell the user what to fix: log the problem and exit, or, when `stdin_is_interactive()` (copied from `utils/cli_helpers.py`) is true, prompt for a correction and apply it to the copy only. See `PROMPT_FOR_FIXES` in `scripts/ridership_tools/ntd_monthly_trends_export.py`.
- Prefer the `logging` module over `print()` for all success messages, diagnostics, or warnings.
- Implement **graceful, actionable error handling** — no cryptic tracebacks.
- Use placeholder filenames that are clean, minimal, and safe to run (e.g., r"Path\\To\\Output_Folder", "input_data.csv").
- **Read or write a preferred format.** The preferred data formats are GTFS, GBFS, TIDES, TODS, CSV, and shapefiles, and each script should read or write at least one of them. Other formats — vendor exports, GeoJSON, GeoPackage, Excel, and so on — can be used alongside them, e.g. to read an agency's ridecheck export or to write a GeoJSON copy next to a shapefile. AVL and APC exports are the exception: only converters read them (see Data Standards).
- **Accept inputs zipped or unzipped.** Scripts that read a GTFS feed should accept either the unzipped feed folder or the `.zip` as published, including a zip whose files sit inside one wrapper folder; copy `load_gtfs_data` from `utils/gtfs_helpers.py` to get this, or `open_gtfs_file` when a script reads a file with its own options (`usecols`, `keep_default_na=False`, the `csv` module). This includes `_arcpy` scripts: both helpers open the zip with Python's own `zipfile` module, which ArcGIS Pro's Python includes, so no ArcPy tool ever sees the zip. GeoPandas scripts that read a shapefile should accept either the `.shp` or a `.zip` containing it; copy `load_shapefile` from `utils/shapefile_helpers.py` rather than passing the path straight to `gpd.read_file`, which opens a simple zipped shapefile on its own but fails when the shapefile sits in a subfolder of the zip and loads only the first one when the zip holds several. The shapefile rule does not cover `_arcpy` scripts: they pass ArcPy tools a path to a `.shp` on disk and do not read zipped shapefiles, so unzip the shapefile and point the script at the `.shp`. Some existing scripts still accept only a folder or a `.shp`.
- **Output paths are a directory constant plus separate filename constant(s).** Define `OUTPUT_DIR` (a folder) in the CONFIGURATION block, then join it with a separate `*_FILENAME`/`*_NAME` constant (e.g., `OUTPUT_DIR / OUTPUT_FILENAME`) to build each output path. This confines the only hand-edited, backslash-prone value to the directory, and lets users redirect every output by changing one line. If a script writes a dynamically-named or per-loop set of outputs (one file per route, service_id, etc.), define `OUTPUT_DIR` only for those files — see `gtfs_schedule_exporter.py`, which also names its fixed outputs with `*_FILENAME` constants. For a fixed set of named outputs, see `route_transfer_calculator.py` (`OUTPUT_DIR` + `SUMMARY_FILENAME`/`DETAIL_FILENAME`).
- **Path settings say what they point to.** In the CONFIGURATION block, name folder settings `*_DIR` or `*_FOLDER`, and single-file settings `*_PATH`, `*_FILE`, or a format ending such as `*_CSV` or `*_SHP`. A setting that deliberately accepts more than one kind (a GTFS feed as a folder or `.zip`; a shapefile as `.shp` or `.zip`; a folder or a single file) uses `*_PATH`, and its comment names the kinds accepted. Output paths follow the directory-plus-filename rule above. Some existing settings don't follow this yet; see issue #230.
- **Run logs are required.** Any script that produces an output file must write a matching `_runlog.txt` sidecar (same directory, same stem). A `REQUIRE_RUN_LOG: bool = True` config variable controls enforcement: when `True` (the default), a failed log write aborts the script so analysts are never left with an untraced output. Set it to `False` only when writing to a genuinely read-only location.
- Default to:
  - **Washington, DC CRS** unless otherwise noted (chosen because DC is the U.S. capital).
  - **Imperial units** (feet/miles) as the default output. Convert distances through the canonical `convert_distance` helper (`utils/distance_helpers.py`), which takes an explicit `output_unit` flag (`"miles"` or `"km"`) rather than hardcoding miles; scripts' `INPUT_DISTANCE_UNIT` settings accept `"feet"`, `"meters"`, or `"km"`.

## 🧪 Testing & Review

- All commits and **Pull Request titles** must use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) for clear project history.

**PR title format:** `<type>(<optional-scope>): <description>`
- Allowed types: `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, `test`
- Scope (optional): lowercase letters, digits, and hyphens only
- Description: starts with a lowercase letter

Example: `feat(gtfs): add stop spacing validator`
- All pull requests are automatically tested for:
  - Style and formatting using `ruff`.
  - Static typing using [`ty`](https://github.com/astral-sh/ty).
  - Unit tests (where present) using `pytest`.
- You do not need to run linters or type checkers manually, but you **must fix** any issues flagged by the CI pipeline before requesting a review.

**Manual testing policy (scripts):**  
New or modified scripts under `scripts/` **must be manually tested** before opening a PR. See the checklist below.

**Manual test checklist (scripts):**
- [ ] Script runs end-to-end with appropriate logging output.
- [ ] Configuration section at the top is clear and minimal; defaults produce a safe no-op or sample run.
- [ ] Input/output paths are valid; exported files are created with expected names and sizes.
- [ ] Input files are unchanged after the run (same size and modified time; no new fields on input shapefiles or feature classes).
- [ ] A `_runlog.txt` sidecar is created alongside the output file and contains the correct configuration block, timestamp, and source path.
- [ ] Error messages are actionable (no cryptic tracebacks for expected user mistakes).
- [ ] Runtime is reasonable on a small sample dataset; no hidden network or large temporary files.

---

### 🧩 Unit Tests for Helper Functions

If you add or significantly modify a function in the `utils/` directory:

- Write a **unit test** that exercises its normal behavior and at least one error condition.
- Save new tests under `tests/` following the naming pattern `test_<module>.py`.
- Save fixture files in the `tests/fixtures/` subfolder for their data: `gtfs/`, `tods/`, `tides/`, `ntd/`, `census/`, `other_federal/` (other federal data, such as NCES school, EIA, FRED and NOAA samples), `local_gis/` (local GIS layers, such as roads, stop clusters and `points_of_interest/`), `avl_apc_exports/` (vendor AVL and APC exports) or `planning_settings/` (files in the format of `planning_settings_example/`).
- Use small, synthetic input data—do **not** rely on external files or network access.
- Tests should run quickly (<1 s each) and be deterministic.
- These tests protect against silent failures caused by future changes to dependencies (e.g., pandas, geopandas).
- A pull request adding or modifying utils **without** a corresponding test may be asked to add one before review.

## 🧼 Code Style

This project uses `ruff` to enforce formatting, linting, and docstring style, and `ty` for static type checking.

Many common issues are auto-corrected by Ruff on PRs.

- The following are enforced in CI:
  - PEP 8 layout, formatting, and common bug detection (via `pycodestyle`, `pyflakes`, and `flake8-bugbear`)
  - The enforced line length is **100 characters**
  - Google-style docstrings (Note: `tests/` are exempt from docstring requirements)
  - Consistent import ordering (`isort`-compatible)
  - Type annotations and type-checking imports, with some leniency for `Any` (`ANN401` is ignored)
  - Pandas best practices (`pandas-vet`)
  - **Python version floors** (via `dev_tools/audit_python_floor.py`): scripts that can run inside
    ArcGIS Pro's bundled Python — the `*_arcpy` variants plus any script that doesn't import the
    open-source geospatial stack (geopandas, shapely, rapidfuzz, …) — must stay **Python 3.9**
    compatible: no 3.10+ syntax (e.g. `match`), and no `X | Y` union annotations in function
    signatures or module/class-level variables unless the file has
    `from __future__ import annotations`. Scripts importing the open-source stack follow the
    repo-wide **3.12** baseline. The tier is determined by a script's imports, not its filename.
        
**Note:** Ruff auto-fixes for unused imports (`F401`), docstring styling (`D`), and import sorting (`I`) are pushed
back to your PR branch automatically by the GitHub Actions workflow. While `ty` is configured to simply warn for
many type mismatches, it *will* block/error on unresolved imports, unresolved references, and redundant casts.

**Running ruff locally (optional but recommended):** install dev dependencies and enable the pre-commit hook to
catch ruff issues before pushing, instead of waiting for a CI round-trip:

```bash
pip install -r requirements-dev.txt
pre-commit install
```

After this, `ruff check` and `ruff format` run automatically on every `git commit`. The hooks are defined in
`.pre-commit-config.yaml` at the repository root, pinned to the same ruff version CI uses (see
`requirements-dev.txt`); the ruff rules they enforce come from `pyproject.toml`.

### 📝 Module docstrings

A script's module docstring doubles as its README — for many users it is the only documentation
they will read. Ruff enforces that a docstring exists and that it starts with a one-line summary;
the structure below is house convention, audited by `dev_tools/check_style.py`
(`docstring_sections` check):

```python
"""One-sentence imperative summary of what the script does.

One to three short paragraphs: what the script computes, the key method
decisions, and where it sits relative to neighboring scripts (if relevant).

Inputs
------
- The files or tables the script reads, and which script or source produces
  each one.

Outputs
-------
- The files the script writes (names plus one-line contents).
- A run-log sidecar capturing the verbatim CONFIGURATION block.

Typical usage
-------------
Update the paths in the CONFIGURATION section (or pass the matching CLI
flags) and run from a shell, ArcGIS Pro's Python window, or a Jupyter
notebook.
"""
```

Guidelines:

- **Use these exact section names** — `Inputs`, `Outputs`, `Typical usage`. The style audit flags
  the variants that have crept in over time (`Output`, `Typical use`, `Usage`, `RUNNING IT`,
  `WHAT IT PRODUCES`, `Primary outputs include`, …). Either header format is accepted: an
  underlined header as shown above, or a Google-style `Outputs:` line with an indented body.
- `Outputs` (for any script that writes files) and `Typical usage` are expected for every script
  under `scripts/`; `Inputs` is strongly encouraged.
- Optional sections, when they earn their keep: `Notes`, `Assumptions`, `Limitations`, `Method`,
  `Workflow` (numbered processing steps), `Requires` (software prerequisites, e.g. ArcGIS Pro),
  and `Helpful links` (where to download the input data).
- `See Also` (optional) lists the other scripts in the same pipeline: those that produce this
  script's inputs or use its outputs. Put one script per line, named by filename with the `.py`
  extension. Unlike the sections above, write it in the Google colon form and spell it
  `See Also`: Ruff treats it as a standard docstring section and requires that capitalization and
  the colon, so the underlined form doesn't pass.

  ```python
  See Also:
      - ``otp_runtime_from_tides.py``
      - ``otp_by_route.py``
  ```

  `dev_tools/check_style.py` (`docstring_script_refs` check) flags any `.py` filename in a module
  docstring, in this section or elsewhere, that matches no file in the repository, such as a name
  left behind by a rename.
- **Length:** most script docstrings land between 15 and 45 lines. Helper modules in `utils/`
  need only a couple of lines — their function docstrings carry the detail. If a module docstring
  grows past ~50 lines, keep what an analyst needs to *run and trust* the tool (inputs, outputs,
  method, limitations) and move extended design rationale elsewhere. `dev_tools/check_style.py`
  (`docstring_length` check) warns when a module docstring runs past 59 lines.

## 📁 File Organization

- Add new scripts to the appropriate subfolder within `scripts/`, based on function (e.g., `ridership_tools/`, `gtfs_exports/`).
  - Scripts that convert a vendor export into an open standard (GTFS, GBFS, TIDES, TODS) go in `conversion_tools/`. A converter maps the vendor's columns onto the standard's schema and keeps the source's row grain. A script that rolls standard data up to a coarser grain (by month, time period, route, and so on) is analysis, so it goes in the folder for its task, e.g. `ridership_from_tides.py` in `ridership_tools/`.
- If you create a helper that’s reused across multiple scripts:
  - Add the canonical version to the appropriate file under `utils/`.
  - Then copy that helper into any script that uses it.
- Do **not** import functions from one script into another or from `utils/` at runtime.

### Requirements files

The repository uses three requirements files:

| File | Purpose |
|---|---|
| `requirements.txt` | Open-source / non-ArcGIS runtime stack (geopandas, rapidfuzz, etc.). **This is the pip install target for running the scripts.** |
| `requirements-dev.txt` | Dev and CI tooling (pytest, ruff, ty, pre-commit, typing stubs). Install alongside `requirements.txt` when contributing: `pip install -r requirements.txt -r requirements-dev.txt`. CI installs both. |
| `requirements-arcpro.txt` | Reference only — documents packages already present in the ArcGIS Pro Python environment. Nothing here needs to be pip-installed. |

If you add a new runtime dependency, add it to `requirements.txt`; if it's a test/lint/type-checking tool, add it to `requirements-dev.txt`. If you're noting that something is available in the ArcGIS Pro environment, add it to `requirements-arcpro.txt` as a comment or entry with a note.

## 🌳 GitHub Contribution Workflow

Follow these instructions when contributing code via GitHub:

1. **Fork the repository.**
   - Click the "Fork" button on GitHub to create your own copy.
2. **Clone the repository locally.**
   ```bash
   git clone https://github.com/<YOUR-USERNAME>/<REPO-NAME>.git
   cd <REPO-NAME>
   ```
3. **Create a feature branch.**
   ```bash
   git checkout -b feature/your-descriptive-feature-name
   ```
4. **Make your changes.**
   - Keep commits small and clearly described with [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).
5. **Push your branch to your fork.**
   ```bash
   git push -u origin feature/your-descriptive-feature-name
   ```
6. **Open a Pull Request.**
   - Title your Pull Request using [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).
   - Clearly describe your changes, referencing any related issues.
7. **Respond to feedback.**
   - Update your PR with suggested changes until your contribution is approved.

---

For further details, contact the repository maintainer.
