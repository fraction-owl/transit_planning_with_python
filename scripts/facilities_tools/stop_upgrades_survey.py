"""Survey system-level stop upgrade coverage.

Computes aggregate metrics about bus stop improvements (e.g., shelters,
benches, trash cans, ADA pads) across a GTFS feed, with optional support for
a route blacklist (excluded from the system universe entirely) and a route
whitelist (priority/frequent network). The script reports counts and
percentages of stops with each improvement, and reports whitelist-route stops
as a percentage of the system total.

Inputs:
    - GTFS directory containing at minimum stops.txt, routes.txt, trips.txt,
      and stop_times.txt.
    - Optional CSV of per-stop improvement flags (Y/N) joined to GTFS stops
      on either stop_code or stop_id, or the proposed GTFS stop_amenities.txt
      (experimental; google/transit issue #608), given as IMPROVEMENTS_CSV or
      read from inside the GTFS folder or ZIP.
    - Optional whitelist of routes (matched by route_short_name).
    - Optional blacklist of routes (matched by route_short_name).

Outputs:
    - stop_improvement_summary.txt - human-readable report of counts and
      percentages (system total, by improvement, whitelist coverage). With
      stop_amenities.txt it also counts present, absent, nearby, unknown and
      conflicting records for every served stop, including stops with none.
    - stop_improvement_detail.csv - one row per logical stop with route
      memberships and (when supplied) improvement flags, for verification.
    - stop_amenity_issues.csv and stop_amenity_inventory.csv - with
      stop_amenities.txt only: problem rows by line number, and every record
      after station records are applied to child stops.

Logical stop key:
    Many GTFS feeds split a single curbside stop across multiple stop_id rows
    sharing one stop_code (e.g., for distinct platforms or directions). When
    USE_STOP_CODE is True, stops are deduplicated by stop_code; an improvement
    counts as present on a logical stop if ANY underlying platform has it.
    stop_amenities.txt is matched on stop_id first. A station's record applies
    to its child stops. Where a child has its own record, an unknown on either
    side takes the other's status and a disagreement is reported as
    conflicting. Platforms that share a stop_code and disagree are also
    reported as conflicting rather than merged.

Typical usage:
    Quarterly board reports, capital planning prioritization, equity reporting
    on amenity coverage on priority vs. coverage routes.
"""

from __future__ import annotations

import csv
import difflib
import io
import logging
import os
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# ---- GTFS input
GTFS_PATH: Path = Path(r"Path\To\Your\GTFS_Folder")  # GTFS feed folder or .zip

# Use stop_code as the logical stop key (True) or stop_id (False).
# stop_code is recommended when one curb-side stop is split across multiple
# physical stop_id values (platforms, bays, etc.).
USE_STOP_CODE: bool = True

# ---- Optional improvements inventory
# Either a CSV with one row of Y/N flags per stop, or the proposed GTFS
# stop_amenities.txt (experimental), recognised by its stop_id, amenity_type
# and amenity_status columns. An explicit file takes precedence. Set to None
# to read stop_amenities.txt from GTFS_PATH; without one, improvements are skipped.
IMPROVEMENTS_CSV: Optional[Path] = Path(r"Path\To\Your\stop_improvements.csv")

# Column in a one-row-per-stop IMPROVEMENTS_CSV used to join to GTFS stops.
# Should match the logical stop key chosen above (typically stop_code or
# stop_id). stop_amenities.txt always uses stop_id and is reported by that key.
IMPROVEMENTS_JOIN_FIELD: str = "stop_code"

# Proposed GTFS amenity_type -> improvement column. "seating" fills the legacy
# BENCH column as a compatibility proxy: the proposal lists seating, not
# benches, so any seating counts. Other types, such as lighting, are kept in
# the outputs but not mapped. The draft has no boarding pad type, so the ADA Pad
# comes only from a one-row-per-stop CSV and is never inferred from the feed.
GTFS_AMENITY_FIELDS: Dict[str, str] = {
    "shelter": "SHELTER",
    "seating": "BENCH",
    "waste-containers": "TRASHCAN",
}

# Improvements to summarise: display label -> column name in the CSV.
IMPROVEMENT_COLUMNS: Dict[str, str] = {
    "Shelter": "SHELTER",
    "Bench": "BENCH",
    "Trash Can": "TRASHCAN",
    "ADA Pad": "PAD",
}

# Aliases to normalise messy source column names to the canonical names above.
IMPROVEMENT_ALIASES: Dict[str, str] = {
    "bus_shelte": "SHELTER",
    "bus_shelter": "SHELTER",
    "trash_can": "TRASHCAN",
    "trashcan": "TRASHCAN",
    "bench": "BENCH",
    "pad": "PAD",
}

# ---- Optional route filters (matched against route_short_name)
# Whitelist: priority routes whose stops are also reported as a share of the
# system total. Leave empty to skip the whitelist metric.
ROUTE_WHITELIST: List[str] = []  # e.g. ["101", "202"]

# Blacklist: routes excluded from the system universe entirely (e.g., shuttle,
# charter, or non-fixed-route services). Leave empty for no exclusions.
ROUTE_BLACKLIST: List[str] = []  # e.g. ["9999A", "9999B"]

# ---- Output
OUTPUT_DIR: Path = Path(r"Path\To\Your\Output_Folder")
SUMMARY_TXT_NAME: str = "stop_improvement_summary.txt"
DETAIL_CSV_NAME: str = "stop_improvement_detail.csv"
ISSUES_CSV_NAME: str = "stop_amenity_issues.csv"
INVENTORY_CSV_NAME: str = "stop_amenity_inventory.csv"

# ---- Logging
LOG_LEVEL: str = "INFO"

# === END CONFIG ===

# =============================================================================
# REUSABLE HELPERS (copied from utils/gtfs_helpers.py)
# =============================================================================


def validate_gtfs_files_exist(
    gtfs_folder_path: str,
    files: Optional[Sequence[str]] = None,
) -> None:
    """Check that specific GTFS text files exist and log a warning if missing."""
    if not os.path.exists(gtfs_folder_path):
        logging.warning("The directory '%s' does not exist.", gtfs_folder_path)
        return

    if files is None:
        files = (
            "agency.txt",
            "stops.txt",
            "routes.txt",
            "trips.txt",
            "stop_times.txt",
        )

    for file_name in files:
        if not os.path.exists(os.path.join(gtfs_folder_path, file_name)):
            logging.warning("Missing GTFS file: %s", file_name)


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
            Pandas' default NA parsing is disabled (``keep_default_na=False``),
            so values such as ``"NA"`` stay literal strings and empty fields
            load as ``""``.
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
                        os.path.join(gtfs_path, file_name),
                        dtype=dtype,
                        keep_default_na=False,
                        low_memory=False,
                    )
                else:
                    with archive.open(resolved[file_name]) as handle:
                        df = pd.read_csv(
                            handle, dtype=dtype, keep_default_na=False, low_memory=False
                        )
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


# =============================================================================
# DOMAIN HELPERS
# =============================================================================


def _standardise_yn(series: pd.Series) -> pd.Series:
    """Normalise a Y/N column to uppercase 'Y' or 'N' with no whitespace.

    Missing and blank values map to 'N'.
    """
    return (
        series.fillna("N")
        .astype(str)
        .str.strip()
        .str.upper()
        .replace({"YES": "Y", "TRUE": "Y", "1": "Y", "NO": "N", "FALSE": "N", "0": "N", "": "N"})
    )


def resolve_route_ids_by_short_name(
    routes_df: pd.DataFrame,
    route_short_names: List[str],
) -> Set[str]:
    """Resolve a list of route_short_name tokens to route_id values.

    Args:
        routes_df: The routes.txt DataFrame.
        route_short_names: A list of short-name tokens to match.

    Returns:
        Set of matching route_id strings. Logs a warning for any token not found.
    """
    if not route_short_names:
        return set()

    if "route_short_name" not in routes_df.columns:
        logging.warning("routes.txt has no 'route_short_name' column; cannot resolve filters.")
        return set()

    r = routes_df.copy()
    r["route_short_name"] = r["route_short_name"].fillna("").astype(str).str.strip()
    r["route_id"] = r["route_id"].fillna("").astype(str).str.strip()

    matched_ids = set(r.loc[r["route_short_name"].isin(route_short_names), "route_id"])
    found_tokens = set(r.loc[r["route_id"].isin(matched_ids), "route_short_name"])
    missing = sorted(set(route_short_names) - found_tokens)
    if missing:
        logging.warning("Route filter tokens not found in routes.txt: %s", ", ".join(missing))

    return matched_ids


def build_stop_to_routes(
    stop_times: pd.DataFrame,
    trips: pd.DataFrame,
    routes: pd.DataFrame,
) -> pd.DataFrame:
    """Map each stop_id to the set of routes serving it.

    Args:
        stop_times: stop_times.txt DataFrame.
        trips: trips.txt DataFrame.
        routes: routes.txt DataFrame.

    Returns:
        DataFrame with columns: stop_id, route_ids (sorted CSV string),
        route_short_names (sorted CSV string).
    """
    rsn = routes[["route_id", "route_short_name"]].copy()
    rsn["route_short_name"] = rsn["route_short_name"].fillna("").astype(str).str.strip()
    rsn["route_id"] = rsn["route_id"].astype(str).str.strip()

    merged = (
        stop_times[["trip_id", "stop_id"]]
        .merge(trips[["trip_id", "route_id"]], on="trip_id", how="inner")
        .merge(rsn, on="route_id", how="left")
    )
    merged["stop_id"] = merged["stop_id"].astype(str)

    grouped = (
        merged.drop_duplicates(["stop_id", "route_id"])
        .groupby("stop_id", sort=False)
        .agg(
            route_ids=("route_id", lambda s: ",".join(sorted(set(s.astype(str))))),
            route_short_names=(
                "route_short_name",
                lambda s: ",".join(sorted({x for x in s.astype(str) if x})),
            ),
        )
        .reset_index()
    )
    return grouped


def collapse_to_logical_stops(
    stops: pd.DataFrame,
    stop_to_routes: pd.DataFrame,
    stop_key_field: str,
) -> pd.DataFrame:
    """Deduplicate stops by the chosen logical key, OR-merging route memberships.

    When multiple stop_id rows share a stop_code (e.g., multiple platforms),
    they collapse to a single logical stop. The logical stop is "served by"
    every route that serves any of the underlying physical stops.

    Args:
        stops: stops.txt DataFrame.
        stop_to_routes: Output of build_stop_to_routes.
        stop_key_field: "stop_id" or "stop_code".

    Returns:
        DataFrame keyed by stop_key_field with route membership columns and a
        comma-separated list of underlying stop_ids. Stops with a blank
        stop_key_field each remain a separate logical stop (one per stop_id)
        and keep the blank value, so they never join to improvements keyed
        on stop_key_field.
    """
    if stop_key_field not in stops.columns:
        raise ValueError(f"stops.txt is missing the configured key field '{stop_key_field}'.")

    # dict.fromkeys de-duplicates while keeping order: stop_key_field may itself
    # be "stop_id".
    s = stops[list(dict.fromkeys(["stop_id", stop_key_field, "stop_name"]))].copy()
    s["stop_id"] = s["stop_id"].astype(str)
    s["stop_name"] = s["stop_name"].fillna("").astype(str)
    # Normalise the key in its own column so stop_id keeps its raw value for
    # the stop_to_routes merge below.
    s["_key"] = s[stop_key_field].fillna("").astype(str).str.strip()

    # Stops with no value for the configured key field cannot be aggregated;
    # warn and fall back to stop_id for those rows so we don't silently lose them.
    # The fallback stop_id goes in a separate grouping column rather than into
    # the key itself, so a stop_id can never merge with an unrelated stop whose
    # stop_code has the same text.
    blank_mask = s["_key"].eq("")
    if blank_mask.any():
        logging.warning(
            "%d stops have a blank %s; falling back to stop_id for those rows.",
            int(blank_mask.sum()),
            stop_key_field,
        )
    s["_fallback_stop_id"] = s["stop_id"].where(blank_mask, "")

    s = s.merge(stop_to_routes, on="stop_id", how="left")
    s["route_ids"] = s["route_ids"].fillna("")
    s["route_short_names"] = s["route_short_names"].fillna("")

    def _union_csv(series: pd.Series) -> str:
        items: Set[str] = set()
        for v in series.fillna("").astype(str):
            items.update(x for x in v.split(",") if x)
        return ",".join(sorted(items))

    collapsed = (
        s.groupby(["_key", "_fallback_stop_id"], sort=False)
        .agg(
            stop_ids=("stop_id", lambda x: ",".join(sorted(set(x)))),
            stop_name=("stop_name", "first"),
            route_ids=("route_ids", _union_csv),
            route_short_names=("route_short_names", _union_csv),
        )
        .reset_index()
        .drop(columns="_fallback_stop_id")
        .rename(columns={"_key": stop_key_field})
    )
    return collapsed


def load_improvements(
    csv_path: Path,
    join_field: str,
    column_map: Mapping[str, str],
    aliases: Mapping[str, str],
) -> Tuple[pd.DataFrame, List[str]]:
    """Load and normalise the optional stop-improvements CSV.

    Args:
        csv_path: Path to the improvements CSV.
        join_field: Name of the join column in the CSV.
        column_map: Display label -> CSV column name for each improvement.
        aliases: Map from messy source column name -> canonical CSV column name.

    Returns:
        Tuple of (DataFrame with one row per join_field value and one normalised
        Y/N column per improvement, list of canonical column names in display
        order). When several rows share a join_field value (e.g., one per
        platform), an improvement is 'Y' if ANY of those rows has it.
    """
    # keep_default_na=False keeps literal identifiers such as "NA" intact;
    # genuinely empty fields load as "" and are handled below.
    df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    df.columns = [c.strip() for c in df.columns]
    df = df.rename(columns={k: v for k, v in aliases.items() if k in df.columns})

    if join_field not in df.columns:
        raise ValueError(
            f"Improvements CSV is missing join column '{join_field}'. "
            f"Found columns: {list(df.columns)}"
        )

    df[join_field] = df[join_field].astype(str).str.strip()
    blank_key = df[join_field].eq("")
    if blank_key.any():
        logging.warning(
            "%d improvements rows have a blank %s and cannot be joined; dropping them.",
            int(blank_key.sum()),
            join_field,
        )
        df = df.loc[~blank_key].copy()

    canonical_cols: List[str] = []
    for label, col in column_map.items():
        if col not in df.columns:
            logging.warning(
                "Improvement column '%s' (%s) not found in CSV; treating all stops as 'N'.",
                label,
                col,
            )
            df[col] = "N"
        df[col] = _standardise_yn(df[col])
        canonical_cols.append(col)

    keep = [join_field] + canonical_cols
    # Collapse duplicate keys column by column: 'Y' wins if any row has it,
    # otherwise keep the first row's value.
    collapsed = (
        df[keep]
        .groupby(join_field, sort=False)
        .agg(lambda values: "Y" if values.eq("Y").any() else values.iloc[0])
        .reset_index()
    )
    return collapsed, canonical_cols


def attach_improvements(
    logical_stops: pd.DataFrame,
    improvements: pd.DataFrame,
    stop_key_field: str,
    join_field: str,
    canonical_cols: Sequence[str],
) -> pd.DataFrame:
    """Left-join improvements onto logical stops.

    Duplicate CSV rows (e.g., one per platform) are OR-merged by
    load_improvements so any 'Y' wins, which keeps this join many-to-one.
    Logical stops with no matching CSV row are counted and logged as a
    warning before their improvements are filled with 'N'.
    """
    out = logical_stops.merge(
        improvements,
        how="left",
        left_on=stop_key_field,
        right_on=join_field,
        validate="many_to_one",
        indicator=True,
    )
    unmatched = int(out["_merge"].eq("left_only").sum())
    if unmatched:
        logging.warning(
            "%d of %d logical stops did not match any row in the improvements CSV; "
            "their improvements are reported as 'N'.",
            unmatched,
            len(out),
        )
    out = out.drop(columns="_merge")
    if join_field != stop_key_field:
        out = out.drop(columns=[join_field], errors="ignore")
    for col in canonical_cols:
        out[col] = _standardise_yn(out[col])
    return out


def attach_stop_amenities(
    logical_stops: pd.DataFrame,
    amenities: pd.DataFrame,
    stop_key_field: str,
) -> pd.DataFrame:
    """Left-join a widened stop_amenities.txt inventory onto logical stops.

    *amenities* has one row per key, so the join is many-to-one. A stop with
    no record keeps its place in the universe as unknown: legacy columns read
    'UNKNOWN', ``*_STATUS`` columns 'unknown' and ``*_RAW`` columns blank.
    Absence is never assumed.
    """
    out = logical_stops.merge(amenities, how="left", on=stop_key_field, validate="many_to_one")
    for col in amenities.columns:
        if col == stop_key_field:
            continue
        if col.endswith("_STATUS"):
            out[col] = out[col].fillna("unknown")
        elif col.endswith("_RAW"):
            out[col] = out[col].fillna("")
        else:
            out[col] = out[col].fillna("UNKNOWN")
    return out


def count_amenity_statuses(
    logical_stops: pd.DataFrame,
    field_map: Mapping[str, str],
    labels: Mapping[str, str],
) -> pd.DataFrame:
    """Count present, absent, nearby, unknown and conflicting stops per amenity.

    Args:
        logical_stops: Logical stops after :func:`attach_stop_amenities`.
        field_map: GTFS amenity_type -> improvement column.
        labels: Improvement column -> display label.

    Returns:
        One row per ``*_STATUS`` column with a count per status and the total
        number of logical stops, so the counts always reconcile to the total.
    """
    statuses = ["present", "absent", "nearby", "unknown", "conflicting"]
    types = {field: amenity for amenity, field in field_map.items()}
    rows: List[Dict[str, Any]] = []
    for col in [c for c in logical_stops.columns if c.endswith("_STATUS")]:
        field = col[: -len("_STATUS")]
        if field in types:
            label = f"{labels.get(field, field)} (GTFS {types[field]})"
        else:
            label = field.lower().replace("_", "-")
        counts = logical_stops[col].value_counts()
        row: Dict[str, Any] = {"amenity": label}
        row.update({s: int(counts.get(s, 0)) for s in statuses})
        row["total"] = len(logical_stops)
        rows.append(row)
    return pd.DataFrame(rows, columns=["amenity", *statuses, "total"])


def compute_summary(
    logical_stops: pd.DataFrame,
    canonical_cols: Sequence[str],
    column_map: Mapping[str, str],
    whitelist_route_ids: Set[str],
    whitelist_short_names: List[str],
) -> Dict[str, Any]:
    """Compute the headline metrics requested in the summary report.

    Args:
        logical_stops: Deduplicated stops with route memberships and (optionally)
            improvement Y/N columns.
        canonical_cols: Canonical improvement column names (may be empty).
        column_map: Improvement display label -> canonical column name.
        whitelist_route_ids: Set of route_ids treated as the whitelist universe.
        whitelist_short_names: List of route_short_names for human-readable logging.

    Returns:
        Dictionary of metrics ready for serialisation/logging.
    """
    total = len(logical_stops)

    # Whitelist coverage: a stop is "on the whitelist" if any serving route_id
    # is in the resolved whitelist set.
    if whitelist_route_ids:
        wl_mask = logical_stops["route_ids"].apply(
            lambda s: bool(set(s.split(",")) & whitelist_route_ids) if s else False
        )
        whitelist_total = int(wl_mask.sum())
    else:
        wl_mask = pd.Series([False] * total, index=logical_stops.index)
        whitelist_total = 0

    per_improvement: Dict[str, Dict[str, Any]] = {}
    for label, col in column_map.items():
        if col not in logical_stops.columns:
            continue
        sys_count = int((logical_stops[col] == "Y").sum())
        wl_count = int(((logical_stops[col] == "Y") & wl_mask).sum()) if whitelist_total else 0
        per_improvement[label] = {
            "system_count": sys_count,
            "system_pct": (sys_count / total * 100.0) if total else 0.0,
            "whitelist_count": wl_count,
            "whitelist_pct": ((wl_count / whitelist_total * 100.0) if whitelist_total else 0.0),
        }

    return {
        "system_total_stops": total,
        "whitelist_short_names": sorted(whitelist_short_names),
        "whitelist_total_stops": whitelist_total,
        "whitelist_pct_of_system": ((whitelist_total / total * 100.0) if total else 0.0),
        "per_improvement": per_improvement,
        "improvements_supplied": bool(canonical_cols),
    }


def write_summary_txt(
    summary: Mapping[str, Any],
    blacklist_short_names: List[str],
    out_path: Path,
    inventory: Optional[Mapping[str, Any]] = None,
) -> None:
    """Write the human-readable text summary.

    *inventory* (stop_amenities.txt only) adds the source, a status table from
    :func:`count_amenity_statuses`, notes and the number of issues.
    """
    lines: List[str] = []
    lines.append(f"Run date: {pd.Timestamp.now():%Y-%m-%d %H:%M}")
    lines.append("")
    lines.append("System universe")
    lines.append("---------------")
    lines.append(f"Total logical stops (post-blacklist): {summary['system_total_stops']:,}")
    if blacklist_short_names:
        lines.append(f"Blacklist routes excluded: {', '.join(sorted(blacklist_short_names))}")
    else:
        lines.append("Blacklist routes excluded: (none)")
    lines.append("")

    if summary["whitelist_short_names"]:
        lines.append("Whitelist (priority) routes")
        lines.append("---------------------------")
        lines.append(f"Whitelist routes: {', '.join(summary['whitelist_short_names'])}")
        lines.append(f"Stops on whitelist routes:    {summary['whitelist_total_stops']:>8,}")
        lines.append(f"As % of system total:         {summary['whitelist_pct_of_system']:>7.1f}%")
        lines.append("")

    if summary["improvements_supplied"]:
        lines.append("Improvement coverage")
        lines.append("--------------------")
        header = (
            f"{'Improvement':<14}{'System #':>10}{'System %':>10}"
            f"{'Whitelist #':>14}{'Whitelist %':>14}"
        )
        lines.append(header)
        lines.append("-" * len(header))
        for label, stats in summary["per_improvement"].items():
            lines.append(
                f"{label:<14}{stats['system_count']:>10,}"
                f"{stats['system_pct']:>9.1f}%"
                f"{stats['whitelist_count']:>14,}"
                f"{stats['whitelist_pct']:>13.1f}%"
            )
    else:
        lines.append("Improvement coverage: (no improvements CSV supplied)")

    if inventory is not None:
        lines.append("")
        lines.append("Stop amenity inventory (proposed GTFS stop_amenities.txt, experimental)")
        lines.append("------------------------------------------------------------------------")
        lines.append(f"Source: {inventory['source']}")
        counts: pd.DataFrame = inventory["counts"]
        header = (
            f"{'Amenity':<34}{'Present':>8}{'Absent':>8}{'Nearby':>8}"
            f"{'Unknown':>9}{'Conflicting':>13}{'Total':>8}"
        )
        lines.append(header)
        lines.append("-" * len(header))
        for row in counts.to_dict("records"):
            lines.append(
                f"{row['amenity']:<34}{row['present']:>8,}{row['absent']:>8,}"
                f"{row['nearby']:>8,}{row['unknown']:>9,}{row['conflicting']:>13,}"
                f"{row['total']:>8,}"
            )
        lines.extend(inventory.get("notes", []))
        lines.append(
            f"Inventory issues: {inventory['issues']:,}"
            + (f" (see {inventory['issues_file']})" if inventory["issues"] else "")
        )

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# =============================================================================
# MAIN
# =============================================================================


def main() -> int:
    """Run the coverage summary pipeline.

    Returns:
        Process exit code: 0 on success, 1 on failure, including an
        unreadable stop amenity inventory.
    """
    logging.basicConfig(level=LOG_LEVEL, format="%(levelname)s | %(message)s")

    # Accept text paths too (notebooks, the planning runner).
    gtfs_path = Path(GTFS_PATH)
    output_dir = Path(OUTPUT_DIR)
    improvements_path = Path(IMPROVEMENTS_CSV) if IMPROVEMENTS_CSV else None
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load GTFS (only the files this analysis uses).
    gtfs_files = ("stops.txt", "routes.txt", "trips.txt", "stop_times.txt")
    validate_gtfs_files_exist(str(gtfs_path), files=gtfs_files)
    g = load_gtfs_data(str(gtfs_path), files=gtfs_files)
    stops = g["stops"]
    routes = g["routes"]
    trips = g["trips"]
    stop_times = g["stop_times"]

    stop_key_field = "stop_code" if USE_STOP_CODE else "stop_id"
    logging.info("Logical stop key: %s", stop_key_field)

    # 2. Resolve whitelist / blacklist route_ids from short names.
    blacklist_ids = resolve_route_ids_by_short_name(routes, ROUTE_BLACKLIST)
    whitelist_ids = resolve_route_ids_by_short_name(routes, ROUTE_WHITELIST)
    if ROUTE_WHITELIST and not whitelist_ids:
        logging.warning(
            "ROUTE_WHITELIST is non-empty (%s) but no tokens matched any "
            "route_short_name in routes.txt; whitelist metrics will be zero.",
            ", ".join(sorted(ROUTE_WHITELIST)),
        )

    # 3. Apply blacklist by dropping trips on those routes BEFORE building
    #    stop->route memberships, so stops served only by blacklisted routes
    #    drop out of the system universe entirely.
    if blacklist_ids:
        before = len(trips)
        trips = trips[~trips["route_id"].astype(str).isin(blacklist_ids)].copy()
        logging.info("Blacklist removed %d of %d trips.", before - len(trips), before)
        stop_times = stop_times[stop_times["trip_id"].isin(trips["trip_id"])].copy()

    # 4. Build stop -> serving routes mapping.
    stop_to_routes = build_stop_to_routes(stop_times, trips, routes)

    # 5. Restrict stops universe to those still served by at least one route
    #    after blacklisting (a stop served only by a blacklisted route is out).
    served_stop_ids = set(stop_to_routes["stop_id"].astype(str))
    stops_universe = stops[stops["stop_id"].astype(str).isin(served_stop_ids)].copy()
    logging.info(
        "Stops in universe (served, post-blacklist): %d of %d in stops.txt.",
        len(stops_universe),
        len(stops),
    )

    # 6. Collapse to logical stops (dedup).
    logical = collapse_to_logical_stops(stops_universe, stop_to_routes, stop_key_field)
    logging.info("Logical stops after dedup on %s: %d", stop_key_field, len(logical))

    # 7. Optional: attach improvements. An explicit file wins; otherwise the
    #    feed's own stop_amenities.txt is used when it has one.
    canonical_cols: List[str] = []
    column_map: Dict[str, str] = dict(IMPROVEMENT_COLUMNS)
    inventory: Optional[Dict[str, Any]] = None
    try:
        layout, inventory_path, source_label = locate_stop_amenities(improvements_path, gtfs_path)
    except ValueError as exc:
        logging.error("%s", exc)
        return 1
    if layout == "wide" and inventory_path is not None:
        improvements_df, canonical_cols = load_improvements(
            inventory_path,
            IMPROVEMENTS_JOIN_FIELD,
            IMPROVEMENT_COLUMNS,
            IMPROVEMENT_ALIASES,
        )
        logical = attach_improvements(
            logical,
            improvements_df,
            stop_key_field,
            IMPROVEMENTS_JOIN_FIELD,
            canonical_cols,
        )
    elif layout == "long" and inventory_path is not None:
        try:
            records, read_issues = read_stop_amenities(inventory_path)
            resolved, resolve_issues = resolve_stop_amenities(records, stops)
            by_key, key_issues = stop_amenities_by_key(resolved, stops_universe, stop_key_field)
        except ValueError as exc:
            logging.error("%s", exc)
            return 1
        wide = widen_stop_amenities(by_key, stop_key_field, GTFS_AMENITY_FIELDS)
        logical = attach_stop_amenities(logical, wide, stop_key_field)
        canonical_cols = list(GTFS_AMENITY_FIELDS.values())
        column_map = {k: v for k, v in IMPROVEMENT_COLUMNS.items() if v in canonical_cols}
        issues = pd.concat([read_issues, resolve_issues, key_issues], ignore_index=True)
        if not issues.empty:
            logging.warning(
                "%d stop_amenities.txt issue(s) by type: %s. See %s.",
                len(issues),
                issues["issue"].value_counts().to_dict(),
                ISSUES_CSV_NAME,
            )
        issues.to_csv(output_dir / ISSUES_CSV_NAME, index=False)
        resolved.to_csv(output_dir / INVENTORY_CSV_NAME, index=False)
        labels = {v: k for k, v in IMPROVEMENT_COLUMNS.items()}
        unmapped = [k for k, v in IMPROVEMENT_COLUMNS.items() if v not in canonical_cols]
        inventory = {
            "source": source_label,
            "counts": count_amenity_statuses(logical, GTFS_AMENITY_FIELDS, labels),
            "issues": len(issues),
            "issues_file": ISSUES_CSV_NAME,
            "notes": [
                "Present, absent and nearby follow draft amenity_status 1, 2 and 3. "
                "Unknown covers 0, blank and stops with no record.",
                "BENCH is filled from GTFS seating as a compatibility proxy. The proposal "
                "lists seating, not benches, so any seating counts.",
                "Conflicting means repeated records, platforms sharing the key, or a station "
                "and its stop disagree. It is never counted as present or absent.",
            ]
            + [f"{name} is not in stop_amenities.txt and was not evaluated." for name in unmapped],
        }
        for row in inventory["counts"].to_dict("records"):
            logging.info(
                "%s: %d present, %d absent, %d nearby, %d unknown, %d conflicting of %d stops.",
                row["amenity"],
                row["present"],
                row["absent"],
                row["nearby"],
                row["unknown"],
                row["conflicting"],
                row["total"],
            )

    # 8. Compute summary metrics.
    summary = compute_summary(
        logical_stops=logical,
        canonical_cols=canonical_cols,
        column_map=column_map,
        whitelist_route_ids=whitelist_ids,
        whitelist_short_names=ROUTE_WHITELIST,
    )

    # 8b. Log headline whitelist metric to console, independent of improvements.
    if ROUTE_WHITELIST:
        logging.info(
            "Whitelist stops: %d of %d system stops (%.1f%%).",
            summary["whitelist_total_stops"],
            summary["system_total_stops"],
            summary["whitelist_pct_of_system"],
        )

    # 9. Write outputs.
    txt_path = output_dir / SUMMARY_TXT_NAME
    csv_path = output_dir / DETAIL_CSV_NAME
    write_summary_txt(summary, ROUTE_BLACKLIST, txt_path, inventory)
    logical.to_csv(csv_path, index=False)

    logging.info("Wrote summary: %s", txt_path)
    logging.info("Wrote detail:  %s", csv_path)
    logging.info("Script completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
