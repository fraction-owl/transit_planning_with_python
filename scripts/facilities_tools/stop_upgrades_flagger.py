"""Flag stops needing amenity upgrades using ridership thresholds and amenity data.

This script reads stop-level ridership and amenity information from one or
(optionally) two files, each an Excel workbook or a CSV. It normalizes and
(optionally) aggregates duplicate STOP_IDs, then computes boolean "FLAG_*"
columns to highlight where usage warrants an upgrade but the amenity is missing.

Amenity values are read as Y/N (Yes/No and True/False are also accepted, as
are counts: above zero means present, zero means absent). Where both files
carry an amenity, the amenity file wins and the ridership file fills
its blanks. Values neither source supplies are reported as UNKNOWN; a stop at
or above a threshold with an UNKNOWN amenity gets a "REVIEW_*" column instead
of a flag. Stop IDs are trimmed and a trailing ".0" is removed ("1257.0"
matches "1257"); rows with a blank stop ID are dropped, and duplicate amenity
records for one stop are collapsed (Y if any record says Y) before joining.
The log reports how many stops in each file have no match in the other.
Thousands separators in ridership ("1,250") are removed; other non-numeric
values are logged and counted as zero. Set ``AMENITIES_PATH = None`` to use
the ridership file alone.

``AMENITIES_PATH`` may also be the proposed GTFS stop_amenities.txt
(experimental; google/transit issue #608), or set it to None and give
``GTFS_PATH`` a feed that contains one. Statuses are decoded before the Y/N
cleanup: 1 present, 2 absent, 3 nearby and 0 or blank unknown. Nearby asks for
review and keeps its status. GTFS seating fills the legacy BENCH field as a
compatibility proxy; the proposal lists seating, not benches. A boarding pad
comes only from local data. Stops in the inventory without ridership are
listed but never flagged. ``STANDARDS_PATH`` reads optional thresholds;
``RIDERSHIP_METRIC`` must match their ridership_metric.

Ridership is one stop-level average per stop in the thresholds' units, such
as average weekday boardings: from APC, a signup or ridecheck summary, or
another agency average. APC is not required. Aggregate finer data upstream.
Monthly totals, such as NTD figures, are never compared with the thresholds.

Outputs
-------
Both files are written to ``OUTPUT_FOLDER``:

    stops_needing_improvement.xlsx:
        Raw Data – Unmodified import of the ridership file.
        All Flags – Every stop plus boolean flag and review columns for each
        amenity and NEEDS_IMPROVEMENT / NEEDS_REVIEW summary flags.
        Shelter / Bench / TrashCan / Pad – One sheet per amenity, listing only
        the stops that require that specific upgrade.
        Needs Review – Stops at or above a threshold whose amenity is UNKNOWN.
        Standards – Each threshold and metric in effect and where it came from.
        Inventory Issues / Missing Ridership – stop_amenities.txt only.
    stops_needing_improvement.txt: A concise summary of flagged and review
    stops by category, followed by a detailed, human-readable list of each.

Typical use-cases include batch reviews of bus-stop needs based on ArcGIS
outputs, planning reports, or independently maintained amenity inventories.

Typical usage
-------------
Update the paths in the CONFIGURATION section and run from a shell or a
Jupyter notebook.
"""

from __future__ import annotations

import copy
import csv
import difflib
import io
import logging
import math
import os
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Ridership source: an Excel workbook (.xlsx/.xls) or a CSV
RIDERSHIP_PATH: Path = Path(r"Your\File\Path\To\STOP_USAGE_(BY_STOP_ID).xlsx")
RIDERSHIP_SHEET: int | str = 0  # worksheet name or index; ignored for CSV
# Output folder (Excel + TXT will be written here)
OUTPUT_FOLDER: Path = Path(r"Your\Folder\Path\To\Output")

# Fields in ridership file. RIDERSHIP_FIELD is a stop-level average in the
# units of the thresholds below, one row per stop. Any source works: an
# APC-derived average, a signup or ridecheck summary, or another agency
# average. APC is not required. Aggregate finer data upstream. Duplicate stop
# rows are summed (AGGREGATE_BY_STOP), which is right only when the rows split
# one stop's average, for example by route.
RIDERSHIP_FIELD: str = "XBOARDINGS"
STOP_ID_FIELD: str = "STOP_ID"

# What RIDERSHIP_FIELD holds, e.g. "average_weekday_boardings". When set, or
# when STANDARDS_PATH supplies any value, it must equal the thresholds'
# ridership_metric, so monthly totals are never compared with daily
# thresholds. None (with no standards file) compares the field as is.
RIDERSHIP_METRIC: str | None = None

# Amenity thresholds and fields (must match column names after standardisation)
AMENITIES: Dict[str, Dict[str, Any]] = {
    "Shelter": {"field": "SHELTER", "thresh": 25},
    "Bench": {"field": "BENCH", "thresh": 10},
    "TrashCan": {"field": "TRASHCAN", "thresh": 10},
    "Pad": {"field": "PAD", "thresh": 1},
}
THRESHOLD_METRIC: str = "average_weekday_boardings"  # the units of the thresholds above

# Optional agency standards file (see planning_settings_example/
# stop_improvement_standards.txt). Missing, empty or comment-only keeps the
# thresholds above; a partial file overrides only the keys it supplies. None skips it.
STANDARDS_PATH: Path | None = None
# Standards keys -> AMENITIES entries they override. The pad has no key.
STANDARD_KEYS: Dict[str, str] = {
    "shelter_min_boardings": "Shelter",
    "seating_min_boardings": "Bench",
    "waste_containers_min_boardings": "TrashCan",
}

# Aggregation behaviour: True | False | "auto"
AGGREGATE_BY_STOP: bool | str = "auto"

# -----------------------------------------------------------------------------
# OPTIONAL SECOND FILE – AMENITY DETAILS
# -----------------------------------------------------------------------------

# An Excel workbook (.xlsx/.xls) or a CSV with one row per stop, or the
# proposed GTFS stop_amenities.txt (recognised by its stop_id, amenity_type
# and amenity_status columns; needs GTFS_PATH). Set to None to skip it and use
# only the ridership file, or to read stop_amenities.txt from GTFS_PATH.
AMENITIES_PATH: Path | None = Path(r"Your\File\Path\To\bus_stop_amenities.xlsx")
AMENITIES_SHEET: int | str = 0  # worksheet name or index; ignored for CSV
# Column in a one-row-per-stop file, or for stop_amenities.txt the stops.txt
# field (stop_code or stop_id) that STOP_ID_FIELD holds.
AMENITY_JOIN_FIELD: str = "stop_code"

# Optional GTFS feed folder or .zip. Needed for stop_amenities.txt: stop IDs
# are checked against stops.txt and station records apply to child stops.
# None keeps the original behaviour.
GTFS_PATH: Path | None = None
# Proposed GTFS amenity_type -> amenity field. "seating" fills the legacy
# BENCH field as a compatibility proxy: the proposal lists seating, not benches.
GTFS_AMENITY_FIELDS: Dict[str, str] = {
    "shelter": "SHELTER",
    "seating": "BENCH",
    "waste-containers": "TRASHCAN",
}
TXT_LOG_PATH: Path = OUTPUT_FOLDER / "stops_needing_improvement.txt"

LOG_LEVEL: int = logging.INFO  # DEBUG / INFO / WARNING / ERROR

# -----------------------------------------------------------------------------
# AMENITY FIELD MAPPINGS
# -----------------------------------------------------------------------------

_AMENITY_ALIASES: Dict[str, str] = {
    "bus_shelte": "SHELTER",
    "bus_shelter": "SHELTER",
    "pad": "PAD",
    "bench": "BENCH",
    "trash_can": "TRASHCAN",
    "trashcan": "TRASHCAN",
}

# Recognised amenity values (compared after strip + uppercase). Counts are also
# accepted: above zero is present, zero is absent. Blank cells and anything
# unrecognised (including negative counts) are treated as unknown, not absent.
_PRESENT_VALUES = frozenset({"Y", "YES", "TRUE", "T", "1", "1.0"})
_ABSENT_VALUES = frozenset({"N", "NO", "FALSE", "F", "0", "0.0"})
UNKNOWN_VALUE: str = "UNKNOWN"

# === END CONFIG ===

# =============================================================================
# REUSABLE HELPERS (copied from utils/gtfs_helpers.py)
# =============================================================================


def load_gtfs_data(
    gtfs_path: str,
    files: Optional[Sequence[str]] = None,
    dtype: str | type[str] | Mapping[str, Any] = str,
    logger: Optional[logging.Logger] = None,
) -> dict[str, pd.DataFrame]:
    """Load one or more GTFS text files into memory.

    Args:
        gtfs_path: Absolute or relative path to the folder containing the
            GTFS feed, or to a ``.zip`` archive of it — the form GTFS
            producers and most open-data portals distribute feeds in. Zip
            members may sit at the archive root or nested one level inside
            a single wrapper folder; both layouts are handled.
        files: Explicit sequence of file names to load. If ``None``,
            the standard 13 GTFS text files are attempted.
        dtype: Value forwarded to :pyfunc:`pandas.read_csv(dtype=…)` to
            control column dtypes. Supply a mapping for per-column dtypes.
        logger: Logger for progress messages. Defaults to this module's
            logger (``logging.getLogger(__name__)``) rather than the root
            logger, so callers keep control of handler configuration.

    Returns:
        Mapping of file stem → :class:`pandas.DataFrame`; for example,
        ``data["trips"]`` holds the parsed *trips.txt* table.

    Raises:
        OSError: Path missing, one of *files* not present in the feed, or
            an OS-level failure while reading a file.
        ValueError: *gtfs_path* is neither a directory nor a valid ``.zip``
            file, a requested file matches more than one location inside
            the zip, a file is empty, or the CSV parser fails.

    Notes:
        All columns default to ``str`` to avoid pandas’ type-inference
        pitfalls (e.g. leading zeros in IDs).
    """
    log = logger if logger is not None else logging.getLogger(__name__)

    if not os.path.exists(gtfs_path):
        raise OSError(f"The path '{gtfs_path}' does not exist.")

    if files is None:
        files = (
            "agency.txt",
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
            "calendar.txt",
            "calendar_dates.txt",
            "fare_attributes.txt",
            "fare_rules.txt",
            "feed_info.txt",
            "frequencies.txt",
            "shapes.txt",
            "transfers.txt",
        )

    is_zip = os.path.isfile(gtfs_path) and gtfs_path.lower().endswith(".zip")
    if not is_zip and not os.path.isdir(gtfs_path):
        raise ValueError(f"'{gtfs_path}' is neither a directory nor a .zip file.")

    archive: zipfile.ZipFile | None = None
    members_by_name: dict[str, list[str]] = {}
    if is_zip:
        try:
            archive = zipfile.ZipFile(gtfs_path)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"'{gtfs_path}' is not a valid zip archive.") from exc
        for name in archive.namelist():
            members_by_name.setdefault(os.path.basename(name), []).append(name)

    try:
        missing: list[str] = []
        ambiguous: list[str] = []
        resolved: dict[str, str] = {}
        for file_name in files:
            if archive is None:
                if not os.path.exists(os.path.join(gtfs_path, file_name)):
                    missing.append(file_name)
                continue
            candidates = members_by_name.get(file_name, [])
            if not candidates:
                missing.append(file_name)
            elif len(candidates) > 1:
                ambiguous.append(file_name)
            else:
                resolved[file_name] = candidates[0]

        if ambiguous:
            raise ValueError(
                f"Ambiguous GTFS files in '{gtfs_path}' (found in multiple "
                f"locations): {', '.join(ambiguous)}"
            )
        if missing:
            raise OSError(f"Missing GTFS files in '{gtfs_path}': {', '.join(missing)}")

        data: dict[str, pd.DataFrame] = {}
        for file_name in files:
            key = file_name.replace(".txt", "")
            try:
                if archive is None:
                    df = pd.read_csv(
                        os.path.join(gtfs_path, file_name), dtype=dtype, low_memory=False
                    )
                else:
                    with archive.open(resolved[file_name]) as handle:
                        df = pd.read_csv(handle, dtype=dtype, low_memory=False)
                data[key] = df
                log.info("Loaded %s (%d records).", file_name, len(df))

            except pd.errors.EmptyDataError as exc:
                raise ValueError(f"File '{file_name}' in '{gtfs_path}' is empty.") from exc

            except pd.errors.ParserError as exc:
                raise ValueError(f"Parser error in '{file_name}' in '{gtfs_path}': {exc}") from exc

        return data
    finally:
        if archive is not None:
            archive.close()


# =============================================================================
# REUSABLE HELPERS (copied from utils/stop_amenities_helpers.py)
# =============================================================================


# amenity_type values the proposal currently lists, in its order (MobilityData/gtfs
# issue #608, issue body read December 18, 2026). The proposal calls the list a
# sample that is still under discussion. Any other value is kept and reported as
# unknown_amenity_type. Update this list as the proposal changes.
RECOGNIZED_AMENITY_TYPES: Tuple[str, ...] = (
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
)


def locate_stop_amenities(
    explicit_path: Optional[Path], gtfs_path: Optional[Path]
) -> Tuple[str, Optional[Path], str]:
    """Choose the stop amenity inventory and tell which layout it uses.

    An explicit file takes precedence. A CSV or ``.txt`` file whose header
    names ``stop_id``, ``amenity_type`` and ``amenity_status`` uses the
    proposed long layout. Any other explicit file, including an Excel
    workbook, is a legacy wide table with one row per stop. Without an
    explicit file, ``stop_amenities.txt`` inside the GTFS folder or ``.zip``
    (at the root or in one wrapper folder) is used. The choice is logged.

    Args:
        explicit_path: A separately supplied inventory, or ``None``. A path
            that does not exist is logged and skipped.
        gtfs_path: The GTFS feed folder or ``.zip``, or ``None``.

    Returns:
        ``(layout, path, label)``. *layout* is ``"long"``, ``"wide"`` or
        ``""`` when no inventory was found. *path* is the file or feed to read.
        *label* describes the source for logs and reports.

    Raises:
        ValueError: The GTFS ``.zip`` is unreadable or holds more than one
            ``stop_amenities.txt``.
    """
    if explicit_path is not None:
        explicit = Path(explicit_path)
        if explicit.is_file():
            layout = "wide"
            if explicit.suffix.lower() not in (".xlsx", ".xlsm", ".xls"):
                with explicit.open(encoding="utf-8-sig", newline="") as handle:
                    header = {h.strip() for h in next(csv.reader(handle), [])}
                if {"stop_id", "amenity_type", "amenity_status"} <= header:
                    layout = "long"
            kind = "proposed GTFS stop_amenities layout" if layout == "long" else "one row per stop"
            label = f"{explicit} ({kind})"
            logging.info("Stop amenity inventory: %s", label)
            return layout, explicit, label
        logging.warning("Stop amenity file '%s' was not found.", explicit)
    if gtfs_path is not None:
        feed = Path(gtfs_path)
        found = False
        if feed.is_dir():
            found = (feed / "stop_amenities.txt").is_file()
        elif feed.is_file() and feed.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(feed) as archive:
                    members = [
                        m
                        for m in archive.namelist()
                        if m.split("/")[-1] == "stop_amenities.txt" and "__MACOSX/" not in m
                    ]
            except zipfile.BadZipFile as exc:
                raise ValueError(f"'{feed}' is not a valid zip archive.") from exc
            if len(members) > 1:
                raise ValueError(
                    f"'{feed}' holds {len(members)} copies of stop_amenities.txt. Keep one."
                )
            found = bool(members)
        if found:
            label = f"stop_amenities.txt in GTFS feed {feed}"
            logging.info("Stop amenity inventory: %s", label)
            return "long", feed, label
    logging.info("No stop amenity inventory found.")
    return "", None, "none"


def read_stop_amenities(path: Path) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Read proposed stop_amenities.txt rows as text, keeping each row's line number.

    Values keep leading zeros and lose only surrounding spaces;
    ``amenity_type`` is lowercased. Rows with the wrong number of fields are
    reported instead of read.

    Args:
        path: The file itself, or a GTFS folder or ``.zip`` that contains
            ``stop_amenities.txt``.

    Returns:
        ``(records, issues)``. *records* has ``line``, ``stop_id``,
        ``amenity_type`` and ``amenity_status``. *issues* has ``line``,
        ``stop_id``, ``amenity_type``, ``amenity_status``, ``issue`` and
        ``detail``.

    Raises:
        ValueError: A required column is missing or the file cannot be read.
    """
    issue_columns = ["line", "stop_id", "amenity_type", "amenity_status", "issue", "detail"]
    required = ["stop_id", "amenity_type", "amenity_status"]
    source = Path(path)
    name = "stop_amenities.txt"
    records: List[Dict[str, Any]] = []
    issues: List[Dict[str, Any]] = []
    try:
        if source.is_dir():
            data = (source / name).read_bytes()
        elif source.suffix.lower() == ".zip":
            with zipfile.ZipFile(source) as archive:
                members = [
                    m
                    for m in archive.namelist()
                    if m.split("/")[-1] == name and "__MACOSX/" not in m
                ]
                if len(members) != 1:
                    raise ValueError(f"'{source}' needs one {name}, found {len(members)}.")
                data = archive.read(members[0])
        else:
            name = source.name
            data = source.read_bytes()
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = [h.strip() for h in reader.fieldnames or []]
        reader.fieldnames = header
        missing = [c for c in required if c not in header]
        if missing:
            raise ValueError(f"{name} lacks required column(s) {missing}. Found {header}.")
        for row in reader:
            if None in row or None in row.values():
                issues.append(
                    {
                        "line": reader.line_num,
                        "stop_id": (row.get("stop_id") or "").strip(),
                        "amenity_type": (row.get("amenity_type") or "").strip().lower(),
                        "amenity_status": (row.get("amenity_status") or "").strip(),
                        "issue": "wrong_column_count",
                        "detail": f"Expected {len(header)} fields. Check commas and quotes.",
                    }
                )
                continue
            records.append(
                {
                    "line": reader.line_num,
                    "stop_id": row["stop_id"].strip(),
                    "amenity_type": row["amenity_type"].strip().lower(),
                    "amenity_status": row["amenity_status"].strip(),
                }
            )
    except (OSError, UnicodeDecodeError, csv.Error, zipfile.BadZipFile) as exc:
        raise ValueError(f"Could not read {name} from '{source}': {exc}") from exc
    return (
        pd.DataFrame(records, columns=["line", *required]),
        pd.DataFrame(issues, columns=issue_columns),
    )


def resolve_stop_amenities(
    records: pd.DataFrame, stops: pd.DataFrame
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Decode statuses, check stop IDs against stops.txt and apply station records.

    Draft ``amenity_status`` codes become ``present`` (1), ``absent`` (2),
    ``nearby`` (3) or ``unknown`` (0 or blank). Any other code is reported
    and read as ``unknown``. A ``stop_id`` missing from stops.txt is reported
    and dropped; the detail names any stop whose ``stop_code`` has that text.
    An ``amenity_type`` outside :data:`RECOGNIZED_AMENITY_TYPES` is reported
    as ``unknown_amenity_type`` but kept as its own type, since the list may
    grow. Repeated ``(stop_id, amenity_type)`` records are reported and
    combined: one status when they agree, ``conflicting`` when they do not.

    A record on a station (``location_type`` 1) applies to each child stop
    (``location_type`` blank or 0). The draft does not say which record wins
    when the child has its own, so neither is preferred: an unknown on one
    side takes the other side's status, matching statuses keep it, and
    different statuses become ``conflicting``. A child's explicit unknown
    replaced by the station's status is reported as
    ``child_unknown_station_used``, and a disagreement as
    ``station_child_conflict``.

    Args:
        records: Output of :func:`read_stop_amenities`.
        stops: stops.txt as text, with ``stop_id`` and optionally
            ``stop_code``, ``location_type`` and ``parent_station``.

    Returns:
        ``(resolved, issues)``. *resolved* has one row per
        ``(stop_id, amenity_type)`` with ``status``, ``raw_status`` (original
        codes, ``|`` between repeats, then ``(station <id>: <codes>)`` when
        both records exist), ``source`` (``stop``, ``station <id>`` or
        ``stop + station <id>``) and ``lines``. *issues* uses the columns of
        :func:`read_stop_amenities`.
    """
    issue_columns = ["line", "stop_id", "amenity_type", "amenity_status", "issue", "detail"]
    out_columns = ["stop_id", "amenity_type", "status", "raw_status", "source", "lines"]
    labels = {"1": "present", "2": "absent", "3": "nearby", "0": "unknown", "": "unknown"}
    issues: List[Dict[str, Any]] = []

    def note(row: Mapping[Any, Any], issue: str, detail: str) -> None:
        issues.append(
            {
                "line": row["line"],
                "stop_id": row["stop_id"],
                "amenity_type": row["amenity_type"],
                "amenity_status": row["amenity_status"],
                "issue": issue,
                "detail": detail,
            }
        )

    def text(column: str) -> pd.Series:
        if column not in stops.columns:
            return pd.Series("", index=stops.index, dtype="object")
        return stops[column].fillna("").astype(str).str.strip()

    stop_ids, codes = text("stop_id"), text("stop_code")
    location, parents = text("location_type"), text("parent_station")
    by_code: Dict[str, List[str]] = {}
    for sid, code in zip(stop_ids, codes):
        if code:
            by_code.setdefault(code, []).append(sid)
    known = set(stop_ids)

    df = records.copy()
    df["status"] = df["amenity_status"].map(labels)
    for row in df[df["status"].isna()].to_dict("records"):
        note(
            row,
            "invalid_status",
            f"amenity_status {row['amenity_status']!r} is not 0, 1, 2, 3 or blank. "
            "Read as unknown for review.",
        )
    df["status"] = df["status"].fillna("unknown")
    unlisted = df["amenity_type"].ne("") & ~df["amenity_type"].isin(RECOGNIZED_AMENITY_TYPES)
    for row in df[unlisted].to_dict("records"):
        close = difflib.get_close_matches(
            row["amenity_type"], RECOGNIZED_AMENITY_TYPES, n=1, cutoff=0.75
        )
        note(
            row,
            "unknown_amenity_type",
            f"amenity_type {row['amenity_type']!r} is not in the proposal's currently "
            "recognized list. It may be an extension, a future value or a typo"
            + (f"; the closest listed type is {close[0]!r}" if close else "")
            + ". Kept as its own amenity.",
        )

    keep = []
    for row in df.to_dict("records"):
        if not row["stop_id"]:
            note(row, "blank_stop_id", "stop_id is required. Row ignored.")
        elif not row["amenity_type"]:
            note(row, "blank_amenity_type", "amenity_type is required. Row ignored.")
        elif row["stop_id"] not in known:
            detail = "stop_id is not in stops.txt. Row ignored."
            if row["stop_id"] in by_code:
                matches = ", ".join(by_code[row["stop_id"]])
                detail += f" It matches the stop_code of {matches}; use stop_id here."
            note(row, "orphan_stop_id", detail)
        else:
            keep.append(row)
    df = pd.DataFrame(keep, columns=[*records.columns, "status"])

    repeated = df[df.duplicated(["stop_id", "amenity_type"], keep=False)]
    for _, group in repeated.groupby(["stop_id", "amenity_type"], sort=False):
        lines = ", ".join(str(n) for n in group["line"])
        agree = len(set(group["status"])) == 1
        detail = f"Repeated on lines {lines}. " + (
            "Statuses agree and count once." if agree else "Statuses differ: kept as conflicting."
        )
        for row in group.to_dict("records"):
            note(row, "duplicate", detail)

    explicit = (
        df.groupby(["stop_id", "amenity_type"], sort=False)
        .agg(
            status=("status", lambda s: s.iloc[0] if len(set(s)) == 1 else "conflicting"),
            raw_status=("amenity_status", "|".join),
            lines=("line", lambda s: ";".join(str(n) for n in s)),
        )
        .reset_index()
    )
    explicit["source"] = "stop"

    stations = set(stop_ids[location.eq("1")])
    children = pd.DataFrame({"child": stop_ids, "parent": parents, "location_type": location}).loc[
        lambda c: c["parent"].isin(stations) & c["location_type"].isin(["", "0"])
    ]
    inherited = explicit[explicit["stop_id"].isin(stations)].merge(
        children[["child", "parent"]], left_on="stop_id", right_on="parent"
    )
    own = explicit.rename(
        columns={
            "stop_id": "child",
            "status": "own_status",
            "raw_status": "own_raw",
            "lines": "own_lines",
        }
    )[["child", "amenity_type", "own_status", "own_raw", "own_lines"]]
    inherited = inherited.merge(own, on=["child", "amenity_type"], how="left")
    has_own = inherited["own_status"].notna()
    position = {key: n for n, key in enumerate(zip(explicit["stop_id"], explicit["amenity_type"]))}
    for row in inherited[has_own].to_dict("records"):
        station, child, parent = row["status"], row["own_status"], row["parent"]
        known = {s for s in (station, child) if s != "unknown"}
        conflict = len(known) > 1
        status = "conflicting" if conflict else next(iter(known), "unknown")
        if child == "unknown" and station != "unknown":
            source = f"station {parent}"
        elif station == "unknown":
            source = "stop"
        else:
            source = f"stop + station {parent}"
        values = {
            "status": status,
            "raw_status": f"{row['own_raw']} (station {parent}: {row['raw_status']})".strip(),
            "source": source,
            "lines": f"{row['own_lines']};{row['lines']}",
        }
        for column, value in values.items():
            explicit.loc[position[(row["child"], row["amenity_type"])], column] = value
        said = f"Station {parent} says {station} (line {row['lines']})"
        if child == "unknown" and station != "unknown":
            issue = "child_unknown_station_used"
            detail = (
                f"{said}; the stop's own record says unknown. The station's status is used. "
                "Confirm the stop's status."
            )
        elif conflict:
            issue = "station_child_conflict"
            detail = (
                f"{said}; the stop's own record says {child}. Kept as conflicting for review; "
                "neither record is read as present or absent."
            )
        else:
            continue
        issues.append(
            {
                "line": row["own_lines"],
                "stop_id": row["child"],
                "amenity_type": row["amenity_type"],
                "amenity_status": row["own_raw"],
                "issue": issue,
                "detail": detail,
            }
        )
    added = inherited[~has_own].assign(
        stop_id=lambda d: d["child"], source=lambda d: "station " + d["parent"]
    )
    resolved = pd.concat([explicit[out_columns], added[out_columns]], ignore_index=True)
    return resolved, pd.DataFrame(issues, columns=issue_columns)


def stop_amenities_by_key(
    resolved: pd.DataFrame, stops: pd.DataFrame, key_field: str
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Combine stop-level amenity statuses under the reporting key.

    Only boarding locations (``location_type`` blank or 0) are kept; station
    records reach them through :func:`resolve_stop_amenities`. With
    ``key_field="stop_code"``, stops that share a code combine: one status when
    they agree, ``conflicting`` with an ``ambiguous_stop_code`` issue when they
    do not. A stop with a blank code cannot be reported by code and is listed
    as an issue.

    Args:
        resolved: Output of :func:`resolve_stop_amenities`.
        stops: The stops.txt rows to report on, as text.
        key_field: ``"stop_id"`` or ``"stop_code"``.

    Returns:
        ``(by_key, issues)``. *by_key* has *key_field*, ``amenity_type``,
        ``status``, ``raw_status``, ``stop_ids`` and ``lines``. *issues* uses
        the columns of :func:`read_stop_amenities`.

    Raises:
        ValueError: stops.txt lacks *key_field*.
    """
    issue_columns = ["line", "stop_id", "amenity_type", "amenity_status", "issue", "detail"]
    out_columns = [key_field, "amenity_type", "status", "raw_status", "stop_ids", "lines"]
    if key_field not in stops.columns:
        raise ValueError(f"stops.txt has no {key_field} column to report by.")
    stop_ids = stops["stop_id"].fillna("").astype(str).str.strip()
    keys = stops[key_field].fillna("").astype(str).str.strip()
    location = (
        stops["location_type"].fillna("").astype(str).str.strip()
        if "location_type" in stops.columns
        else pd.Series("", index=stops.index, dtype="object")
    )
    boarding = location.isin(["", "0"])
    key_of = dict(zip(stop_ids[boarding], keys[boarding]))
    df = resolved[resolved["stop_id"].isin(key_of.keys())].copy()
    df[key_field] = df["stop_id"].map(key_of)
    issues: List[Dict[str, Any]] = []
    for sid, group in df[df[key_field].eq("")].groupby("stop_id", sort=False):
        issues.append(
            {
                "line": ";".join(group["lines"]),
                "stop_id": sid,
                "amenity_type": ",".join(group["amenity_type"]),
                "amenity_status": "|".join(group["raw_status"]),
                "issue": f"blank_{key_field}",
                "detail": f"Stop has no {key_field}, so its records cannot be reported by it.",
            }
        )
    df = df[df[key_field].ne("")]
    rows: List[Dict[str, Any]] = []
    for (key, amenity), group in df.groupby([key_field, "amenity_type"], sort=False):
        agree = len(set(group["status"])) == 1
        status = group["status"].iloc[0] if agree else "conflicting"
        single = len(group) == 1
        raw = (
            group["raw_status"].iloc[0]
            if single
            else "; ".join(f"{s}={r}" for s, r in zip(group["stop_id"], group["raw_status"]))
        )
        rows.append(
            {
                key_field: key,
                "amenity_type": amenity,
                "status": status,
                "raw_status": raw,
                "stop_ids": ",".join(group["stop_id"]),
                "lines": ";".join(group["lines"]),
            }
        )
        if not agree:
            covered = ", ".join(f"{s} ({t})" for s, t in zip(group["stop_id"], group["status"]))
            issues.append(
                {
                    "line": ";".join(group["lines"]),
                    "stop_id": ",".join(group["stop_id"]),
                    "amenity_type": amenity,
                    "amenity_status": raw,
                    "issue": f"ambiguous_{key_field}",
                    "detail": (
                        f"{key_field} {key} covers {covered}. Kept as conflicting for review."
                    ),
                }
            )
    return pd.DataFrame(rows, columns=out_columns), pd.DataFrame(issues, columns=issue_columns)


def widen_stop_amenities(
    by_key: pd.DataFrame, key_field: str, field_map: Mapping[str, str]
) -> pd.DataFrame:
    """Lay out one row per reporting key, keeping every amenity type.

    Each mapped type (for example ``"shelter"`` to ``"SHELTER"``) gets the
    legacy column, ``"Y"`` for present and ``"N"`` for absent and missing
    otherwise, so nearby, unknown and conflicting stay unknown. It also gets
    ``<FIELD>_STATUS`` and ``<FIELD>_RAW``. Every other type, such as
    ``lighting``, keeps ``<TYPE>_STATUS`` and ``<TYPE>_RAW`` columns, with
    hyphens written as underscores.

    Args:
        by_key: Output of :func:`stop_amenities_by_key`.
        key_field: The reporting key column in *by_key*.
        field_map: GTFS ``amenity_type`` to legacy column name.

    Returns:
        One row per key in *by_key*. Mapped columns always exist, even when
        no record uses that type.
    """
    out = pd.DataFrame({key_field: pd.unique(by_key[key_field])})
    mapped = set(field_map.values())
    extra = sorted(set(by_key["amenity_type"]) - set(field_map))
    for amenity in [*field_map, *extra]:
        field = field_map.get(amenity) or amenity.upper().replace("-", "_")
        if amenity not in field_map and field in mapped:
            field = "GTFS_" + field
        part = by_key[by_key["amenity_type"].eq(amenity)].set_index(key_field)
        status = out[key_field].map(part["status"])
        if amenity in field_map:
            out[field] = status.map({"present": "Y", "absent": "N"})
        out[f"{field}_STATUS"] = status.fillna("unknown")
        out[f"{field}_RAW"] = out[key_field].map(part["raw_status"]).fillna("")
    return out


def load_stop_standards(
    path: Optional[Path], defaults: Mapping[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Read optional stop improvement standards on top of *defaults*.

    The file holds ``key = value`` lines. Blank lines and lines starting with
    ``#`` are ignored, and a key with a blank value keeps its default. A
    missing, empty or comment-only file keeps every default. A partial file
    changes only the keys it supplies. Thresholds are boardings in the units of
    ``ridership_metric``, a daily average, so monthly totals never meet a daily
    threshold.

    Args:
        path: ``stop_improvement_standards.txt``, or ``None``.
        defaults: ``ridership_metric`` plus each accepted ``*_min_boardings``
            key. Keys outside *defaults* are rejected.

    Returns:
        ``(values, sources)``. *values* holds the metric as text and each
        threshold as a float. *sources* maps every key to ``"default"`` or
        ``"<file name>:<line>"``.

    Raises:
        ValueError: Every problem found, each with the file name, line and a
            correction: unknown or repeated keys, a line without ``=``, an
            unsupported metric, or a threshold that is negative, not a
            number or not finite.
    """
    metrics = (
        "average_weekday_boardings",
        "average_saturday_boardings",
        "average_sunday_boardings",
        "average_daily_boardings",
    )
    values: Dict[str, Any] = {
        k: (str(v) if k == "ridership_metric" else float(v)) for k, v in defaults.items()
    }
    sources = dict.fromkeys(defaults, "default")
    if path is None or not Path(path).exists():
        return values, sources
    source = Path(path)
    try:
        lines = source.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{source.name}: cannot read the file ({exc}).") from exc
    problems: List[str] = []
    seen: Dict[str, int] = {}
    for number, text in enumerate(lines, start=1):
        line = text.strip()
        if not line or line.startswith("#"):
            continue
        where = f"{source.name} line {number}"
        key, sep, raw = line.partition("=")
        key, value = key.strip().lower(), raw.strip().strip('"').strip()
        if not sep:
            problems.append(f"{where}: expected 'key = value', found {line!r}.")
            continue
        if key not in defaults:
            problems.append(
                f"{where}: unknown setting {key!r}. Use one of {', '.join(sorted(defaults))}."
            )
            continue
        if key in seen:
            problems.append(f"{where}: {key} repeats line {seen[key]}. Keep one line.")
            continue
        seen[key] = number
        if not value:
            continue
        if key == "ridership_metric":
            if value not in metrics:
                problems.append(
                    f"{where}: ridership_metric {value!r} is not supported. Use one of "
                    f"{', '.join(metrics)}. Convert monthly totals to a daily average first."
                )
                continue
            values[key] = value
        else:
            try:
                number_value = float(value.replace(",", ""))
            except ValueError:
                number_value = math.nan
            if not math.isfinite(number_value) or number_value < 0:
                problems.append(
                    f"{where}: {key} must be a number of boardings, zero or more, not "
                    f"{value!r}. For example: {key} = {float(defaults[key]):g}"
                )
                continue
            values[key] = number_value
        sources[key] = f"{source.name}:{number}"
    if problems:
        raise ValueError(" | ".join(problems))
    return values, sources


# =============================================================================
# FUNCTIONS
# =============================================================================


def _standardise_yn(series: pd.Series) -> pd.Series:
    """Normalise an amenity column to 'Y', 'N', or missing (unknown).

    Blank cells stay missing so that a later source can fill them; they are
    not treated as a confirmed absence.
    """
    text = series.astype("string").str.strip().str.upper()
    counts = pd.to_numeric(text, errors="coerce")
    is_count = ((counts >= 0) & (counts < float("inf"))).fillna(False)
    present = text.isin(_PRESENT_VALUES).fillna(False) | (is_count & (counts > 0))
    absent = text.isin(_ABSENT_VALUES).fillna(False) | (is_count & (counts == 0))
    result = pd.Series(pd.NA, index=series.index, dtype="object")
    result[present.fillna(False)] = "Y"
    result[absent.fillna(False)] = "N"

    known = _PRESENT_VALUES | _ABSENT_VALUES | {"", UNKNOWN_VALUE}
    unrecognised = text.notna() & ~(text.isin(known).fillna(False) | is_count)
    if unrecognised.any():
        logging.warning(
            "Column '%s': unrecognised amenity value(s) %s treated as unknown.",
            series.name,
            sorted(series[unrecognised].astype(str).unique()),
        )
    return result


def _apply_amenity_aliases(df: pd.DataFrame) -> pd.DataFrame:
    """Strip column names and rename known amenity aliases to standard fields."""
    df.columns = [str(c).strip() for c in df.columns]
    rename: Dict[str, str] = {}
    for alias, field in _AMENITY_ALIASES.items():
        if alias in df.columns and field not in df.columns and field not in rename.values():
            rename[alias] = field
    return df.rename(columns=rename)


def _drop_missing_ids(df: pd.DataFrame, id_field: str, source: str) -> pd.DataFrame:
    """Strip stop IDs and drop rows whose ID is blank, so they cannot match each other.

    A trailing ".0" left by a numeric export is removed ("1257.0" -> "1257");
    leading zeros are kept.
    """
    ids = df[id_field].astype("string").str.strip().str.replace(r"^(\d+)\.0+$", r"\1", regex=True)
    missing = ids.isna() | (ids == "")
    if missing.any():
        logging.warning(
            "Dropped %d %s row(s) with a blank '%s'.", int(missing.sum()), source, id_field
        )
    df = df.loc[~missing].copy()
    df[id_field] = ids[~missing].astype(str)
    return df


def _read_table(path: Path, sheet: int | str) -> pd.DataFrame:
    """Read a CSV or an Excel workbook, coercing all columns to strings.

    A ``.csv`` extension is read as CSV; any other path is read as Excel, and
    ``sheet`` picks the worksheet (it is ignored for CSV).
    """
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path, dtype=str)
    return pd.read_excel(path, sheet_name=sheet, dtype=str)


def _load_ridership_data(path: Path, sheet: int | str) -> pd.DataFrame:
    """Load the ridership file, coercing all columns to strings."""
    return _read_table(path, sheet)


def _prepare_amenity_columns(df: pd.DataFrame, quiet: Sequence[str] = ()) -> pd.DataFrame:
    """Ensure every expected amenity column exists as 'Y', 'N', or UNKNOWN.

    A missing column is logged unless its amenity is named in *quiet* (not evaluated).
    """
    for name, cfg in AMENITIES.items():
        col = cfg["field"]
        if col not in df.columns:
            if name not in quiet:
                logging.warning(
                    "Amenity column '%s' not found; recording it as %s.", col, UNKNOWN_VALUE
                )
            df[col] = pd.NA
        df[col] = _standardise_yn(df[col]).fillna(UNKNOWN_VALUE)
    return df


def _convert_ridership(df: pd.DataFrame) -> pd.DataFrame:
    """Cast the ridership column to numeric, keeping decimals; non-numerics become zero.

    Thousands separators ("1,250") are removed first. Values that are still not
    numbers are logged before being set to zero; blanks become zero silently.
    A private ``_missing_ridership`` column remembers those rows, so they are
    never treated as meeting a threshold, even a threshold of zero.
    """
    text = df[RIDERSHIP_FIELD].astype("string").str.strip().str.replace(",", "", regex=False)
    values = pd.to_numeric(text, errors="coerce").astype("float64")
    invalid = values.isna() & text.fillna("").ne("")
    if invalid.any():
        logging.warning(
            "Column '%s': %d non-numeric value(s) %s treated as zero.",
            RIDERSHIP_FIELD,
            int(invalid.sum()),
            sorted(df.loc[invalid, RIDERSHIP_FIELD].astype(str).unique()),
        )
    df[RIDERSHIP_FIELD] = values.fillna(0.0)
    df["_missing_ridership"] = values.isna().to_numpy()
    return df


def _needs_aggregation(df: pd.DataFrame) -> bool:
    """Decide if STOP_ID-level aggregation should be performed."""
    decision_map = {
        True: True,
        False: False,
        "auto": df[STOP_ID_FIELD].duplicated().any(),
    }
    return decision_map[AGGREGATE_BY_STOP]


def _combine_amenity_values(values: pd.Series) -> Any:
    """Collapse one stop's amenity values: 'Y' if any 'Y', else 'N' if any 'N', else missing."""
    if (values == "Y").any():
        return "Y"
    if (values == "N").any():
        return "N"
    return pd.NA


def _aggregate_by_stop(df: pd.DataFrame, keep_first: Sequence[str] = ()) -> pd.DataFrame:
    """Aggregate duplicate STOP_ID rows: sum ridership, OR amenities.

    Columns in *keep_first* are the same on every row of a stop (they came from
    a many-to-one join) and keep the first value. Ridership counts as missing
    only when every row of the stop is missing.
    """
    agg_map: Dict[str, Any] = {RIDERSHIP_FIELD: "sum"}
    amenity_cols = [cfg["field"] for cfg in AMENITIES.values()]
    for col in amenity_cols:
        agg_map[col] = _combine_amenity_values
    if "_missing_ridership" in df.columns:
        agg_map["_missing_ridership"] = "all"
    for col in keep_first:
        agg_map[col] = "first"
    out = df.groupby(STOP_ID_FIELD, as_index=False).agg(agg_map)
    out[amenity_cols] = out[amenity_cols].fillna(UNKNOWN_VALUE)
    return out


def _compute_flags(
    df: pd.DataFrame,
    amenities: Mapping[str, Mapping[str, Any]] | None = None,
    skip: Sequence[str] = (),
) -> Tuple[pd.DataFrame, List[str]]:
    """Add FLAG_* / REVIEW_* columns and NEEDS_IMPROVEMENT / NEEDS_REVIEW summaries.

    A stop at or above a threshold is flagged when the amenity is recorded as
    absent ('N') and marked for review when it is unknown (neither 'Y' nor 'N').
    Missing ridership never meets a threshold. *amenities* defaults to
    AMENITIES; amenities named in *skip* are not evaluated and never flagged.
    """
    amenities = AMENITIES if amenities is None else amenities
    if "_missing_ridership" in df.columns:
        known = ~df["_missing_ridership"].astype(bool)
    else:
        known = pd.Series(True, index=df.index)
    review_cols: List[str] = []
    for name, cfg in amenities.items():
        col = cfg["field"]
        meets_thresh = (df[RIDERSHIP_FIELD] >= cfg["thresh"]) & known & (name not in skip)
        df[f"FLAG_{name.upper()}"] = meets_thresh & (df[col] == "N")
        df[f"REVIEW_{name.upper()}"] = meets_thresh & ~df[col].isin(["Y", "N"])
        review_cols.append(f"REVIEW_{name.upper()}")
    flag_cols = [c for c in df.columns if c.startswith("FLAG_")]
    df["NEEDS_IMPROVEMENT"] = df[flag_cols].any(axis=1)
    df["NEEDS_REVIEW"] = df[review_cols].any(axis=1)
    return df, flag_cols


def _write_workbook(
    raw_df: pd.DataFrame,
    processed_df: pd.DataFrame,
    out_path: Path,
    extra_sheets: Mapping[str, pd.DataFrame] | None = None,
) -> None:
    """Write multi-sheet Excel: Raw Data, All Flags, one per amenity, then *extra_sheets*."""
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        raw_df.to_excel(writer, sheet_name="Raw Data", index=False)
        processed_df.to_excel(writer, sheet_name="All Flags", index=False)
        for name in AMENITIES:
            flag_col = f"FLAG_{name.upper()}"
            processed_df[processed_df[flag_col]].to_excel(writer, sheet_name=name, index=False)
        processed_df[processed_df["NEEDS_REVIEW"]].to_excel(
            writer, sheet_name="Needs Review", index=False
        )
        for sheet, table in (extra_sheets or {}).items():
            table.to_excel(writer, sheet_name=sheet, index=False)


def _load_amenity_data(path: Path, sheet: int | str) -> pd.DataFrame:
    """Read and sanitise the separate amenities file."""
    df = _read_table(path, sheet)
    # Normalise column names and apply known aliases
    df = _apply_amenity_aliases(df)
    # Standardise any amenity columns present (blanks stay missing)
    for cfg in AMENITIES.values():
        col = cfg["field"]
        if col in df.columns:
            df[col] = _standardise_yn(df[col])
    return df


def _log_match_rates(rider_ids: Set[str], amen_ids: Set[str]) -> None:
    """Log how many unique stop IDs in each file have no match in the other."""
    for source, ids, other_ids, consequence in (
        (
            "Ridership",
            rider_ids,
            amen_ids,
            "their amenities are UNKNOWN unless the ridership file has them",
        ),
        ("Amenity", amen_ids, rider_ids, "they are not in the output"),
    ):
        unmatched = len(ids - other_ids)
        share = 100 * unmatched / len(ids) if ids else 0.0
        logging.info(
            "%s stops without a match in the other file: %d of %d (%.1f%%); %s.",
            source,
            unmatched,
            len(ids),
            share,
            consequence,
        )


def _merge_ridership_and_amenities(rider_df: pd.DataFrame, amen_df: pd.DataFrame) -> pd.DataFrame:
    """Left-join amenity info onto ridership on STOP_ID_FIELD ↔ AMENITY_JOIN_FIELD."""
    if AMENITY_JOIN_FIELD not in amen_df.columns:
        raise ValueError(f"Column '{AMENITY_JOIN_FIELD}' not found in amenity file.")
    rider_df = _drop_missing_ids(rider_df, STOP_ID_FIELD, "ridership")
    amen_df = _drop_missing_ids(amen_df, AMENITY_JOIN_FIELD, "amenity")
    _log_match_rates(set(rider_df[STOP_ID_FIELD]), set(amen_df[AMENITY_JOIN_FIELD]))

    fields = [cfg["field"] for cfg in AMENITIES.values() if cfg["field"] in amen_df.columns]
    amen_subset = amen_df[[AMENITY_JOIN_FIELD, *fields]].rename(
        columns={AMENITY_JOIN_FIELD: STOP_ID_FIELD}
    )

    # One inventory row per stop, or the join would duplicate ridership rows
    dup_ct = int(amen_subset[STOP_ID_FIELD].duplicated().sum())
    if dup_ct:
        logging.warning(
            "Amenity file has %d duplicate '%s' row(s); combining them (Y if any record is Y).",
            dup_ct,
            AMENITY_JOIN_FIELD,
        )
        amen_subset = amen_subset.groupby(STOP_ID_FIELD, as_index=False).agg(
            dict.fromkeys(fields, _combine_amenity_values)
        )

    merged = rider_df.merge(
        amen_subset,
        how="left",
        on=STOP_ID_FIELD,
        suffixes=("", "_amen"),
        validate="many_to_one",
    )

    # Coalesce: prefer explicit amenity file, fall back to ridership data
    for col in fields:
        alt = f"{col}_amen"
        if alt in merged.columns:
            merged[col] = merged[alt].fillna(merged[col])
            merged = merged.drop(columns=[alt])
    return merged


def _resolve_standards(
    path: Path | None, ridership_metric: str | None
) -> Tuple[Dict[str, Dict[str, Any]], pd.DataFrame]:
    """Apply an optional standards file to a copy of AMENITIES and check the units.

    Args:
        path: stop_improvement_standards.txt, or None for the script values.
        ridership_metric: What RIDERSHIP_FIELD holds, or None if undeclared.

    Returns:
        The amenities with thresholds in effect, and a table of each setting,
        its value and its source, for the outputs.

    Raises:
        ValueError: The file is invalid, or the ridership metric is undeclared
            while the file supplies values, or does not match the thresholds.
    """
    defaults: Dict[str, Any] = {"ridership_metric": THRESHOLD_METRIC}
    for key, name in STANDARD_KEYS.items():
        if name in AMENITIES:
            defaults[key] = AMENITIES[name]["thresh"]
    values, sources = load_stop_standards(path, defaults)
    metric = values["ridership_metric"]
    supplied = any(source != "default" for source in sources.values())
    if ridership_metric is None and supplied:
        raise ValueError(
            f"Set RIDERSHIP_METRIC to the metric in {RIDERSHIP_FIELD}. The standards compare "
            f"{metric}, and undeclared ridership is never compared with them."
        )
    if ridership_metric is not None and ridership_metric != metric:
        raise ValueError(
            f"{RIDERSHIP_FIELD} holds {ridership_metric}, but the thresholds are in {metric}. "
            f"Supply {metric}, or set ridership_metric to match; totals for another period "
            "are never compared with these thresholds."
        )
    amenities = copy.deepcopy(AMENITIES)
    rows = [
        {"setting": "ridership_metric", "value": metric, "source": sources["ridership_metric"]},
        {
            "setting": "RIDERSHIP_METRIC",
            "value": ridership_metric or "(not declared)",
            "source": f"{RIDERSHIP_FIELD} in the ridership file",
        },
    ]
    for key, name in STANDARD_KEYS.items():
        if name in amenities:
            amenities[name]["thresh"] = values[key]
    keys = {name: key for key, name in STANDARD_KEYS.items()}
    for name, cfg in amenities.items():
        source = sources.get(keys.get(name, ""), "default")
        rows.append(
            {
                "setting": keys.get(name, f"{name} threshold"),
                "value": f"{cfg['thresh']:g}",
                "source": "script AMENITIES" if source == "default" else source,
            }
        )
    standards_source = "none" if path is None else str(path)
    if path is not None and not Path(path).exists():
        logging.warning("Standards file '%s' not found; using the script thresholds.", path)
        standards_source += " (not found)"
    rows.append(
        {"setting": "standards file", "value": standards_source, "source": "STANDARDS_PATH"}
    )
    return amenities, pd.DataFrame(rows, columns=["setting", "value", "source"])


def _load_long_inventory(
    inventory_path: Path, gtfs_path: Path
) -> Tuple[pd.DataFrame, pd.DataFrame, Set[str]]:
    """Read stop_amenities.txt and lay it out by AMENITY_JOIN_FIELD.

    Returns:
        The widened inventory (one row per key, the key renamed to
        STOP_ID_FIELD), every issue found, and every key in stops.txt.
    """
    stops = load_gtfs_data(str(gtfs_path), files=("stops.txt",))["stops"]
    records, read_issues = read_stop_amenities(inventory_path)
    resolved, resolve_issues = resolve_stop_amenities(records, stops)
    by_key, key_issues = stop_amenities_by_key(resolved, stops, AMENITY_JOIN_FIELD)
    wide = widen_stop_amenities(by_key, AMENITY_JOIN_FIELD, GTFS_AMENITY_FIELDS)
    wide = wide.rename(columns={AMENITY_JOIN_FIELD: STOP_ID_FIELD})
    issues = pd.concat([read_issues, resolve_issues, key_issues], ignore_index=True)
    keys = set(stops[AMENITY_JOIN_FIELD].fillna("").astype(str).str.strip()) - {""}
    return wide, issues, keys


def _merge_long_inventory(
    rider_df: pd.DataFrame, wide: pd.DataFrame, stop_keys: Set[str]
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Left-join a widened stop_amenities.txt onto ridership without repeating rows.

    The inventory supplies the mapped amenity columns, so matching columns in
    the ridership file are dropped. Other columns, such as a local PAD, stay.
    A ridership stop with no record is unknown, not absent.

    Returns:
        The joined ridership rows, and the inventory stops with no ridership.
    """
    wide = _drop_missing_ids(wide, STOP_ID_FIELD, "inventory")
    supplied = [c for c in wide.columns if c != STOP_ID_FIELD and c in rider_df.columns]
    if supplied:
        logging.info("stop_amenities.txt supplies %s; ridership columns ignored.", supplied)
        rider_df = rider_df.drop(columns=supplied)
    rider_ids = set(rider_df[STOP_ID_FIELD])
    outside = sorted(rider_ids - stop_keys)
    if outside:
        logging.warning(
            "%d ridership stop(s) are not a %s in stops.txt, e.g. %s. Check AMENITY_JOIN_FIELD.",
            len(outside),
            AMENITY_JOIN_FIELD,
            outside[:5],
        )
    no_record = len(rider_ids - set(wide[STOP_ID_FIELD]))
    logging.info("%d ridership stop(s) have no stop_amenities.txt record (unknown).", no_record)
    merged = rider_df.merge(wide, how="left", on=STOP_ID_FIELD, validate="many_to_one")
    for col in wide.columns:
        if col.endswith("_STATUS"):
            merged[col] = merged[col].fillna("unknown")
        elif col.endswith("_RAW"):
            merged[col] = merged[col].fillna("")
    missing = wide[~wide[STOP_ID_FIELD].isin(rider_ids)].reset_index(drop=True)
    if not missing.empty:
        logging.warning(
            "%d inventory stop(s) have no ridership row; listed under Missing Ridership "
            "and never flagged.",
            len(missing),
        )
    return merged, missing


def _add_decisions(
    df: pd.DataFrame, amenities: Mapping[str, Mapping[str, Any]], skip: Sequence[str]
) -> pd.DataFrame:
    """Add one <AMENITY>_DECISION column per amenity for the stop_amenities.txt path.

    Values: flag (confirmed absent), review (unknown, nearby or conflicting),
    no_action, no_ridership or not_evaluated.
    """
    missing = df["_missing_ridership"].astype(bool) if "_missing_ridership" in df.columns else False
    for name in amenities:
        label = name.upper()
        decision = pd.Series("no_action", index=df.index, dtype="object")
        decision[df[f"REVIEW_{label}"]] = "review"
        decision[df[f"FLAG_{label}"]] = "flag"
        decision[missing & ~df[f"FLAG_{label}"] & ~df[f"REVIEW_{label}"]] = "no_ridership"
        if name in skip:
            decision[:] = "not_evaluated"
        df[f"{label}_DECISION"] = decision
    return df


def _status_counts(df: pd.DataFrame) -> List[str]:
    """Describe present, absent, nearby, unknown and conflicting counts per status column."""
    lines = []
    for col in [c for c in df.columns if c.endswith("_STATUS")]:
        counts = df[col].value_counts()
        parts = [
            f"{int(counts.get(s, 0))} {s}"
            for s in ("present", "absent", "nearby", "unknown", "conflicting")
        ]
        lines.append(f"  {col[: -len('_STATUS')]}: {', '.join(parts)} of {len(df)} stops")
    return lines


def _write_txt_log(
    processed_df: pd.DataFrame,
    flag_cols: List[str],
    out_path: Path,
    notes: Sequence[str] = (),
) -> None:
    """Write a plain-text summary of flagged and review stops and counts.

    *notes* (thresholds in effect, inventory source and status counts) follow
    the run date.
    """
    with out_path.open("w", encoding="utf-8") as f:
        f.write(f"Run date: {pd.Timestamp.now():%Y-%m-%d %H:%M}\n\n")
        for line in notes:
            f.write(f"{line}\n")
        if notes:
            f.write("\n")
        f.write("Stops needing improvement by category\n")
        f.write("──────────────────────────────────────\n")
        for name in AMENITIES:
            col = f"FLAG_{name.upper()}"
            f.write(f"{name:10s}: {processed_df[col].sum():>6}\n")
        f.write(f"\nTotal flagged stops: {processed_df['NEEDS_IMPROVEMENT'].sum()}\n\n")

        f.write("Stops needing review (amenity UNKNOWN) by category\n")
        f.write("───────────────────────────────────────────────────\n")
        review_cols = [f"REVIEW_{name.upper()}" for name in AMENITIES]
        for name, col in zip(AMENITIES, review_cols):
            f.write(f"{name:10s}: {processed_df[col].sum():>6}\n")
        f.write(f"\nTotal stops needing review: {processed_df['NEEDS_REVIEW'].sum()}\n\n")

        f.write("Detailed list (one row per stop)\n")
        f.write("─────────────────────────────────\n")
        base_cols = [STOP_ID_FIELD, RIDERSHIP_FIELD] + [cfg["field"] for cfg in AMENITIES.values()]
        cols = base_cols + flag_cols
        f.write(processed_df[processed_df["NEEDS_IMPROVEMENT"]][cols].to_string(index=False))

        f.write("\n\nStops needing review (one row per stop)\n")
        f.write("────────────────────────────────────────\n")
        review_rows = processed_df[processed_df["NEEDS_REVIEW"]]
        status_cols = [
            f"{cfg['field']}_STATUS"
            for cfg in AMENITIES.values()
            if f"{cfg['field']}_STATUS" in processed_df.columns
        ]
        f.write(review_rows[base_cols + status_cols + review_cols].to_string(index=False))


# =============================================================================
# MAIN
# =============================================================================


_PLACEHOLDER_MARKERS: Tuple[str, ...] = (
    "your\\file\\path",
    "your\\folder\\path",
    "path\\to\\your",
    "your/file/path",
    "your/folder/path",
    "path/to/your",
)


def _is_placeholder_path(p: Path) -> bool:
    """Return True if *p* still points at a default placeholder location."""
    s = str(p).lower()
    return any(marker in s for marker in _PLACEHOLDER_MARKERS)


def main() -> int:
    """Run the ETL pipeline and produce both Excel and text outputs.

    Returns:
        Process exit code: 0 on success, 1 on failure, 2 if required
        CONFIGURATION values are still placeholders, or the standards, the
        ridership metric or the amenity inventory settings are invalid.
    """
    logging.basicConfig(
        level=LOG_LEVEL,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    placeholders = {
        "RIDERSHIP_PATH": RIDERSHIP_PATH,
        "AMENITIES_PATH": AMENITIES_PATH,
        "OUTPUT_FOLDER": OUTPUT_FOLDER,
    }
    unset = [name for name, p in placeholders.items() if p is not None and _is_placeholder_path(p)]
    if unset:
        logging.warning(
            "Default placeholder filepaths detected for: %s. "
            "Update the CONFIGURATION section of this script with real paths "
            "before running. Exiting without processing.",
            ", ".join(unset),
        )
        return 2

    # Accept text paths too (notebooks, the planning runner).
    output_folder = Path(OUTPUT_FOLDER)
    txt_log_path = Path(TXT_LOG_PATH)
    amenities_path = Path(AMENITIES_PATH) if AMENITIES_PATH else None
    gtfs_path = Path(GTFS_PATH) if GTFS_PATH else None
    standards_path = Path(STANDARDS_PATH) if STANDARDS_PATH else None

    # 0. THRESHOLDS AND INVENTORY SOURCE (problems block this report only)
    try:
        amenities, standards = _resolve_standards(standards_path, RIDERSHIP_METRIC)
    except ValueError as exc:
        logging.error("Stop improvement standards: %s", exc)
        return 2
    if RIDERSHIP_METRIC is None:
        logging.info(
            "RIDERSHIP_METRIC is not set; thresholds are compared with %s as supplied.",
            RIDERSHIP_FIELD,
        )
    if amenities_path is not None and not amenities_path.is_file():
        logging.error("AMENITIES_PATH '%s' was not found.", amenities_path)
        return 2
    layout, inventory_path, inventory_label = "", None, "ridership file only"
    if amenities_path is not None or gtfs_path is not None:
        try:
            layout, inventory_path, found = locate_stop_amenities(amenities_path, gtfs_path)
        except ValueError as exc:
            logging.error("%s", exc)
            return 2
        if layout:
            inventory_label = found
    if layout == "long" and gtfs_path is None:
        logging.error(
            "AMENITIES_PATH is a stop_amenities.txt file. Set GTFS_PATH so its stop IDs "
            "can be checked against stops.txt."
        )
        return 2

    output_folder.mkdir(parents=True, exist_ok=True)

    # 1–2. LOAD SOURCE FILES (keep an untouched copy for the Raw Data sheet)
    df_source = _load_ridership_data(Path(RIDERSHIP_PATH), RIDERSHIP_SHEET)
    df_rider = _apply_amenity_aliases(df_source.copy())
    for field in (STOP_ID_FIELD, RIDERSHIP_FIELD):
        if field not in df_rider.columns:
            raise ValueError(f"Column '{field}' not found in ridership file.")
    df_rider = _drop_missing_ids(df_rider, STOP_ID_FIELD, "ridership")

    # 3. MERGE (optional amenity inventory)
    extra_sheets: Dict[str, pd.DataFrame] = {"Standards": standards}
    keep_first: List[str] = []
    skip: List[str] = []
    long_notes: List[str] = []
    if layout == "wide" and inventory_path is not None:
        df_amen = _load_amenity_data(inventory_path, AMENITIES_SHEET)
        df_merged = _merge_ridership_and_amenities(df_rider, df_amen)
    elif layout == "long" and inventory_path is not None and gtfs_path is not None:
        try:
            wide, issues, stop_keys = _load_long_inventory(inventory_path, gtfs_path)
        except (OSError, ValueError) as exc:
            logging.error("%s", exc)
            return 1
        if not issues.empty:
            logging.warning(
                "%d stop_amenities.txt issue(s) by type: %s. See the Inventory Issues sheet.",
                len(issues),
                issues["issue"].value_counts().to_dict(),
            )
        df_merged, missing = _merge_long_inventory(df_rider, wide, stop_keys)
        mapped = set(GTFS_AMENITY_FIELDS.values())
        keep_first = [c for c in wide.columns if c != STOP_ID_FIELD and c not in mapped]
        skip = [
            name
            for name, cfg in amenities.items()
            if cfg["field"] not in mapped and cfg["field"] not in df_merged.columns
        ]
        extra_sheets.update({"Inventory Issues": issues, "Missing Ridership": missing})
        long_notes = [
            "BENCH comes from GTFS seating as a compatibility proxy: the proposal lists "
            "seating, not benches, so any seating counts.",
            *[
                f"{name} not evaluated: no local data, and it is never inferred from the feed."
                for name in skip
            ],
            f"Inventory issues: {len(issues)}. Inventory stops without ridership "
            f"(never flagged): {len(missing)}.",
        ]
    else:
        df_merged = df_rider

    # 4–5. CLEAN & AGGREGATE
    df_merged = _prepare_amenity_columns(df_merged, skip)
    df_merged = _convert_ridership(df_merged)

    need_agg = _needs_aggregation(df_merged)
    df_processed = _aggregate_by_stop(df_merged, keep_first) if need_agg else df_merged.copy()

    # 6. COMPUTE FLAGS
    df_processed, flag_cols = _compute_flags(df_processed, amenities, skip)
    if layout == "long":
        df_processed = _add_decisions(df_processed, amenities, skip)
    df_processed = df_processed.drop(columns=["_missing_ridership"])

    # 7. WRITE OUTPUTS
    notes = ["Thresholds in effect (see the Standards sheet):"]
    notes += [
        f"  {r['setting']} = {r['value']} ({r['source']})" for r in standards.to_dict("records")
    ]
    notes.append(f"Amenity inventory: {inventory_label}")
    if layout == "long":
        notes.append("Inventory status of ridership stops (1 present, 2 absent, 3 nearby):")
        notes += _status_counts(df_processed)
        notes += long_notes
    out_xlsx = output_folder / "stops_needing_improvement.xlsx"
    _write_workbook(df_source, df_processed, out_xlsx, extra_sheets)
    _write_txt_log(df_processed, flag_cols, txt_log_path, notes)

    # 8. CONSOLE SUMMARY
    logging.info("\n✓ Workbook created: %s", out_xlsx)
    logging.info("✓ Text log created: %s", txt_log_path)
    if need_agg:
        dup_ct = df_merged.shape[0] - df_processed.shape[0]
        logging.info("  (Aggregated %d duplicate STOP_ID rows.)", dup_ct)

    logging.info("stop_upgrades_flagger.py completed successfully.")
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
