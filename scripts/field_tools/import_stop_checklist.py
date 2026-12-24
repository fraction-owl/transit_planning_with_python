"""Merge checked Excel observations into a candidate GTFS stop amenities inventory.

Transcribe paper forms into the workbook first. Mark a visit with X, Y,
checked, a tick or Excel TRUE. The importer skips unchecked rows, including
prefilled marks. Enter Y for present (1), N for confirmed absence or removal
(2), nearby (3) or unknown (0). A blank keeps the old record.

The importer holds a stop and amenity for review if someone clears a prefilled
Y, enters an invalid value or gives conflicting answers. It still applies
other observations. In review.csv, entry shows the original mark and
new_status shows the value in the candidate, even for held observations.

Inputs
------
- A GTFS folder or ZIP containing stops.txt.
- A completed .xlsx. The first worksheet needs stop_id or stop_code (as text),
  stop_name, X, Y, one or more draft amenity_type columns, checked and notes.
- The draft stop_amenities.txt used to prefill the form. Supply --inventory
  to override the file in the feed. With neither, a first survey starts empty.

Outputs
-------
- stop_amenities.txt in a separate folder, keyed by GTFS stop_id.
- review.csv with worksheet rows, notes, old and new statuses and exceptions.
- A _runlog.txt sidecar for each output with settings and source paths.

Typical usage
-------------
python import_stop_checklist.py --gtfs-path gtfs.zip --checklist visits.xlsx --output-dir candidate

Review the changes and resolve flagged entries before publishing. To repeat
a run, pass the saved sidecar with --config and override paths as needed.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import sys
import zipfile
from collections import defaultdict
from collections.abc import Generator, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import IO, List, NamedTuple, Optional

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

# CONFIGURATION
# === BEGIN CONFIG ===
GTFS_PATH = ""  # GTFS folder or .zip
CHECKLIST_PATH = ""  # Completed .xlsx
OUTPUT_DIR = ""  # Outside the source feed
INVENTORY_PATH = ""  # Optional draft inventory file. Blank looks in the feed.
OUTPUT_FILENAME = "stop_amenities.txt"
REVIEW_FILENAME = "review.csv"
REQUIRE_RUN_LOG: bool = True
# === END CONFIG ===

STATUS = {"y": "1", "n": "2", "nearby": "3", "unknown": "0"}
FIELDS = ("stop_id", "amenity_type", "amenity_status")
# Only these columns can produce GTFS records. Keep survey metadata out of the feed.
# Draft list at https://github.com/MobilityData/gtfs/issues/608
AMENITY_TYPES = {
    "elevators",
    "escalators",
    "elevated-subplatform",
    "fully-elevated-platform",
    "lighting",
    "portable-boarding-bridges",
    "portable-boarding-lifts",
    "portable-boarding-ramps",
    "ramps",
    "platform-barrier",
    "platform-barrier-doors",
    "platform-barrier-gates",
    "platform-barrier-fences",
    "platform-barrier-screens",
    "restrooms",
    "seating",
    "shelter",
    "car-parking-areas",
    "car-parking-areas-lot",
    "car-parking-areas-garage",
    "car-pickup-dropoff",
    "taxi-stands",
    "bike-parking",
    "bike-parking-racks",
    "bike-parking-cages",
    "bike-parking-lockers",
    "luggage-storage-services",
    "luggage-storage-lockers",
    "fare-collection-validators",
    "fare-vending-machines",
    "ticket-windows",
    "customer-assistance-staff",
    "customer-assistance-phones",
    "paper-schedule-distribution",
    "static-information-displays",
    "digital-information-displays",
    "braille-information-signage",
    "button-actuated-audio-information",
    "mobile-camera-actuated-information",
    "climate-control-cooling",
    "climate-control-heating",
    "payphones",
    "water-fountains",
    "waste-containers",
    "first-aid-stations",
    "automated-external-defibrillators",
}
Key = tuple[str, str]
Inventory = dict[Key, str]


class Observation(NamedTuple):
    """One checklist entry with its source row and field notes."""

    row: int
    stop_key: str
    entry: str
    notes: str


class ReviewRow(NamedTuple):
    """Identify the source cell and what actually happened to its inventory record."""

    result: str
    row: int
    stop_key: str
    stop_id: str = ""
    amenity_type: str = ""
    entry: str = ""
    old_status: str | None = None
    new_status: str | None = None
    notes: str = ""


# Copied from utils/cli_helpers.py, utils/run_log.py and utils/gtfs_helpers.py.
def notebook_safe_argv(argv: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Return the argv to parse, shielding notebook kernels from stray flags.

    When a script's ``main()`` runs with no explicit ``argv`` inside a
    Jupyter/IPython kernel, ``sys.argv`` holds kernel plumbing (for example
    ``-f /path/kernel.json``) rather than flags meant for the script, and
    strict ``argparse.parse_args`` would reject it and abort.  This helper
    detects the notebook case and substitutes an empty argument list so the
    CONFIGURATION constants stay in charge, while shell runs keep strict
    parsing (a typo in a flag fails loudly instead of being silently ignored).

    Canonical implementation: ``utils/cli_helpers.py``.

    Args:
        argv: Explicit argument list passed to ``main()``, or ``None`` to
            fall back to ``sys.argv``.

    Returns:
        ``list(argv)`` when *argv* was provided; ``[]`` when running inside a
        notebook kernel; otherwise ``None`` so argparse reads ``sys.argv[1:]``.
    """
    if argv is not None:
        return list(argv)
    if "ipykernel" in sys.modules:
        return []
    return None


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


@contextmanager
def open_gtfs_file(
    gtfs_path: str | os.PathLike[str], file_name: str
) -> Generator[IO[bytes], None, None]:
    """Open one GTFS text file from a feed folder or a ``.zip`` of the feed.

    The counterpart of :func:`load_gtfs_data` for scripts that read a file with
    their own options (``pandas.read_csv`` with ``usecols`` or
    ``keep_default_na=False``, or the :mod:`csv` module), so they accept a
    zipped feed without extracting it. Zip members are found the way
    :func:`load_gtfs_data` finds them: at the archive root or inside a single
    wrapper folder.

    Args:
        gtfs_path: Folder containing the GTFS feed, or a ``.zip`` archive of it.
        file_name: GTFS file to open, e.g. ``"stops.txt"``.

    Yields:
        A binary file handle. ``pandas.read_csv`` reads it directly; wrap it in
        :class:`io.TextIOWrapper` for the :mod:`csv` module.

    Raises:
        FileNotFoundError: *gtfs_path* does not exist, or the feed has no
            *file_name*.
        ValueError: *gtfs_path* is neither a directory nor a valid ``.zip``
            file, or *file_name* is found in more than one place in the zip.
    """
    path = os.fspath(gtfs_path)
    if os.path.isdir(path):
        file_path = os.path.join(path, file_name)
        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"Missing GTFS file in '{path}': {file_name}")
        with open(file_path, "rb") as handle:
            yield handle
        return

    if not os.path.exists(path):
        raise FileNotFoundError(f"The path '{path}' does not exist.")
    if not (os.path.isfile(path) and path.lower().endswith(".zip")):
        raise ValueError(f"'{path}' is neither a directory nor a .zip file.")
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"'{path}' is not a valid zip archive.") from exc
    with archive:
        matches = [name for name in archive.namelist() if os.path.basename(name) == file_name]
        if not matches:
            raise FileNotFoundError(f"Missing GTFS file in '{path}': {file_name}")
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous GTFS file in '{path}' (found in multiple locations): {file_name}"
            )
        with archive.open(matches[0]) as handle:
            yield handle


def read_rows(handle: IO[bytes], name: str, required: tuple[str, ...]) -> Iterator[dict[str, str]]:
    """Read GTFS text without numeric conversion or silent field loss."""
    with io.TextIOWrapper(handle, encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        header = [field.strip() for field in reader.fieldnames or []]
        if not set(required).issubset(header) or len(header) != len(set(header)):
            raise ValueError(f"{name} needs distinct columns including {required}")
        reader.fieldnames = header
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Malformed {name} line {reader.line_num}")
            yield {k: v.strip() for k, v in row.items()}


def read_inventory(feed: Path, inventory_path: Path | None) -> Inventory:
    """Keep raw draft statuses, refusing to guess between conflicting source records."""
    inventory: Inventory = {}
    name = "stop_amenities.txt"
    if inventory_path is not None:
        source = inventory_path.open("rb")
        name = str(inventory_path)
    else:
        source = open_gtfs_file(feed, name)
    try:
        with source as handle:
            for row in read_rows(handle, name, FIELDS):
                pair = (row["stop_id"], row["amenity_type"].lower())
                status = row["amenity_status"]
                if not all(pair) or status not in ("", "0", "1", "2", "3"):
                    raise ValueError(f"Invalid inventory record in {name} for {pair}: {status!r}")
                if inventory.setdefault(pair, status) != status:
                    raise ValueError(f"Conflicting inventory records in {name} for {pair}")
    except FileNotFoundError:
        if inventory_path is not None or not feed.exists():
            raise
        logging.info("No stop_amenities.txt in %s. Starting a first survey.", feed)
    return inventory


def stop_index(feed: Path, key: str) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Retain every match for each key, plus parent stations for prefill checks."""
    matches: dict[str, list[str]] = defaultdict(list)
    parents = {}
    required = ("stop_id",) if key == "stop_id" else ("stop_id", "stop_code")
    with open_gtfs_file(feed, "stops.txt") as handle:
        for stop in read_rows(handle, "stops.txt", required):
            sid = stop["stop_id"]
            if not sid:
                raise ValueError("A stop_id in stops.txt is blank")
            if stop[key]:
                matches[stop[key]].append(sid)
            if stop.get("parent_station") and stop.get("location_type", "") in ("", "0"):
                parents[sid] = stop["parent_station"]
    return matches, parents


def checklist_header(header: list[str]) -> list[str]:
    """Validate the printed column layout before interpreting any marks."""
    if header[1:4] != ["stop_name", "x", "y"]:
        raise ValueError("Expected stop_name, X, Y after the stop key")
    end = header.index("checked")
    if header.count("checked") != 1 or header[end + 1 : end + 2] != ["notes"]:
        raise ValueError("Expected one checked column immediately followed by notes")
    amenities = header[4:end]
    if not amenities or not all(amenities) or len(set(amenities)) != len(amenities):
        raise ValueError("Expected distinct amenity columns before checked")
    unknown = set(amenities) - AMENITY_TYPES
    if unknown:
        raise ValueError(f"Unrecognized draft amenity_type column(s): {sorted(unknown)}")
    return amenities


def apply_observations(
    inventory: Inventory, pair: Key, items: list[Observation]
) -> Iterator[ReviewRow]:
    """Update one pair only if all its entries are valid and agree."""
    old = inventory.get(pair)
    statuses = {STATUS.get(item.entry.lower()) for item in items}
    if len(statuses) == 1 and None not in statuses:
        inventory[pair] = STATUS[items[0].entry.lower()]
    new = inventory.get(pair)
    for number, key, entry, notes in items:
        if not entry:
            result = "cleared Y"
        elif entry.lower() not in STATUS:
            result = "invalid entry"
        elif len(statuses) > 1:
            result = "conflict"
        elif old is None:
            result = "added"
        else:
            result = "changed" if old != new else "unchanged"
        yield ReviewRow(result, number, key, *pair, entry, old, new, notes)


def merge(checklist: Path, feed: Path, inventory: Inventory) -> list[ReviewRow]:
    """Collect all checked observations before updating any stop and amenity pair."""
    review: list[ReviewRow] = []
    observations: dict[Key, list[Observation]] = defaultdict(list)
    workbook = load_workbook(checklist, read_only=True)
    try:
        if not workbook.worksheets:
            raise ValueError("The workbook has no checklist worksheet")
        rows = enumerate(workbook.worksheets[0].iter_rows(), 1)
        for _, row in rows:
            header = [str(cell.value or "").strip().lower() for cell in row]
            if "checked" in header and header[0] in ("stop_id", "stop_code"):
                break
        else:
            raise ValueError("Missing checklist header with stop_id or stop_code and checked")
        amenities = checklist_header(header)
        end = header.index("checked")
        matches, parents = stop_index(feed, header[0])

        for number, row in rows:
            if len(row) <= end:
                continue
            cells = ["" if cell.value is None else str(cell.value).strip() for cell in row]
            mark = cells[end].lower()
            if mark in ("", "0", "false", "☐", "no", "n", "unchecked"):
                continue
            key = cells[0]
            # A numeric Excel cell with format 0000 displays code 0042, not 42.
            fmt = row[0].number_format
            if isinstance(row[0].value, int) and fmt and not fmt.strip("0"):
                key = key.zfill(len(fmt))
            notes = cells[end + 1] if len(cells) > end + 1 else ""
            if mark not in ("1", "true", "x", "y", "yes", "checked", "✓", "✔", "☑", "☒"):
                review.append(
                    ReviewRow("invalid checked", number, key, entry=cells[end], notes=notes)
                )
                continue
            ids = matches.get(key, [])
            if len(ids) != 1:
                reason = "ambiguous stop" if ids else "missing stop"
                review.append(ReviewRow(reason, number, key, notes=notes))
                continue

            sid = ids[0]
            recorded = False
            for amenity, entry in zip(amenities, cells[4:end]):
                pair = (sid, amenity)
                # A station can prefill a child without an explicit child record.
                inherited = inventory.get((parents.get(sid, ""), amenity))
                if entry or inventory.get(pair, inherited) == "1":
                    observations[pair].append(Observation(number, key, entry, notes))
                    recorded = True
            if not recorded:
                review.append(ReviewRow("visit", number, key, sid, notes=notes))
    finally:
        workbook.close()

    for pair, items in observations.items():
        review.extend(apply_observations(inventory, pair, items))
    return sorted(review, key=lambda item: item.row)


def write_run_logs(paths: Sequence[Path], settings: dict[str, str], required: bool) -> None:
    """Record the effective paths and the script's configuration for both outputs."""
    source = globals().get("__file__")
    try:
        script = Path(source).resolve() if source else None
        config = extract_config_block(script) if script else "# Notebook settings recorded above"
        text = (
            f"Run timestamp: {datetime.now().isoformat(timespec='seconds')}\n"
            f"Source script: {script or '<notebook>'}\n"
            f"Settings: {json.dumps(settings, ensure_ascii=False)}\n"
            f"# === BEGIN CONFIG ===\n{config}\n# === END CONFIG ===\n"
        )
        for path in paths:
            path.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        if required:
            raise
        logging.warning("Could not write run logs: %s", exc)


def convert(
    feed: Path,
    checklist: Path,
    output: Path,
    inventory_path: Path | None = None,
    require_run_log: bool = REQUIRE_RUN_LOG,
) -> None:
    """Write a separate candidate, review CSV and reproducible settings."""
    if output.resolve().is_relative_to(feed.resolve()):
        raise ValueError("Choose an output directory outside the feed")
    candidate = output / OUTPUT_FILENAME
    report = output / REVIEW_FILENAME
    logs = [path.with_name(path.stem + "_runlog.txt") for path in (candidate, report)]
    if len({candidate, report, *logs}) != 4:
        raise ValueError("Choose distinct filenames and stems for the candidate and report")
    inputs = {feed.resolve(), checklist.resolve()}
    if feed.is_dir():
        inputs.update((feed / name).resolve() for name in ("stops.txt", "stop_amenities.txt"))
    if inventory_path is not None:
        inputs.add(inventory_path.resolve())
    for target in (candidate, report, *logs):
        if (
            target.parent.resolve() != output.resolve()
            or target.is_symlink()
            or (target.exists() and target.stat().st_nlink > 1)
            or target.resolve() in inputs
        ):
            raise ValueError(f"Unsafe output path {target}")

    inventory = read_inventory(feed, inventory_path)
    review = merge(checklist, feed, inventory)
    output.mkdir(parents=True, exist_ok=True)
    settings = {
        "feed": str(feed.resolve()),
        "checklist": str(checklist.resolve()),
        "output": str(output.resolve()),
        "inventory": str(inventory_path.resolve()) if inventory_path else "",
    }
    write_run_logs(logs, settings, require_run_log)
    with report.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(ReviewRow._fields)
        writer.writerows(review)
    with candidate.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS)
        for pair, status in sorted(inventory.items()):
            writer.writerow((*pair, status))
    flagged = sum(item.result not in {"added", "changed", "unchanged", "visit"} for item in review)
    if flagged:
        logging.warning(
            "Flagged %d %s for review in %s",
            flagged,
            "entry" if flagged == 1 else "entries",
            report,
        )
    logging.info("Import completed successfully. Review %s before publishing %s", report, candidate)


def build_arg_parser() -> argparse.ArgumentParser:
    """Expose configuration to shell users."""
    parser = argparse.ArgumentParser(
        description="Import checked visits into draft stop_amenities.txt and review.csv.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--gtfs-path", "--feed", dest="feed", default=GTFS_PATH, help="GTFS folder or ZIP"
    )
    parser.add_argument("--checklist", default=CHECKLIST_PATH, help="Completed .xlsx file")
    parser.add_argument(
        "--output-dir",
        "--output",
        dest="output",
        default=OUTPUT_DIR,
        help="Separate output directory",
    )
    parser.add_argument("--inventory", default=INVENTORY_PATH, help="Optional draft inventory file")
    parser.add_argument("--config", type=Path, help="Reuse paths from a previous _runlog.txt")
    parser.add_argument(
        "--require-run-log",
        action=argparse.BooleanOptionalAction,
        default=REQUIRE_RUN_LOG,
        help="Stop if a run log cannot be written",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Import a completed survey."""
    logging.basicConfig(level=logging.INFO)
    parser = build_arg_parser()
    args = parser.parse_args(notebook_safe_argv(argv))
    if args.config:
        try:
            lines = args.config.read_text(encoding="utf-8").splitlines()
            settings = json.loads(
                next(
                    (s.removeprefix("Settings: ") for s in lines if s.startswith("Settings: ")),
                    "{}",
                )
            )
            keys = ("feed", "checklist", "output", "inventory")
            if not isinstance(settings, dict) or not all(
                isinstance(settings.get(k), str) for k in keys
            ):
                raise ValueError("Expected saved paths")
            parser.set_defaults(**{k: settings[k] for k in keys})
            args = parser.parse_args(notebook_safe_argv(argv))
        except (OSError, ValueError) as exc:
            logging.error("Cannot read checklist settings from %s: %s", args.config, exc)
            return 2
    if not (args.feed and args.checklist and args.output):
        logging.error(
            "Set GTFS_PATH, CHECKLIST_PATH and OUTPUT_DIR or pass "
            "--gtfs-path, --checklist and --output-dir"
        )
        return 2
    try:
        convert(
            Path(args.feed),
            Path(args.checklist),
            Path(args.output),
            Path(args.inventory) if args.inventory else None,
            args.require_run_log,
        )
    except (
        OSError,
        ValueError,
        csv.Error,
        zipfile.BadZipFile,
        InvalidFileException,
        KeyError,
    ) as exc:
        logging.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
