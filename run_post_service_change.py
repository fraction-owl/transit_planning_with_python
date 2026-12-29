r"""Compare observed stop ridership across consecutive service periods.

Inputs
------
Supply comparable periods oldest first. Each consists of a short label,
the stop inventory in effect at that time and a stop ridership workbook.
Use the same day type, units, reporting duration and route scope.

Outputs
-------
A review, period diagnostics, change tables and optional point layers.
This first post-check covers workbook observations only.

Typical usage
-------------
python run_post_service_change.py --period spring old.zip spring.xlsx \
    --period summer new.zip summer.xlsx --out review
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import zipfile
from collections.abc import Sequence
from datetime import datetime
from itertools import pairwise
from pathlib import Path

import pandas as pd

import run_planning_tools as planning
from scripts.ridership_tools import stops_ridership_joiner_gpd as joiner

# CONFIGURATION
# === BEGIN CONFIG ===
PERIODS: list[tuple[str, str, str]] = []  # (label, GTFS or point layer, workbook), oldest first
OUTPUT_DIR = None
SETTINGS_DIR = None  # Optional agency_settings.txt folder
PRIMARY_STOP_KEY = None  # Override agency stop_key for GTFS inventories
SPLIT_BY_ROUTE = True
WRITE_GPKG = True
MOVE_THRESHOLD_FT = joiner.MOVE_THRESHOLD_FT
REQUIRE_RUN_LOG = True
# === END CONFIG ===


def build_arg_parser() -> argparse.ArgumentParser:
    """Accept one stop inventory and workbook per observation period."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--period",
        action="append",
        nargs=3,
        metavar=("LABEL", "STOPS", "WORKBOOK"),
        help="Repeat at least twice, oldest first. Use comparable workbook totals.",
    )
    parser.add_argument("--out", type=Path, default=OUTPUT_DIR, help="New or empty output folder")
    parser.add_argument(
        "--settings-dir", type=Path, default=SETTINGS_DIR, help="Agency profile folder"
    )
    parser.add_argument(
        "--primary-stop-key",
        choices=["stop_code", "stop_id"],
        default=PRIMARY_STOP_KEY,
        help="GTFS field matching workbook STOP_ID (default stop_code)",
    )
    parser.add_argument(
        "--split-by-route",
        action=argparse.BooleanOptionalAction,
        default=SPLIT_BY_ROUTE,
        help="Also report route and stop combinations",
    )
    parser.add_argument(
        "--gpkg",
        action=argparse.BooleanOptionalAction,
        default=WRITE_GPKG,
        help="Also map located stops in a GeoPackage",
    )
    parser.add_argument(
        "--move-threshold-ft",
        type=float,
        default=MOVE_THRESHOLD_FT,
        help="Flag stops moving farther than this distance",
    )
    return parser


def prepare_inputs(args: argparse.Namespace) -> None:
    """Resolve run settings, checking labels and paths before creating any output."""
    if not args.out:
        raise ValueError("Set --out to a new or empty folder.")
    args.out = Path(args.out).expanduser().resolve()
    args.period = [
        (label, Path(stops).expanduser().resolve(), Path(book).expanduser().resolve())
        for label, stops, book in (args.period or PERIODS)
    ]
    joiner.validate_periods(args.period, move_threshold_ft=args.move_threshold_ft)
    if args.settings_dir and not args.primary_stop_key:
        cfg = planning.read_settings(
            Path(args.settings_dir), ["agency_settings"], allow_partial=True
        )
        args.primary_stop_key = cfg["stop_key"]
    args.primary_stop_key = args.primary_stop_key or joiner.GTFS_KEY_FIELD
    for _, stops, workbook in args.period:
        if not workbook.is_file():
            raise ValueError(f"Expected a ridership workbook at {workbook}.")
        if args.out == stops or stops in args.out.parents:
            raise ValueError("Choose an output folder outside the stop inventories.")
    if args.out.exists() and (not args.out.is_dir() or any(args.out.iterdir())):
        raise ValueError("Choose a new or empty output folder.")


def matched_boardings(table: pd.DataFrame, first: str, last: str) -> str:
    """Report change only over keys with observed counts and inventory matches on both sides."""
    comparable = table.loc[table["boardings_change"].notna()]
    if comparable.empty:
        return "No comparable stops. The change in boardings is unknown."
    before = comparable[f"boardings_{first}"].sum()
    after = comparable[f"boardings_{last}"].sum()
    delta = after - before
    pct = f"{delta / before:+.2%}" if before > 0 else "percent change undefined"
    moved = comparable["moved"].sum()
    return (
        f"{len(comparable):,} of {len(table):,} stop keys were matched and observed in both "
        f"periods. Their boardings went from {before:,.2f} to {after:,.2f} "
        f"({delta:+,.2f}, {pct}). {moved:,} of those stops were flagged for movement."
    )


def review(args: argparse.Namespace) -> str:
    """Prepare each period once and compare adjacent reports plus the full span."""
    lines = [
        "# Post-service change review",
        "## Stop ridership",
        "These totals cover comparable stops. Check workbook dates, units, day types and "
        "route names before interpreting changes. A missing stop or observation leaves "
        "the change blank. A zero or negative baseline leaves the percentage blank.",
        f"GTFS keys use `{args.primary_stop_key}`. Point layers use `{joiner.SHAPE_KEY_FIELD}`. "
        f"Review moves over {args.move_threshold_ft:g} feet. A matching stop key alone cannot "
        "establish that a route served the same location.",
        "## Input checks",
    ]
    periods = []
    for label, stops, book in args.period:
        period = joiner.prepare_period(
            label,
            stops,
            book,
            args.out / "periods" / label,
            by_route=args.split_by_route,
            gtfs_key=args.primary_stop_key,
        )
        periods.append(period)
        folder = f"periods/{label}"
        lines.append(
            f"[{label} reconciliation]({folder}/ridership_reconciliation.csv) · "
            f"[{period.unmatched_rows:,} unmatched rows]({folder}/unmatched_ridership.csv) · "
            f"[{period.value_issues:,} value issues]({folder}/ridership_value_issues.csv)"
        )
    # Use numeric directories so labels containing separators cannot collide.
    groups = [("overall", periods)]
    if len(periods) > 2:
        groups.extend((f"pairs/{n:02d}", [a, b]) for n, (a, b) in enumerate(pairwise(periods), 1))
    for folder, group in groups:
        first, last = group[0].label, group[-1].label
        destination = args.out / folder
        table = joiner.export_comparison(
            group, destination, gpkg=args.gpkg, move_threshold_ft=args.move_threshold_ft
        )
        links = [
            f"[{path.name}]({folder}/{path.name})"
            for path in sorted(destination.iterdir())
            if path.suffix in {".csv", ".gpkg"}
        ]
        lines.extend(
            [f"## {first} to {last}", matched_boardings(table, first, last), " · ".join(links)]
        )
    return "\n\n".join(lines) + "\n"


def write_run_logs(args: argparse.Namespace) -> None:
    """Keep the run configuration and effective parameters alongside each result."""
    source = Path(__file__).resolve()
    config = (
        source.read_text(encoding="utf-8")
        .split("# === BEGIN CONFIG ===", 1)[1]
        .split("# === END CONFIG ===", 1)[0]
    )
    settings = {
        "script": source,
        "timestamp": datetime.now().astimezone().isoformat(),
        **vars(args),
    }
    log = f"# === BEGIN CONFIG ==={config}# === END CONFIG ===\n" + json.dumps(
        settings, default=str, indent=2
    )
    outputs = [args.out / "review.md", *args.out.rglob("*.csv"), *args.out.rglob("*.gpkg")]
    for output in outputs:
        try:
            output.with_name(output.stem + "_runlog.txt").write_text(log, encoding="utf-8")
        except OSError:
            if REQUIRE_RUN_LOG:
                raise
            logging.warning("Could not write run log for %s", output)


def main(argv: Sequence[str] | None = None) -> int:
    """Validate settings and publish a review only after all comparisons have succeeded."""
    args = build_arg_parser().parse_args(planning.notebook_safe_argv(argv))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    try:
        prepare_inputs(args)
    except (ValueError, OSError) as exc:
        logging.error("Check post-service inputs. %s", exc)
        return 2
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        if not joiner.write_run_log(args.out) and REQUIRE_RUN_LOG:
            raise OSError("Could not log the ridership joiner configuration.")
        report = review(args)
        write_run_logs(args)
        (args.out / "review.md").write_text(report, encoding="utf-8")
        logging.info("Review saved to %s", args.out / "review.md")
    except (OSError, ValueError, RuntimeError, KeyError, ImportError, zipfile.BadZipFile) as exc:
        logging.error("Post-check incomplete. %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
