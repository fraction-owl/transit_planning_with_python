"""Screen two complete GTFS networks before a service change.

Run from the repository root with pandas, numpy and openpyxl installed.

    python run_pre_service_change.py --before current.zip --after proposed.zip --out review

Folders also work. Use a fresh output folder for each comparison. For partial
concept exports use gtfs_stop_diff.py directly with its after_routes scope.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent / "scripts" / "stop_analysis"


def compare(kind: str, args: argparse.Namespace, *options: str) -> tuple[dict, Path]:
    """Isolate each tool's logging configuration and read its saved findings."""
    folder = args.out / kind
    subprocess.run(
        [
            sys.executable,
            str(TOOLS / f"gtfs_{kind}_diff.py"),
            "--before",
            str(args.before.resolve()),
            "--after",
            str(args.after.resolve()),
            "--out",
            str(folder.resolve()),
            *options,
        ],
        check=True,
    )
    summaries = list(folder.rglob("summary.json"))
    if len(summaries) != 1:
        raise ValueError(f"Expected one {kind} summary in {folder}")
    summary = summaries[0]
    workbook = summary.with_name(f"{kind}s_comparison.xlsx")
    if not workbook.is_file():
        raise FileNotFoundError(workbook)
    data = json.loads(summary.read_text(encoding="utf-8-sig"))
    return data, workbook.relative_to(args.out)


def main() -> int:
    """Run both checks and publish the review only when both succeed."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "after", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--primary-stop-key", choices=("stop_id", "stop_code"), default="stop_id")
    parser.add_argument(
        "--weekday",
        choices=("monday", "tuesday", "wednesday", "thursday", "friday"),
        default="wednesday",
    )
    args = parser.parse_args()
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        if any(args.out.iterdir()):
            parser.error("Choose an empty output folder to avoid mixing runs.")
        stops, stop_book = compare(
            "stop", args, "--scope", "all_stops", "--route-context",
            "--primary-stop-key", args.primary_stop_key,
        )
        routes, route_book = compare("route", args, "--weekday", args.weekday)
        report = f"""# Pre-service change review

Before `{args.before.resolve()}` ({routes['before_date_range']})
After `{args.after.resolve()}` ({routes['after_date_range']})

## Stop inventory by {args.primary_stop_key}

- Removed {stops['removed_from_scope_count']}
- Added {stops['added_to_scope_count']}
- Modified {stops['modified_count']}
- Review only {stops['review_only_count']}

[Inspect stop details]({stop_book.as_posix()}) for route context.
A retained stop can still lose service. Inventory changes do not measure riders affected.

## Routes and {args.weekday.title()} schedules

- Eliminated {routes['eliminated_count']}
- Added {routes['added_count']}
- Rekeyed {routes['rekeyed_count']}
- Major alignment changes {routes['alignment_major_count']}
- Major schedule changes {routes['schedule_major_count']}

[Inspect route details]({route_book.as_posix()}) for minor changes and other flags.
Categories can overlap. Verify both feeds cover the full network before acting on losses.
"""
        (args.out / "review.md").write_text(report, encoding="utf-8")
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as exc:
        parser.exit(1, f"Pre-check incomplete. See tool logs in {args.out}. {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
