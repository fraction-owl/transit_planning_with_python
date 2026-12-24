"""Merge checked Excel observations into a candidate GTFS stop amenities inventory.

Use the first sheet with stop_id or stop_code, stop_name, X, Y, one or more
amenity_type columns, checked and notes. Store identifiers as text. Mark visits
with X, Y, checked, a tick or Excel TRUE. Enter Y for present, N for confirmed
absence (including removal), nearby or unknown. A blank preserves the record.
Inspect review.csv before publishing. Use the inventory used to prefill the form.

Outputs:
    stop_amenities.txt, review.csv and stop_amenities_runlog.txt.

Typical usage:
    python import_stop_checklist.py --feed gtfs --checklist visits.xlsx --output candidate
"""

from __future__ import annotations

import argparse
import csv
import logging
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence
from zipfile import BadZipFile

from openpyxl import load_workbook

# CONFIGURATION
# === BEGIN CONFIG ===
FEED = ""
CHECKLIST = ""
OUTPUT = ""
INVENTORY = ""  # Defaults to stop_amenities.txt in FEED if present.
# === END CONFIG ===

STATUS = {"y": "1", "n": "2", "nearby": "3", "unknown": "0"}
FIELDS = ("stop_id", "amenity_type", "amenity_status")
REVIEW = (
    "result",
    "row",
    "stop_key",
    "stop_id",
    "amenity_type",
    "entry",
    "old_status",
    "new_status",
    "notes",
)
Key = tuple[str, str]
Inventory = dict[Key, str]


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


def read_rows(path: Path, required: tuple[str, ...]) -> list[dict[str, str]]:
    """Read GTFS text without numeric conversion or silent field loss."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if not set(required).issubset(reader.fieldnames or []):
            raise ValueError(f"{path} requires {required}")
        rows = []
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Malformed {path} line {reader.line_num}")
            rows.append({k: v.strip() for k, v in row.items()})
        return rows


def read_inventory(path: Path) -> Inventory:
    """Reject inconsistent baseline records before applying observations."""
    inventory: Inventory = {}
    for row in read_rows(path, FIELDS):
        key = (row["stop_id"], row["amenity_type"].lower())
        status = row["amenity_status"]
        if (
            not all(key)
            or status not in ("", "0", "1", "2", "3")
            or inventory.setdefault(key, status) != status
        ):
            raise ValueError(f"Invalid or conflicting inventory for {key}")
    return inventory


def merge(checklist: Path, feed: Path, inventory: Inventory) -> list[tuple]:
    """Collect all observations before updating any stop and amenity pair."""
    review = []
    observations = defaultdict(list)
    workbook = load_workbook(checklist, read_only=True)
    try:
        rows = workbook.worksheets[0].values
        for _header_row, values in enumerate(rows, 1):
            header = [str(v or "").strip().lower() for v in values]
            if "checked" in header and header[0] in ("stop_id", "stop_code"):
                break
        else:
            raise ValueError("Missing checklist header")
        if header[1:4] != ["stop_name", "x", "y"]:
            raise ValueError("Expected stop_name, X, Y after the stop key")
        start = 4
        end = header.index("checked")
        if header[end + 1 : end + 2] != ["notes"] or "notes" in header[:end]:
            raise ValueError("Expected notes immediately after checked")
        amenities = header[start:end]
        if not amenities or not all(amenities) or len(set(amenities)) != len(amenities):
            raise ValueError("Expected distinct amenity columns before checked")
        matches = defaultdict(list)
        for stop in read_rows(feed / "stops.txt", ("stop_id", header[0])):
            if stop[header[0]] and stop["stop_id"]:
                matches[stop[header[0]]].append(stop["stop_id"])
        for number, values in enumerate(rows, _header_row + 1):
            cells = ["" if v is None else str(v).strip() for v in values]
            mark = cells[end].lower()
            if mark in ("", "0", "false", "☐", "no", "n"):
                continue
            key = cells[0]
            notes = cells[header.index("notes")] if "notes" in header else ""
            ids = matches[key]
            if mark not in ("1", "true", "x", "y", "yes", "checked", "✓", "✔", "☑", "☒"):
                review.append(("invalid checked", number, key, "", "", mark, "", "", notes))
                continue
            if len(ids) != 1:
                reason = "ambiguous stop" if ids else "missing stop"
                review.append((reason, number, key, "", "", "", "", "", notes))
                continue
            for amenity, entry in zip(amenities, cells[start:end], strict=True):
                pair = (ids[0], amenity)
                if entry or inventory.get(pair) == "1":
                    observations[pair].append((number, key, entry, notes))
            if notes and not any(cells[start:end]):
                review.append(("visit", number, key, ids[0], "", "", "", "", notes))
    finally:
        workbook.close()

    for pair, items in observations.items():
        old = inventory.get(pair)
        statuses = {STATUS.get(item[2].lower()) for item in items}
        blocked = None in statuses or len(statuses) > 1
        for number, key, entry, notes in items:
            new = STATUS.get(entry.lower())
            if not entry:
                result = "cleared Y"
            elif new is None:
                result = "invalid entry"
            elif blocked:
                result = "conflict"
            else:
                inventory[pair] = new
                result = "added" if old is None else "changed" if old != new else "unchanged"
            review.append((result, number, key, *pair, entry, old, new, notes))
    return review


def convert(feed: Path, checklist: Path, output: Path, inventory_path: Path | None = None) -> None:
    """Write a separate candidate, review CSV and reproducible settings."""
    source = inventory_path or feed / "stop_amenities.txt"
    if output.resolve().is_relative_to(feed.resolve()):
        raise ValueError("Choose an output directory outside the feed")
    inventory = read_inventory(source) if inventory_path or source.exists() else {}
    review = merge(checklist, feed, inventory)
    output.mkdir(parents=True, exist_ok=True)
    candidate = output / "stop_amenities.txt"
    report = output / "review.csv"
    runlog = output / "stop_amenities_runlog.txt"
    for target in (candidate, report, runlog):
        if (
            target.is_symlink()
            or (target.exists() and target.stat().st_nlink > 1)
            or target.resolve() in (source.resolve(), checklist.resolve())
        ):
            raise ValueError(f"Unsafe output path {target}")
    with report.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(REVIEW)
        writer.writerows(review)
    script = Path(__file__).resolve()
    runlog.write_text(
        f"{datetime.now().isoformat()} {script}\n{extract_config_block(script)}\n"
        f"Feed: {feed}\nInventory: {source}\nChecklist: {checklist}\nOutput: {output}\n",
        encoding="utf-8",
    )
    with candidate.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS)
        for pair, status in sorted(inventory.items()):
            writer.writerow((*pair, status))
    logging.info("Import completed successfully. Review %s before publishing %s", report, candidate)


def build_arg_parser() -> argparse.ArgumentParser:
    """Expose configuration to shell users."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--feed", default=FEED, help="GTFS directory")
    parser.add_argument("--checklist", default=CHECKLIST, help="Completed .xlsx file")
    parser.add_argument("--output", default=OUTPUT, help="Separate output directory")
    parser.add_argument("--inventory", default=INVENTORY, help="Optional existing amenities file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Import a completed survey."""
    logging.basicConfig(level=logging.INFO)
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    if not (args.feed and args.checklist and args.output):
        logging.error("Set FEED, CHECKLIST and OUTPUT")
        return 2
    try:
        convert(
            Path(args.feed),
            Path(args.checklist),
            Path(args.output),
            Path(args.inventory) if args.inventory else None,
        )
    except (OSError, ValueError, csv.Error, BadZipFile, KeyError) as exc:
        logging.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
