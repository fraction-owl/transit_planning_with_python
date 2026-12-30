"""Audit scheduled connections on a vehicle block using GTFS and TIDES.

Inputs
------
One fixed-schedule GTFS folder or zip, the block ID as text, and TIDES
trips_performed and stop_visits (CSV or Parquet). Use local timestamps.

Outputs
-------
One CSV row per consecutive GTFS pair on active service dates within the
TIDES date span, including missing observations. Outside the feed calendar
we show observed TIDES neighbors separately as unverified candidates.
Compare stop arrival/departure with trip end/start and the next timepoint.
The two TIDES tables can originate from the same AVL system.

Limitations
-----------
Audit one block and one schedule version at a time. Supply the historical
feed to verify earlier dates. Unobserved work can separate TIDES-only trips.
Require the same terminal ID within each source, allowing the two sources
to use different stop codes. Elapsed time does not establish operator activity.

Typical usage
-------------
python block_turnarounds_from_tides.py --gtfs feed.zip --block-id 0123
    --trips-performed trips_performed.parquet --stop-visits stop_visits.parquet
    --output-dir results --late-min 6
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Generator, List, Literal, Optional, Sequence

import pandas as pd

# CONFIGURATION
# === BEGIN CONFIG ===
GTFS_PATH = ""  # GTFS folder or zip
TRIPS_PERFORMED_PATH = ""
STOP_VISITS_PATH = ""
BLOCK_ID = ""
OUTPUT_DIR = "results"
OUTPUT_FILENAME = "block_turnarounds.csv"
LATE_MIN = 6.0  # Inclusive upper bound. Accept early terminal arrivals.
REQUIRE_RUN_LOG: bool = True
# === END CONFIG ===

# A stable schema keeps an all-missing day readable by the same downstream code.
REPORT_COLUMNS = (
    "service_date block_id source inbound_route outbound_route inbound_id outbound_id "
    "scheduled_start due_in due_out scheduled_gap_min in_records out_records status terminal "
    "same_operator arrival departure arrival_delay_min departure_delay_min remaining_min "
    "elapsed_min excess_over_schedule_min arrival_on_time late_return flagged trip_end "
    "trip_start trip_gap_min trip_end_delay_min trip_start_delay_min trip_flagged "
    "origin_arrival next_stop next_due next_arrival next_delay_min"
).split()


# Canonical copies from utils/cli_helpers.py, run_log.py, gtfs_helpers.py, calendar_helpers.py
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


def expand_service_active_dates(
    calendar_df: Optional[pd.DataFrame],
    calendar_dates_df: Optional[pd.DataFrame] = None,
    max_days_per_service: int = 1830,
    today: Optional[dt.date] = None,
) -> dict[str, set[dt.date]]:
    """Expand each service_id into its real set of active calendar dates.

    Builds the base date set from each ``calendar.txt`` row (day-of-week
    pattern × ``start_date``–``end_date`` range), then applies
    ``calendar_dates.txt`` exceptions (``exception_type`` 1 adds a date,
    2 removes it). Handles calendar_dates-only feeds (*calendar_df* empty or
    ``None``), redundant additions, and fully negated base patterns — the
    returned sets reflect only the dates a service truly operates.

    Rows with unparseable or reversed dates are skipped with a warning.
    A date range longer than *max_days_per_service* (a common placeholder
    pattern, e.g. 2000–2099) is clamped to a window of that length centred
    on *today* and logged, so expansion stays fast and downstream per-year
    statistics stay meaningful.

    Args:
        calendar_df: Parsed ``calendar.txt``, or ``None`` if the feed has
            none. Expected columns: ``service_id``, the seven day-of-week
            flags, ``start_date``, ``end_date``.
        calendar_dates_df: Parsed ``calendar_dates.txt`` or ``None``.
            Expected columns: ``service_id``, ``date``, ``exception_type``.
        max_days_per_service: Longest date range expanded per service before
            clamping kicks in. The default (1830 ≈ 5 years) is far beyond
            any real service span but well short of placeholder ranges.
        today: Anchor date for clamping oversized ranges. Defaults to the
            current date; pass a fixed date for deterministic tests.

    Returns:
        Mapping of ``service_id`` (as ``str``) to the set of dates the
        service operates. Services whose dates never parse map to an empty
        set rather than being dropped, so callers can report them.

    Raises:
        ValueError: If *calendar_df* is provided but lacks ``service_id``,
            ``start_date``, or ``end_date`` columns.
    """
    day_cols = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    anchor = dt.date.today() if today is None else today
    active: dict[str, set[dt.date]] = {}

    if calendar_df is not None and not calendar_df.empty:
        required = {"service_id", "start_date", "end_date"}
        missing = required - set(calendar_df.columns)
        if missing:
            raise ValueError(f"calendar.txt is missing required column(s): {sorted(missing)}")
        for _, row in calendar_df.iterrows():
            sid = str(row["service_id"]).strip()
            try:
                start = dt.datetime.strptime(str(row["start_date"]).strip(), "%Y%m%d").date()
                end = dt.datetime.strptime(str(row["end_date"]).strip(), "%Y%m%d").date()
            except ValueError:
                logging.warning("Service %s: unparseable start/end date — skipping row.", sid)
                active.setdefault(sid, set())
                continue
            if end < start:
                logging.warning(
                    "Service %s: end_date %s precedes start_date %s — skipping row.",
                    sid,
                    end,
                    start,
                )
                active.setdefault(sid, set())
                continue
            if (end - start).days + 1 > max_days_per_service:
                half = max_days_per_service // 2
                clamped_start = max(start, anchor - dt.timedelta(days=half))
                clamped_end = min(end, anchor + dt.timedelta(days=half))
                logging.warning(
                    "Service %s: date range %s–%s looks like a placeholder; "
                    "clamping expansion to %s–%s.",
                    sid,
                    start,
                    end,
                    clamped_start,
                    clamped_end,
                )
                start, end = clamped_start, clamped_end
            pattern = [str(row.get(c, "0")).strip() == "1" for c in day_cols]
            dates = active.setdefault(sid, set())
            d = start
            while d <= end:
                if pattern[d.weekday()]:
                    dates.add(d)
                d += dt.timedelta(days=1)

    if calendar_dates_df is not None and not calendar_dates_df.empty:
        bad_rows = 0
        for _, row in calendar_dates_df.iterrows():
            sid = str(row["service_id"]).strip()
            try:
                d = dt.datetime.strptime(str(row["date"]).strip(), "%Y%m%d").date()
            except ValueError:
                bad_rows += 1
                continue
            etype = str(row.get("exception_type", "")).strip()
            dates = active.setdefault(sid, set())
            if etype == "1":
                dates.add(d)
            elif etype == "2":
                dates.discard(d)
            else:
                bad_rows += 1
        if bad_rows:
            logging.warning(
                "calendar_dates.txt: skipped %d row(s) with unparseable date/exception_type.",
                bad_rows,
            )

    return active


def block_schedule(feed: Path, block: str) -> tuple[pd.DataFrame, dict, dt.date, dt.date]:
    """Read every route on the block before ordering or matching its trips."""

    def table(name: str, optional: bool = False) -> pd.DataFrame:
        try:
            with open_gtfs_file(feed, name + ".txt") as handle:
                return pd.read_csv(handle, dtype=str, keep_default_na=False)
        except FileNotFoundError:
            if not optional:
                raise
            return pd.DataFrame()

    trips = table("trips")
    trips = trips.loc[trips.block_id == block, ["service_id", "route_id", "trip_id"]]
    if trips.empty or trips.trip_id.eq("").any() or trips.trip_id.duplicated().any():
        raise ValueError("Block missing in GTFS or duplicated trip_id")
    freq = table("frequencies", True)
    if not freq.empty and freq.trip_id.isin(trips.trip_id).any():
        raise ValueError("Frequency-based blocks are not supported")
    with open_gtfs_file(feed, "stop_times.txt") as stream:
        stops = pd.concat(
            chunk[chunk.trip_id.isin(trips.trip_id)]
            for chunk in pd.read_csv(
                stream,
                dtype=str,
                keep_default_na=False,
                chunksize=100000,
                usecols=lambda c: (
                    c in {"trip_id", "stop_id", "arrival_time", "departure_time", "stop_sequence"}
                ),
            )
        )
    stops["seq"] = pd.to_numeric(stops.stop_sequence)
    if stops.seq.isna().any() or stops.duplicated(["trip_id", "seq"]).any():
        raise ValueError("Missing or duplicate stop sequence on GTFS block")
    stops = stops.sort_values("seq")
    for keep, time, role in [("first", "departure_time", "start"), ("last", "arrival_time", "end")]:
        endpoint = stops.drop_duplicates("trip_id", keep=keep).set_index("trip_id")
        trips[role] = pd.to_timedelta(trips.trip_id.map(endpoint[time]))
        trips[role + "_stop"] = trips.trip_id.map(endpoint.stop_id)
    if trips.isna().any().any() or trips.end.lt(trips.start).any():
        raise ValueError("Missing or reversed GTFS endpoint times")
    calendar = table("calendar", True)
    exceptions = table("calendar_dates", True)
    active = expand_service_active_dates(calendar, exceptions)
    # Include removed service days at either edge of the calendar. They must
    # never be reinterpreted as dates outside the feed with TIDES-only work.
    days = set()
    for frame, field in [(calendar, "start_date"), (calendar, "end_date"), (exceptions, "date")]:
        if not frame.empty:
            days.update(pd.to_datetime(frame[field], format="%Y%m%d").dt.date)
    if not days or not set(trips.service_id).issubset(active):
        raise ValueError("Missing service calendar for block")
    info = table("feed_info", True)

    def bound(col: str, default: dt.date) -> dt.date:
        if not info.empty and col in info and info[col].iloc[0]:
            return dt.datetime.strptime(info[col].iloc[0], "%Y%m%d").date()
        return default

    return (
        trips.sort_values("start"),
        active,
        bound("feed_start_date", min(days)),
        bound("feed_end_date", max(days)),
    )


def read_tides(path: Path) -> pd.DataFrame:
    """Preserve text identifiers and interpret ISO timestamps as local clock times."""
    data = (
        pd.read_parquet(path)
        if path.suffix.lower() == ".parquet"
        else pd.read_csv(path, dtype=str, keep_default_na=False)
    )
    for key in data.columns:
        if key.endswith("_id") or key in ("trip_id_performed", "trip_id_scheduled"):
            data[key] = data[key].astype("string").fillna("").str.strip()
        elif key.startswith(("actual_", "schedule_")) and key.endswith(("_time", "_start", "_end")):
            local = data[key].astype("string").str.replace(r"(?:Z|[+-]\d\d:\d\d)$", "", regex=True)
            data[key] = pd.to_datetime(local, errors="coerce", format="ISO8601")
    data["service_date"] = pd.to_datetime(data.service_date.astype(str)).dt.date
    if "schedule_relationship" in data:
        data = data[data.schedule_relationship.str.strip().str.lower().eq("scheduled")]
    return data


def endpoints(trips: pd.DataFrame, visits: pd.DataFrame) -> pd.DataFrame:
    """Attach only unique scheduled terminal events on the same performed trip."""
    keys = ["service_date", "trip_id_performed"]
    if trips.duplicated(keys).any() or trips.trip_id_performed.eq("").any():
        raise ValueError("Missing or duplicated performed trip key")
    if "operator_id" not in trips:
        trips = trips.assign(operator_id="")
    events = visits.merge(
        trips[keys + ["vehicle_id", "schedule_trip_start", "schedule_trip_end"]],
        on=keys + ["vehicle_id"],
        validate="many_to_one",
    )
    events["seq"] = pd.to_numeric(events.trip_stop_sequence)
    if events.seq.isna().any() or events.duplicated(keys + ["seq"]).any():
        raise ValueError("Missing or duplicate stop sequence in TIDES")
    events = events.sort_values("seq")
    keep: Literal["first", "last"]
    for role, event, keep in (("start", "departure", "first"), ("end", "arrival", "last")):
        edge = events.drop_duplicates(keys, keep=keep)
        edge = edge[edge["schedule_" + event + "_time"].eq(edge["schedule_trip_" + role])]
        names = {"stop_id": role + "_stop", "actual_" + event + "_time": event}
        if role == "start":
            names["actual_arrival_time"] = "origin_arrival"
            if "timepoint" in events:
                points = events[events.timepoint.astype(str).str.lower().isin(["true", "1"])]
            else:
                points = events
            downstream = points.merge(edge[keys + ["seq"]], on=keys, suffixes=("", "_origin"))
            downstream = downstream[downstream.seq > downstream.seq_origin].drop_duplicates(keys)
            cols = {
                "stop_id": "next_stop",
                "schedule_arrival_time": "next_due",
                "actual_arrival_time": "next_arrival",
            }
            trips = trips.merge(
                downstream[keys + list(cols)].rename(columns=cols), on=keys, how="left"
            )
        trips = trips.merge(edge[keys + list(names)].rename(columns=names), on=keys, how="left")
    return trips


def minutes(a: pd.Timestamp, b: pd.Timestamp) -> float:
    """Return signed elapsed minutes without rounding before threshold checks."""
    return (a - b).total_seconds() / 60


def compare(row: dict, left: pd.DataFrame, right: pd.DataFrame, late: float) -> None:
    """Keep ambiguous, missing and changed-vehicle pairs out of timing calculations."""
    row.update(in_records=len(left), out_records=len(right))
    if left.empty or right.empty:
        row["status"] = "missing_trip"
        return
    if "trip_type" in left and any(
        not part.trip_type.str.strip().str.lower().eq("in service").all() for part in (left, right)
    ):
        row["status"] = "non_revenue"
        return
    arriving = left[left.arrival.notna() & left.vehicle_id.ne("")]
    departing = right[right.departure.notna() & right.vehicle_id.ne("")]
    if arriving.empty or departing.empty:
        row["status"] = "missing_event_or_vehicle"
        return
    if len(arriving) != 1 or len(departing) != 1:
        row["status"] = "ambiguous_events"
        return
    a, b = arriving.iloc[0], departing.iloc[0]
    if a.vehicle_id != b.vehicle_id:
        row["status"] = "vehicle_change"
        return
    if not a.end_stop or a.end_stop != b.start_stop:
        row["status"] = "different_terminal"
        return
    if b.departure < a.arrival:
        row["status"] = "reversed_events"
        return
    arrival = minutes(a.arrival, a.end)
    departure = minutes(b.departure, b.start)
    end = minutes(a.actual_trip_end, a.end)
    start = minutes(b.actual_trip_start, b.start)
    gap = minutes(b.actual_trip_start, a.actual_trip_end)
    row.update(
        status="matched",
        terminal=a.end_stop,
        same_operator=(a.operator_id == b.operator_id if a.operator_id and b.operator_id else None),
        arrival=a.arrival,
        departure=b.departure,
        arrival_delay_min=arrival,
        departure_delay_min=departure,
        remaining_min=minutes(b.start, a.arrival),
        elapsed_min=minutes(b.departure, a.arrival),
        excess_over_schedule_min=minutes(b.departure, a.arrival) - row["scheduled_gap_min"],
        arrival_on_time=arrival <= late,
        late_return=departure > late,
        flagged=arrival <= late and departure > late,
        trip_end=a.actual_trip_end,
        trip_start=b.actual_trip_start,
        trip_gap_min=gap,
        trip_end_delay_min=end,
        trip_start_delay_min=start,
        trip_flagged=(end <= late and start > late if pd.notna(gap) and gap >= 0 else None),
        origin_arrival=b.origin_arrival,
        next_stop=b.next_stop,
        next_due=b.next_due,
        next_arrival=b.next_arrival,
        next_delay_min=minutes(b.next_arrival, b.next_due),
    )


def audit(
    feed: Path, block: str, trips: pd.DataFrame, visits: pd.DataFrame, late: float
) -> pd.DataFrame:
    """Use the full active GTFS sequence and distinguish out-of-feed observations."""
    schedule, active, first, last = block_schedule(feed, block)
    if trips.empty:
        raise ValueError("No scheduled TIDES service records")
    start_day, end_day = trips.service_date.min(), trips.service_date.max()
    selected = trips[trips.block_id.eq(block)]
    if selected.empty:
        raise ValueError("No TIDES trips found on this block")
    observed = endpoints(selected, visits)
    observed = observed.rename(
        columns={
            "trip_id_scheduled": "trip_id",
            "schedule_trip_start": "start",
            "schedule_trip_end": "end",
        }
    )
    rows = []
    groups = {day: group for day, group in observed.groupby("service_date")}
    for offset in range((end_day - start_day).days + 1):
        day = start_day + dt.timedelta(days=offset)
        actual = groups.get(day, observed.iloc[:0])
        covered = first <= day <= last
        if covered:
            expected = schedule[schedule.service_id.map(lambda sid, d=day: d in active[sid])].copy()
            for col in ["start", "end"]:
                expected[col] = pd.Timestamp(day) + expected[col]
        else:
            expected = (
                actual.dropna(subset=["start", "end"])
                .drop_duplicates(["trip_id", "route_id", "start", "end"])
                .sort_values("start")
            )
        if len(expected) < 2:
            if len(actual) and covered:
                logging.warning("%s: fewer than two active GTFS trips for observed block", day)
            continue
        records = list(expected.itertuples(index=False))
        links = ["trip_id", "route_id", "start", "end"]
        slots = [
            actual[(actual[links] == [getattr(trip, k) for k in links]).all(axis=1)]
            for trip in records
        ]
        gaps = (expected["start"].shift(-1) - expected["end"]).dt.total_seconds() / 60
        overlap = gaps.lt(0).any()
        for i, (a, b) in enumerate(zip(records, records[1:])):
            row = dict(
                service_date=day,
                block_id=block,
                source="GTFS" if covered else "TIDES_only",
                inbound_route=a.route_id,
                outbound_route=b.route_id,
                inbound_id=a.trip_id,
                outbound_id=b.trip_id,
                scheduled_start=a.start,
                due_in=a.end,
                due_out=b.start,
                scheduled_gap_min=gaps.iloc[i],
            )
            if overlap:
                row["status"] = "overlapping_schedule"
            elif covered and actual.start.between(a.start, b.start, inclusive="neither").any():
                # A deadhead or other vehicle work may not be in public GTFS.
                row["status"] = "intervening_tides_trip"
            elif covered and (not a.end_stop or a.end_stop != b.start_stop):
                row["status"] = "different_gtfs_terminal"
            else:
                compare(row, slots[i], slots[i + 1], late)
            rows.append(row)
    if not rows:
        raise ValueError("No adjacent trips found. Check the feed, dates and block ID.")
    return pd.DataFrame.from_records(rows, columns=REPORT_COLUMNS)


def build_arg_parser() -> argparse.ArgumentParser:
    """Expose file paths, target block and late threshold to shell callers."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--gtfs", default=GTFS_PATH, help="GTFS folder or zip")
    parser.add_argument("--trips-performed", default=TRIPS_PERFORMED_PATH, help="CSV or Parquet")
    parser.add_argument("--stop-visits", default=STOP_VISITS_PATH, help="CSV or Parquet")
    parser.add_argument("--block-id", default=BLOCK_ID, help="Exact GTFS/TIDES block ID")
    parser.add_argument("--late-min", type=float, default=LATE_MIN, help="Inclusive lateness limit")
    parser.add_argument("--output-dir", default=OUTPUT_DIR, help="Report folder")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Write the daily connection audit and reproducibility log."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = build_arg_parser().parse_args(notebook_safe_argv(argv))
    if not all(
        [args.gtfs, args.trips_performed, args.stop_visits, args.block_id, args.output_dir]
    ) or not (0 <= args.late_min < float("inf")):
        logging.error(
            "Supply GTFS, both TIDES files, block ID, output folder and a valid late limit."
        )
        return 2
    try:
        table = audit(
            Path(args.gtfs),
            args.block_id,
            read_tides(Path(args.trips_performed)),
            read_tides(Path(args.stop_visits)),
            args.late_min,
        )
        path = Path(args.output_dir) / OUTPUT_FILENAME
        log = path.with_name(path.stem + "_runlog.txt")
        if {path.resolve(), log.resolve()}.intersection(
            Path(x).resolve() for x in (args.trips_performed, args.stop_visits, args.gtfs)
        ):
            raise ValueError("Choose an output folder separate from inputs")
        path.parent.mkdir(exist_ok=True, parents=True)
        source = Path(__file__).resolve()
        try:
            log.write_text(
                f"{dt.datetime.now().isoformat()}\n{source}\n{extract_config_block(source)}\n"
                f"Effective settings: {vars(args)}\n{table.status.value_counts()}\n",
                encoding="utf-8",
            )
        except OSError:
            if REQUIRE_RUN_LOG:
                raise
            logging.warning("Could not write run log")
        table.to_csv(path, index=False)
        logging.info("Audit completed successfully. Wrote %d connections to %s", len(table), path)
        return 0
    except (
        ValueError,
        KeyError,
        OSError,
        AttributeError,
        ImportError,
        TypeError,
        zipfile.BadZipFile,
    ) as exc:
        logging.error("Check feed, TIDES columns and paths: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
