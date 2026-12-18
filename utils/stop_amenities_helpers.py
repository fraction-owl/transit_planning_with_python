"""Canonical helpers for the proposed GTFS stop_amenities.txt and stop improvement standards.

The file follows the station and stop amenities proposal (google/transit issue
#608, as reviewed on December 17, 2026). It is experimental and not part of the
official GTFS Schedule reference, so field names and values may still change.
Scripts copy these functions, and RECOGNIZED_AMENITY_TYPES, verbatim instead
of importing them.
"""

from __future__ import annotations

import csv
import difflib
import io
import logging
import math
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import pandas as pd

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

# -----------------------------------------------------------------------------
# REUSABLE FUNCTIONS
# -----------------------------------------------------------------------------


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
