"""Run the road-closure test pipeline from the unamended scripts folder.

This runner loads each pipeline script from SCRIPTS_DIR by file path, replaces
its CONFIGURATION values in memory, and calls its ``main()``. The script files
are never edited, so the copies in SCRIPTS_DIR remain the single source of each
step's logic.

Steps, in order (each can be switched off in CONFIGURATION):

1. ``convert_to_tides_trips_performed.py`` - CLEVER Event Runtime Analysis
   export -> ``trips_performed.csv`` in TIDES_OUTPUT_DIR.
2. ``convert_to_tides_stop_visits.py`` - CLEVER Stop Visit Events export (a
   file or a folder of them) -> ``stop_visits.csv`` in TIDES_OUTPUT_DIR.
3. ``detour_road_closure_screening.py`` - GTFS + closure layer -> detour
   screening outputs in DETOUR_OUTPUT_DIR, one subfolder per service date.

Both TIDES converters receive the same TRIP_ID_MODE so their outputs join.

How overrides work
------------------
Each script reads its settings from module-level constants when its functions
run, so setting an attribute on the loaded module before ``main()`` changes
what that run uses. Two consequences:

* Constants a script derives from others at import time are not recomputed.
  The runner therefore sets each TIDES script's OUTPUT_CSV itself, and refuses
  COLUMN_MAP overrides (the TIDES scripts build REQ_COLS/OPT_COLS from
  COLUMN_MAP at import time).
* ``convert_to_tides_stop_visits.py`` copies its own CONFIGURATION block into
  ``stop_visits_runlog.txt`` verbatim. That block shows the placeholder paths
  saved in the file, not the values this runner applied, so the runner appends
  the applied values to that log after the step succeeds.

The detour script reads GTFS only from a .zip. When GTFS_PATH is a folder, the
runner zips its top-level .txt files into a temporary archive for the run.

Outputs
-------
- Each step's own outputs (see each script's docstring).
- ``run_road_closure_pipeline_<timestamp>.log`` in RUN_LOG_DIR: the runner's
  CONFIGURATION verbatim, the path and SHA-256 of each script it ran, every
  override applied, and all log messages from every step.

Exit codes: 0 success, 1 a step failed or an input is missing, 2 a required
CONFIGURATION path is still a placeholder.

Typical usage
-------------
Update the paths in the CONFIGURATION section and run from a shell, ArcGIS
Pro's Python window, or a Jupyter notebook.

Notebook runs return an ``exit_code`` value without raising SystemExit. Console
logging is configured afresh for each run and the previous handlers are restored
afterward. Configure input paths here; converter defaults are overridden.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import sys
import tempfile
import traceback
import zipfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from types import ModuleType
from typing import Iterator

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Shared project folder. Paths below are built from it; replace any of them
# with a full path if a file lives elsewhere.
PROJECT_DIR: Path = Path(r"Path\To\Project_Folder")

# Folder holding the unamended pipeline scripts, and each script's file name.
SCRIPTS_DIR: Path = PROJECT_DIR / "scripts"
TRIPS_PERFORMED_SCRIPT: str = "convert_to_tides_trips_performed.py"
STOP_VISITS_SCRIPT: str = "convert_to_tides_stop_visits.py"
DETOUR_SCRIPT: str = "detour_road_closure_screening.py"

# Steps to run. False skips a step.
RUN_TRIPS_PERFORMED: bool = True
RUN_STOP_VISITS: bool = True
RUN_DETOUR_SCREENING: bool = True

# True = stop at the first failed step; False = log the failure and continue.
STOP_ON_ERROR: bool = True

# --- Steps 1-2: TIDES conversion ---
EVENT_RUNTIME_CSV: Path = Path(r"Path\To\Event Runtime Analysis.csv")
# A single Stop Visit Events CSV, or a folder of them.
STOP_VISIT_EVENTS_PATH: Path = Path(r"Path\To\Stop Visit Events.csv")
TIDES_OUTPUT_DIR: Path = PROJECT_DIR / "tides_461"
# Applied to both converters so trips_performed and stop_visits join.
TRIP_ID_MODE: str = "token"  # "token" | "hashed"

# --- Step 3: detour screening ---
# A GTFS .zip, or a folder of GTFS .txt files.
GTFS_PATH: Path = Path(r"Path\To\gtfs.zip")
CLOSURES_PATH: Path = PROJECT_DIR / "nutley_st" / "nutley_st_construction_zone.shp"
DETOUR_OUTPUT_DIR: Path = PROJECT_DIR / "output_461"
# One screening run per date; each writes to DETOUR_OUTPUT_DIR / YYYY-MM-DD.
SERVICE_DATES: list[date] = [date(2026, 12, 8)]
# route_id or route_short_name values, e.g. ["461"]. None = all routes.
ROUTE_FILTER: list[str] | None = None

# Any other setting to change in a script, by its exact CONFIGURATION name,
# e.g. DETOUR_EXTRA = {"CLOSURE_BUFFER_FT": 75.0, "TARGET_CRS": "EPSG:2283"}.
# Applied after the values above, so these win on a clash.
TRIPS_PERFORMED_EXTRA: dict[str, object] = {}
STOP_VISITS_EXTRA: dict[str, object] = {}
DETOUR_EXTRA: dict[str, object] = {}

# Folder for the runner's own log.
RUN_LOG_DIR: Path = DETOUR_OUTPUT_DIR

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# === END CONFIG ===

_LOG_FORMAT: str = "%(asctime)s | %(levelname)s | %(message)s"
_LOG_DATEFMT: str = "%Y-%m-%d %H:%M:%S"

# =============================================================================
# HELPERS
# =============================================================================


class ConsoleHandler(logging.StreamHandler):
    """Use the current console, falling back if its stream cannot write/flush.

    Notebook reruns can leave logging attached to an unusable stream. Handle
    stream failures locally; never suppress errors from the file log handler.
    """

    def handleError(self, record: logging.LogRecord) -> None:
        """Retry *record* on stdout or stderr when the current stream fails."""
        error = sys.exc_info()[1]
        if not isinstance(error, (OSError, ValueError)):
            super().handleError(record)
            return
        for stream in (sys.stdout, sys.stderr):
            if stream is None or stream is self.stream:
                continue
            try:
                stream.write(self.format(record) + self.terminator)
                stream.flush()
            except (OSError, ValueError):
                continue
            self.stream = stream
            return
        # Neither console stream is usable. File logging remains active.


@contextmanager
def pipeline_logging() -> Iterator[None]:
    """Use fresh handlers during the run; restore the notebook's logger after.

    basicConfig() leaves existing root handlers untouched, including stale
    notebook handlers. Detach those without closing handlers owned by the host.
    The imported scripts also log to root and therefore use this configuration.
    """
    root = logging.getLogger()
    previous_handlers = root.handlers[:]
    previous_level = root.level
    console = ConsoleHandler(sys.stdout)
    console.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
    for handler in previous_handlers:
        root.removeHandler(handler)
    root.addHandler(console)
    root.setLevel(LOG_LEVEL)
    try:
        yield
    finally:
        root.removeHandler(console)
        console.close()
        for handler in previous_handlers:
            root.addHandler(handler)
        root.setLevel(previous_level)


def load_script(path: Path, module_name: str) -> ModuleType:
    """Import the script at *path* as a module without running its ``main()``.

    The module is registered in ``sys.modules`` before it executes because
    ``dataclasses`` looks a class's module up there, and the detour script
    defines dataclasses. A fresh copy is loaded on every call, so edits to a
    script are picked up when the runner is rerun in the same session.
    """
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path} as a Python module.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def apply_overrides(module: ModuleType, overrides: dict[str, object]) -> None:
    """Set CONFIGURATION constants on *module*, logging each value applied.

    Raises:
        AttributeError: If a name is not already defined by the script, which
            usually means a typo that would otherwise be silently ignored.
    """
    script_name = Path(str(module.__file__)).name
    unknown = sorted(name for name in overrides if not hasattr(module, name))
    if unknown:
        raise AttributeError(f"{script_name} has no setting(s) {unknown}; check the spelling.")
    logging.info("Settings applied to %s:", script_name)
    for name, value in overrides.items():
        setattr(module, name, value)
        logging.info("  %s = %r", name, value)


def apply_tides_overrides(module: ModuleType, overrides: dict[str, object]) -> None:
    """Apply overrides to a TIDES converter, keeping OUTPUT_CSV in step.

    Raises:
        ValueError: If COLUMN_MAP is overridden; the script derives REQ_COLS
            and OPT_COLS from it at import time, so they would go stale.
    """
    if "COLUMN_MAP" in overrides:
        raise ValueError(
            "COLUMN_MAP cannot be overridden from the runner: the script builds its "
            "required-column list from it at import time. Edit COLUMN_MAP in the script."
        )
    settings = dict(overrides)
    if "OUTPUT_CSV" not in settings:
        out_dir = Path(str(settings.get("OUTPUT_DIR", module.OUTPUT_DIR)))
        out_name = str(settings.get("OUTPUT_FILENAME", module.OUTPUT_FILENAME))
        settings["OUTPUT_CSV"] = out_dir / out_name
    apply_overrides(module, settings)


def call_main(module: ModuleType) -> int:
    """Run ``module.main()`` and return an exit code; exceptions become 1."""
    try:
        result = module.main()
    except Exception:
        logging.error(
            "%s raised an error:\n%s", Path(str(module.__file__)).name, traceback.format_exc()
        )
        return 1
    # The detour script's main() returns None on success.
    return 0 if result is None else int(result)


def file_sha256(path: Path) -> str:
    """SHA-256 of a file, so the run log records exactly which version ran."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def zip_gtfs_folder(folder: Path, dest_dir: Path) -> Path:
    """Zip the top-level .txt files of a GTFS folder into *dest_dir*.

    Returns:
        Path of the new archive.

    Raises:
        FileNotFoundError: If the folder holds no .txt files.
    """
    txt_files = sorted(p for p in folder.glob("*.txt") if p.is_file())
    if not txt_files:
        raise FileNotFoundError(f"No GTFS .txt files found in {folder}")
    archive = dest_dir / f"{folder.name}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
        for p in txt_files:
            zf.write(p, arcname=p.name)
    logging.info(
        "GTFS_PATH is a folder; zipped %d .txt files into a temporary archive.", len(txt_files)
    )
    return archive


def check_config() -> tuple[list[str], list[str]]:
    """Check the inputs that the switched-on steps need.

    Returns:
        (placeholder problems, missing-path problems)
    """
    needed: list[tuple[str, Path]] = []
    if RUN_TRIPS_PERFORMED:
        needed += [
            ("TRIPS_PERFORMED_SCRIPT", SCRIPTS_DIR / TRIPS_PERFORMED_SCRIPT),
            (
                "EVENT_RUNTIME_CSV / INPUT_CSV",
                Path(TRIPS_PERFORMED_EXTRA.get("INPUT_CSV", EVENT_RUNTIME_CSV)),
            ),
        ]
    if RUN_STOP_VISITS:
        needed += [
            ("STOP_VISITS_SCRIPT", SCRIPTS_DIR / STOP_VISITS_SCRIPT),
            (
                "STOP_VISIT_EVENTS_PATH / INPUT_PATH",
                Path(STOP_VISITS_EXTRA.get("INPUT_PATH", STOP_VISIT_EVENTS_PATH)),
            ),
        ]
    if RUN_DETOUR_SCREENING:
        needed += [
            ("DETOUR_SCRIPT", SCRIPTS_DIR / DETOUR_SCRIPT),
            ("GTFS_PATH / GTFS_ZIP", Path(DETOUR_EXTRA.get("GTFS_ZIP", GTFS_PATH))),
            ("CLOSURES_PATH", Path(DETOUR_EXTRA.get("CLOSURES_PATH", CLOSURES_PATH))),
        ]

    placeholders: list[str] = []
    missing: list[str] = []
    for name, path in needed:
        normalized = str(path).replace("\\", "/").lower()
        if normalized.startswith(("path/to/", "c:/path/to/")):
            placeholders.append(f"{name} is still a placeholder: {path}")
        elif not path.exists():
            missing.append(f"{name} does not exist: {path}")
            if name.endswith("_SCRIPT") and path.parent.is_dir():
                candidates = sorted(p.name for p in path.parent.glob(f"{path.stem}*.py"))
                if candidates:
                    missing.append(
                        f"  Similar filenames: {candidates}. Rename the intended file "
                        f"to {path.name!r}, or update {name} to its exact filename."
                    )
        elif name.endswith("_SCRIPT") and not path.is_file():
            missing.append(f"{name} must be a Python file: {path}")
    if RUN_DETOUR_SCREENING and not SERVICE_DATES:
        missing.append("SERVICE_DATES is empty; add at least one date.")
    return placeholders, missing


# =============================================================================
# RUN LOG
# =============================================================================


def resolve_source_file() -> Path | None:
    """Best-effort path to this script's source (``None`` in notebooks)."""
    try:
        return Path(__file__).resolve()
    except NameError:
        return None


# Canonical version lives in utils/run_log.py — keep this copy in sync.
def extract_config_block(source_file: Path) -> str:
    r"""Return the text between the CONFIG markers in *source_file*.

    Reads ``source_file`` as UTF-8 text and slices out the lines strictly
    *between* the first occurrence of ``# === BEGIN CONFIG ===`` and the first
    subsequent occurrence of ``# === END CONFIG ===``.  The marker lines
    themselves are excluded; whitespace and inline comments inside the block
    are preserved verbatim.

    Args:
        source_file: Path to the Python source file to scan (typically
            ``Path(__file__)`` from the calling script).

    Returns:
        The verbatim text of the configuration block, joined with ``\n``.

    Raises:
        ValueError: If either marker is missing or they appear out of order.
        OSError: If ``source_file`` cannot be read.
    """
    _BEGIN = "# === BEGIN CONFIG ==="
    _END = "# === END CONFIG ==="

    lines: list[str] = source_file.read_text(encoding="utf-8").splitlines()

    begin_idx: int | None = None
    end_idx: int | None = None
    for i, line in enumerate(lines):
        stripped: str = line.strip()
        if begin_idx is None and stripped == _BEGIN:
            begin_idx = i
        elif begin_idx is not None and stripped == _END:
            end_idx = i
            break

    if begin_idx is None or end_idx is None:
        raise ValueError(
            f"Config markers not found in '{source_file}'. Expected '{_BEGIN}' and '{_END}'."
        )

    return "\n".join(lines[begin_idx + 1 : end_idx])


def start_run_log(started: datetime) -> tuple[Path, logging.Handler]:
    """Write the run-log header and attach a handler that copies all log output.

    Returns:
        (log path, the file handler to remove when the run ends)
    """
    RUN_LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RUN_LOG_DIR / f"run_road_closure_pipeline_{started:%Y%m%d_%H%M%S}.log"

    source_file = resolve_source_file()
    if source_file is None:
        config_text = "(config block unavailable: interactive session, no __file__ on disk)"
    else:
        try:
            config_text = extract_config_block(source_file)
        except (OSError, ValueError) as exc:
            config_text = f"(config block unavailable: {exc})"

    script_lines: list[str] = []
    for enabled, name in (
        (RUN_TRIPS_PERFORMED, TRIPS_PERFORMED_SCRIPT),
        (RUN_STOP_VISITS, STOP_VISITS_SCRIPT),
        (RUN_DETOUR_SCREENING, DETOUR_SCRIPT),
    ):
        path = SCRIPTS_DIR / name
        script_lines.append(
            f"  {path}\n    sha256 {file_sha256(path)}" if enabled else f"  {path}\n    (skipped)"
        )

    header = [
        "=" * 72,
        "ROAD CLOSURE PIPELINE RUN LOG",
        "=" * 72,
        f"Run timestamp: {started.isoformat(timespec='seconds')}",
        f"Runner script: {source_file or '<interactive>'}",
        "",
        "-" * 72,
        "SCRIPTS",
        "-" * 72,
        *script_lines,
        "",
        "-" * 72,
        "RUNNER CONFIGURATION (verbatim from source)",
        "-" * 72,
        config_text,
        "",
        "-" * 72,
        "LOG",
        "-" * 72,
    ]
    log_path.write_text("\n".join(header) + "\n", encoding="utf-8")

    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
    logging.getLogger().addHandler(handler)
    return log_path, handler


def append_to_stop_visits_log(module: ModuleType, applied: dict[str, object]) -> None:
    """Append the values the runner applied to the stop visits run log."""
    log_path = module.run_log_path(module.OUTPUT_CSV)
    if not log_path.exists():
        logging.warning("Stop visits run log not found at %s; overrides not appended.", log_path)
        return
    lines = [
        "",
        "-" * 72,
        "RUNNER OVERRIDES",
        "These values replaced the CONFIGURATION above for this run.",
        f"Runner script: {resolve_source_file() or '<interactive>'}",
        "-" * 72,
        *(f"{name} = {value!r}" for name, value in applied.items()),
        "=" * 72,
    ]
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


# =============================================================================
# STEPS
# =============================================================================


def run_trips_performed() -> int:
    """Step 1: Event Runtime Analysis -> TIDES trips_performed.csv."""
    module = load_script(SCRIPTS_DIR / TRIPS_PERFORMED_SCRIPT, "_pipeline_trips_performed")
    apply_tides_overrides(
        module,
        {
            "INPUT_CSV": EVENT_RUNTIME_CSV,
            "OUTPUT_DIR": TIDES_OUTPUT_DIR,
            "TRIP_ID_MODE": TRIP_ID_MODE,
            **TRIPS_PERFORMED_EXTRA,
        },
    )
    return call_main(module)


def run_stop_visits() -> int:
    """Step 2: Stop Visit Events -> TIDES stop_visits.csv."""
    module = load_script(SCRIPTS_DIR / STOP_VISITS_SCRIPT, "_pipeline_stop_visits")
    apply_tides_overrides(
        module,
        {
            "INPUT_PATH": STOP_VISIT_EVENTS_PATH,
            "OUTPUT_DIR": TIDES_OUTPUT_DIR,
            "TRIP_ID_MODE": TRIP_ID_MODE,
            **STOP_VISITS_EXTRA,
        },
    )
    code = call_main(module)
    if code == 0:
        applied = {
            name: getattr(module, name)
            for name in (
                "INPUT_PATH",
                "OUTPUT_DIR",
                "OUTPUT_CSV",
                "TRIP_ID_MODE",
                *STOP_VISITS_EXTRA,
            )
        }
        append_to_stop_visits_log(module, applied)
    return code


def run_detour_screening() -> int:
    """Step 3: detour screening, once per date in SERVICE_DATES."""
    module = load_script(SCRIPTS_DIR / DETOUR_SCRIPT, "_pipeline_detour_screening")
    worst = 0
    with tempfile.TemporaryDirectory(prefix="gtfs_") as tmp:
        gtfs_path = Path(DETOUR_EXTRA.get("GTFS_ZIP", GTFS_PATH))
        gtfs_zip = zip_gtfs_folder(gtfs_path, Path(tmp)) if gtfs_path.is_dir() else gtfs_path
        for service_date in SERVICE_DATES:
            logging.info("--- Detour screening for %s ---", service_date.isoformat())
            apply_overrides(
                module,
                {
                    "CLOSURES_PATH": CLOSURES_PATH,
                    "OUTPUT_DIR": DETOUR_OUTPUT_DIR / service_date.isoformat(),
                    "SERVICE_DATE": service_date,
                    "ROUTE_FILTER": ROUTE_FILTER,
                    **DETOUR_EXTRA,
                    "GTFS_ZIP": gtfs_zip,
                },
            )
            code = call_main(module)
            if code != 0:
                worst = code
                logging.error("Detour screening failed for %s.", service_date.isoformat())
                if STOP_ON_ERROR:
                    break
    return worst


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Run the switched-on steps in order.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders.
    """
    with pipeline_logging():
        return run_pipeline()


def run_pipeline() -> int:
    """Validate and execute the pipeline with logging already configured."""
    placeholders, missing = check_config()
    for problem in placeholders + missing:
        logging.warning("%s", problem)
    if placeholders:
        logging.warning("Update the CONFIGURATION section before running.")
        return 2
    if missing:
        return 1

    started = datetime.now()
    try:
        log_path, handler = start_run_log(started)
    except OSError:
        logging.exception("Could not create the pipeline run log in %s.", RUN_LOG_DIR)
        return 1
    try:
        steps = (
            ("trips_performed", RUN_TRIPS_PERFORMED, run_trips_performed),
            ("stop_visits", RUN_STOP_VISITS, run_stop_visits),
            ("detour_screening", RUN_DETOUR_SCREENING, run_detour_screening),
        )
        results: dict[str, int] = {}
        for name, enabled, step in steps:
            if not enabled:
                logging.info("Skipping %s (switched off).", name)
                continue
            logging.info("=== Step: %s ===", name)
            try:
                results[name] = step()
            except Exception:
                # Loading a script or applying its settings failed.
                logging.error("Step %s could not start:\n%s", name, traceback.format_exc())
                results[name] = 1
            if results[name] != 0 and STOP_ON_ERROR:
                logging.error("Step %s failed; stopping (STOP_ON_ERROR = True).", name)
                break

        logging.info("=== Summary ===")
        for name, code in results.items():
            logging.info("  %s: %s", name, "OK" if code == 0 else f"FAILED (exit {code})")
        elapsed = (datetime.now() - started).total_seconds()
        logging.info("Finished in %.1f s. Run log: %s", elapsed, log_path)
        return 0 if all(code == 0 for code in results.values()) else 1
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


if __name__ == "__main__":
    exit_code = main()
    # Preserve shell exit codes without a SystemExit traceback in notebooks or
    # an interactive Python window. The variable remains available to inspect.
    if "ipykernel" not in sys.modules and "__file__" in globals():
        raise SystemExit(exit_code)
