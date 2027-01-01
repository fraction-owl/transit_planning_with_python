"""Check one monthly NTD route export and calculate independent productivity measures.

Run with the planning runner's ntd job or edit the configuration and run this file.
Use one values-only sheet with row 1 headers and one row per route, service period
and distinct schedule. Keep different schedules only when their days are additive.
DAYS may be fractional. ACTUAL_TRIPS, ASCH_TRIPS and REV_MILES are daily averages.
MTH_BOARD, MTH_REV_HOURS and MTH_PASS_MILES are monthly totals. Supply MTH_REV_MILES
instead of REV_MILES for monthly vehicle revenue miles. No APC is needed.

Outputs are local CSVs with matching run logs. The flags file identifies source
cells without repeating counts. Detail and productivity files contain agency data.
"""

from __future__ import annotations

import calendar
import logging
import math
import re
import zipfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

# === BEGIN CONFIG ===
WORKBOOK = ""
REPORT_MONTH = ""  # YYYY-MM
OUTPUT_DIR = "ntd_results"
REQUIRE_RUN_LOG = True
ROUTES: dict[str, str] | None = None  # GTFS IDs and short names supplied by the runner.
EXCLUDED: list[str] = []
# === END CONFIG ===

DAY_CODES = {
    "weekday": "Weekday",
    "weekdays": "Weekday",
    "wkdy": "Weekday",
    "wkday": "Weekday",
    "saturday": "Saturday",
    "sat": "Saturday",
    "sunday": "Sunday",
    "sun": "Sunday",
    "holiday": "Holiday",
    "hol": "Holiday",
}
RATIOS = {
    "Daily boardings": "DAYS",
    "PPH": "MTH_REV_HOURS",
    "PPT actual": "ACTUAL_TRIPS",
    "PPT scheduled": "ASCH_TRIPS",
    "PPM": "REV_MILES",
}
DAILY = {"ACTUAL_TRIPS", "ASCH_TRIPS", "REV_MILES"}
COLUMNS = ["MTH_BOARD", *RATIOS.values(), "MTH_PASS_MILES", "MTH_REV_MILES"]
TRIP_LENGTH = "Avg trip length mi"
LOAD = "Avg onboard load"
DIAGNOSTICS = [
    "route",
    "period",
    "service_period",
    "flag",
    "workbook",
    "sheet",
    "excel_row",
    "cell",
    "field",
    "reason",
    "affected_metrics",
]
NUMBER = re.compile(r"[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)")
Matcher = Callable[[str], tuple[str, str]]


def number(value: Any) -> float | None:
    """Accept native numbers and US decimal text with valid thousands groups only."""
    if isinstance(value, str):
        value = value.strip()
        if not NUMBER.fullmatch(value):
            return None
        value = value.replace(",", "")
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def normalize_route(value: Any) -> str:
    """Preserve leading zeroes and remove only a spreadsheet integer suffix."""
    return re.sub(r"\.0$", "", str(value).strip().upper().replace(" ", ""))


def route_index(routes: dict[str, str] | None, excluded: list[str]) -> Matcher:
    """Allow a unique ID or public short name, retaining unresolved rows for review."""
    names: dict[str, set[str]] = defaultdict(set)
    for rid, short in (routes or {}).items():
        for label in (rid, short):
            if label:
                names[normalize_route(label)].add(rid)

    def match(label: str) -> tuple[str, str]:
        if routes is None:
            return "", "Unchecked"
        ids = names[normalize_route(label)]
        if len(ids) != 1:
            return "", "Ambiguous" if ids else "Unmatched"
        rid = next(iter(ids))
        return rid, "Excluded" if rid in excluded else "Passenger"

    return match


def month_of(value: Any) -> str:
    """Read an Excel date or an explicit month and year without guessing from day numbers."""
    if isinstance(value, date):
        return value.strftime("%Y-%m")
    text = str(value).strip().replace("_", "-")
    for fmt in (
        "%Y-%m",
        "%Y/%m",
        "%m-%Y",
        "%Y%m",
        "%Y-%m-%d",
        "%Y%m%d",
        "%m/%Y",
        "%m/%y",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%b-%Y",
        "%b-%y",
        "%B-%Y",
        "%B-%y",
        "%b %Y",
        "%b %y",
        "%B %Y",
        "%B %y",
    ):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m")
        except ValueError:
            continue
    return ""


def filename_months(source: Path) -> set[str]:
    """Allow a single explicit year/month label when the workbook omits MTH_YR."""
    tokens = re.findall(r"[A-Za-z]+|[0-9]+", source.stem)
    found = set()
    for i, token in enumerate(tokens):
        if re.fullmatch(r"20[0-9]{4}", token):
            found.add(month_of(token))
        if re.fullmatch(r"20[0-9]{2}", token):
            for neighbor in tokens[max(0, i - 1) : i + 2]:
                if neighbor != token:
                    key = month_of(neighbor + "-" + token)
                    if neighbor.isdigit() and len(neighbor) <= 2:
                        key = month_of(token + "-" + neighbor)
                    if key:
                        found.add(key)
    return found


def affected(field: str, monthly_miles: bool = False) -> str:
    """Identify exactly which ratios depend on a source column."""
    miles = {"MTH_REV_MILES"} if monthly_miles else {"REV_MILES", "DAYS"}
    inputs = {
        name: {"MTH_BOARD", denom} | ({"DAYS"} if denom in DAILY else set())
        for name, denom in RATIOS.items()
    }
    inputs["PPM"] = {"MTH_BOARD"} | miles
    inputs[TRIP_LENGTH] = {"MTH_PASS_MILES", "MTH_BOARD"}
    inputs[LOAD] = {"MTH_PASS_MILES"} | miles
    return ", ".join(name for name, fields in inputs.items() if field in fields) or "None"


def distance_measures(
    passenger: float | None, boards: float | None, miles: float | None
) -> dict[str, Any]:
    """Divide unrounded, compatible totals independently and explain unavailable results."""
    results: dict[str, Any] = {}
    for metric, denom, label in (
        (TRIP_LENGTH, boards, "boardings"),
        (LOAD, miles, "vehicle revenue miles"),
    ):
        value = None
        reason = ""
        if passenger is None or not math.isfinite(passenger) or passenger < 0:
            reason = "Missing or invalid passenger miles"
        elif denom is None or not math.isfinite(denom) or denom <= 0:
            reason = f"Missing or nonpositive {label}"
        elif not math.isfinite(passenger / denom):
            reason = "Ratio out of range"
        else:
            value = passenger / denom
        results[metric] = value
        results[metric + " reason"] = reason
    return results


def revenue_miles(row: dict[str, Any], monthly: bool) -> float | None:
    """Scale daily mileage by this schedule's days exactly once."""
    miles = row.get("MTH_REV_MILES" if monthly else "REV_MILES")
    days = 1 if monthly else row["DAYS"]
    if miles is None or miles <= 0 or days is None or days <= 0:
        return None
    return miles * days if math.isfinite(miles * days) else None


def read_detail(source: Path, month: str) -> tuple[pd.DataFrame, pd.DataFrame, str]:
    """Validate source keys before grouping. Preserve worksheet row numbers through skips."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError("Supply REPORT_MONTH as YYYY-MM.")
    if source.suffix.lower() not in {".xlsx", ".xlsm"} or not source.is_file():
        raise ValueError(f"Choose an existing .xlsx or .xlsm workbook. Got {source}.")
    first = date.fromisoformat(month + "-01")
    limit = calendar.monthrange(first.year, first.month)[1]
    details: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    seen: dict[tuple[str, str, str], int] = {}
    unnamed: dict[tuple[str, str], int] = {}
    first_row: dict[tuple[str, str], int] = {}
    converted: Counter[str] = Counter()
    skipped = []
    fallback = False
    with closing(load_workbook(source, read_only=True, data_only=True, keep_links=False)) as book:
        if len(book.sheetnames) != 1 or len(book.worksheets) != 1:
            raise ValueError(f"{source.name} needs one detail sheet. Found {book.sheetnames}.")
        sheet = book.worksheets[0]
        rows = sheet.iter_rows()
        headers = [str(c.value or "").strip().upper().replace(" ", "_") for c in next(rows, ())]
        cols = {key: i for i, key in enumerate(headers) if key}
        missing = {"ROUTE_NAME", "SERVICE_PERIOD", "DAYS", "MTH_BOARD"} - cols.keys()
        monthly_miles = "MTH_REV_MILES" in cols and "REV_MILES" not in cols
        repeated = [k for k, count in Counter(headers).items() if k and count > 1]
        where = f"{source.name} / {sheet.title}"
        if missing or repeated:
            raise ValueError(f"{where} row 1. Missing {sorted(missing)}, duplicate {repeated}.")
        for row_no, cells in enumerate(rows, 2):
            row = {k: cells[i].value for k, i in cols.items()}
            count = sum(v is not None and bool(str(v).strip()) for v in row.values())
            if not count:
                continue
            route = normalize_route(row["ROUTE_NAME"] if row["ROUTE_NAME"] is not None else "")
            if count == 1 or re.fullmatch(r"(?:SUB|GRAND)?TOTALS?:?", route):
                skipped.append(row_no)
                continue
            at = f"{where} row {row_no}"
            day = DAY_CODES.get(str(row["SERVICE_PERIOD"]).strip().lower())
            if not route or not day:
                raise ValueError(
                    f"{at}. Check ROUTE_NAME and SERVICE_PERIOD (weekday, Sat, Sun, holiday)."
                )
            tag = row.get("MTH_YR")
            if tag is None or not str(tag).strip():
                if filename_months(source) != {month}:
                    raise ValueError(f"{at}. Supply MTH_YR or a single month in the filename.")
                fallback = True
            elif month_of(tag) != month:
                raise ValueError(f"{at}. MTH_YR {tag!r} conflicts with {month} or is unreadable.")
            schedule = str(row.get("SCHEDULE_NAME") or "").strip().casefold()
            key = (route, day, schedule)
            pair = (route, day)
            previous = (
                seen.get(key)
                or unnamed.get(pair)
                or (first_row.get(pair) if not schedule else None)
            )
            if previous is not None:
                raise ValueError(
                    f"{where} rows {previous}, {row_no}. Duplicate {route} {day}. "
                    "Remove repeated rows or identify distinct schedules with SCHEDULE_NAME."
                )
            seen[key] = row_no
            first_row.setdefault(pair, row_no)
            if not schedule:
                unnamed[pair] = row_no
            row.update(ROUTE_NAME=route, SERVICE_PERIOD=day, EXCEL_ROW=row_no, period=month)
            flags = []
            for field in COLUMNS:
                if field not in cols or (field == "MTH_REV_MILES" and not monthly_miles):
                    continue
                raw = row[field]
                value = number(raw)
                if value is not None and isinstance(raw, str) and "," in raw:
                    converted[field] += 1
                reason = ""
                if cells[cols[field]].data_type == "e":
                    reason = "Excel error. Check the source calculation."
                elif value is None:
                    reason = (
                        "Blank or uncached formula. Supply a value."
                        if raw is None or not str(raw).strip()
                        else "Expected a finite number. Check decimal and thousands separators."
                    )
                elif value < 0:
                    reason = "Negative value. Verify the source."
                elif value == 0 and field not in {"MTH_PASS_MILES", "MTH_BOARD"}:
                    reason = "Zero denominator. Confirm service and units."
                elif value == 0 and field == "MTH_BOARD" and (number(row["DAYS"]) or 0) > 0:
                    reason = "Zero boardings with service. Verify counts."
                row[field] = value
                if reason:
                    code = "invalid_" + field.lower()
                    if field == "MTH_BOARD" and value == 0:
                        code = "zero_ridership_nonzero_days"
                    flags.append(code)
                    issues.append(
                        dict(
                            route=route,
                            period=month,
                            service_period=day,
                            flag=code,
                            workbook=source.name,
                            sheet=sheet.title,
                            excel_row=row_no,
                            cell=f"{get_column_letter(cols[field] + 1)}{row_no}",
                            field=field,
                            reason=reason,
                            affected_metrics=affected(field, monthly_miles),
                        )
                    )
            row["DATA_FLAGS"] = ", ".join(flags)
            row["Revenue mi"] = revenue_miles(row, monthly_miles)
            row.update(
                distance_measures(row.get("MTH_PASS_MILES"), row["MTH_BOARD"], row["Revenue mi"])
            )
            details.append(row)
    if not details:
        raise ValueError(f"{where}. No route detail rows.")
    data = pd.DataFrame(details)
    days = data.DAYS.astype(float)
    days = days.where(days.gt(0)).groupby(data.ROUTE_NAME).sum()
    over = days[(days - limit).round(9) > 0.05]
    if len(over):
        raise ValueError(f"{where}. DAYS exceed {limit} for {list(over.index)}. Check schedules.")
    flags_table = pd.DataFrame(issues, columns=pd.Index(DIAGNOSTICS))
    rounded = days[(days - limit).round(9) > 0]
    summary = [
        f"{where} | {len(data)} detail rows",
        "Month from filename" if fallback else "Verified MTH_YR",
        f"{sum(converted.values())} comma-formatted text cells parsed",
    ]
    if converted:
        summary.append(", ".join(f"{k} {n}" for k, n in sorted(converted.items())))
    if len(rounded):
        summary.append(f"DAYS over calendar limit within 0.05 for {list(rounded.index)}")
    if skipped:
        summary.append(f"Skipped report or single-cell rows {skipped}")
    missing = set(RATIOS.values()) - cols.keys()
    if monthly_miles:
        missing.discard("REV_MILES")
    absent = sorted(missing)
    if "MTH_PASS_MILES" not in cols:
        summary.append("No MTH_PASS_MILES. Trip length and onboard load unavailable")
    if monthly_miles:
        summary.append("Using monthly MTH_REV_MILES")
    elif "MTH_REV_MILES" in cols:
        summary.append("Using daily REV_MILES. Ignored MTH_REV_MILES")
    if absent:
        summary.append("Missing columns " + ", ".join(f"{k} ({affected(k)})" for k in absent))
    if issues:
        groups = flags_table[["route", "service_period"]].drop_duplicates()
        counts = Counter(i["field"] for i in issues)
        summary.append(
            f"{len(issues)} flags in {len(groups)} route/day groups. "
            + ", ".join(f"{k} {n}" for k, n in sorted(counts.items()))
            + ". See ntd_flags.csv"
        )
    else:
        summary.append("0 cell flags")
    data.attrs["review"] = bool(issues or absent or skipped or fallback or len(rounded))
    return data, flags_table, " | ".join(summary)


def total(frame: pd.DataFrame, field: str) -> float | None:
    """Withhold an incomplete sum without losing genuine zero counts."""
    if field not in frame or frame.empty:
        return None
    series = frame[field]
    if series.isna().any() or (series < 0).any():
        return None
    zeros_allowed = field in {"MTH_BOARD", "MTH_PASS_MILES", "Boardings", "Passenger mi"}
    if not zeros_allowed and (series == 0).any():
        return None
    if field in DAILY:
        if frame.DAYS.isna().any() or (frame.DAYS <= 0).any():
            return None
        series = series * frame.DAYS
    value = float(series.sum())
    return value if math.isfinite(value) else None


def by_day(data: pd.DataFrame, match: Matcher) -> pd.DataFrame:
    """Use complete sums for each ratio independently, including split schedules."""
    rows = []
    for (route, day), group in data.groupby(["ROUTE_NAME", "SERVICE_PERIOD"], sort=True):
        rid, status = match(str(route))
        warnings = sorted({f for value in group.DATA_FLAGS for f in value.split(", ") if f})

        boards = total(group, "MTH_BOARD")
        passenger = total(group, "MTH_PASS_MILES")
        values = {field: total(group, field) for field in RATIOS.values() if field != "REV_MILES"}
        values["REV_MILES"] = total(group, "Revenue mi")
        row = {
            "NTD route": route,
            "Route ID": rid,
            "Match": status,
            "Day": day,
            "Days": values["DAYS"],
            "Boardings": boards,
            "Revenue h": values["MTH_REV_HOURS"],
            "Actual trips": values["ACTUAL_TRIPS"],
            "Scheduled trips": values["ASCH_TRIPS"],
            "Revenue mi": values["REV_MILES"],
        }
        for name, field in RATIOS.items():
            denom = values[field]
            value = boards / denom if boards is not None and denom and denom > 0 else None
            row[name] = round(value, 4) if value is not None and math.isfinite(value) else None
        row["Flags"] = ", ".join(warnings)
        row["Excel rows"] = ", ".join(map(str, group.EXCEL_ROW))
        row["Month"] = group.period.iloc[0]
        row["Passenger mi"] = passenger
        row.update(distance_measures(passenger, boards, values["REV_MILES"]))
        rows.append(row)
    result = pd.DataFrame(rows)
    overlapping = result["Route ID"].ne("") & result.duplicated(["Route ID", "Day"], keep=False)
    # Different source labels can map to one GTFS ID across multiple day types.
    # Apply the calendar limit to the combined route too, excluding known duplicates.
    first = date.fromisoformat(data.period.iloc[0] + "-01")
    limit = calendar.monthrange(first.year, first.month)[1]
    matched = result[~overlapping & result.Match.eq("Passenger")]
    days = matched.Days.astype(float).groupby(matched["Route ID"]).sum()
    excess = days.index[(days - limit).round(9) > 0.05]
    result.loc[overlapping | result["Route ID"].isin(excess), "Match"] = "Overlapping keys"
    return result


def monthly_totals(table: pd.DataFrame, feed_count: int | None = None) -> pd.DataFrame:
    """Summarize reported service, counting each eligible route/day at most once."""
    (month,) = table["Month"].unique()
    standalone = table.Match.eq("Unchecked").all()
    key = "NTD route" if standalone else "Route ID"
    eligible = "Unchecked" if standalone else "Passenger"
    rows = []

    def summarize(group: pd.DataFrame, route: str = "", day: str = "All") -> None:
        included = group[group.Match == eligible]
        skipped = group[group.Match != eligible].Match.value_counts()
        passenger = total(included, "Passenger mi")
        boards = total(included, "Boardings")
        miles = total(included, "Revenue mi")
        rows.append(
            {
                "Month": month,
                "Scope": "Route" if route else "System",
                "Route ID": "" if standalone else route,
                "NTD route": route if standalone else "",
                "Day": day,
                "Basis": "Reported rows, unchecked" if standalone else "Reported passenger matches",
                "Included routes": included[key].nunique(),
                "Feed passenger routes": feed_count if not route and day == "All" else None,
                "Included groups": len(included),
                "Omitted groups": len(group) - len(included),
                "Omissions": ", ".join(f"{name} ({count})" for name, count in skipped.items()),
                "Passenger mi": passenger,
                "Boardings": boards,
                "Revenue mi": miles,
                **distance_measures(passenger, boards, miles),
            }
        )

    for route, group in table.groupby(key):
        if route and group.Match.isin([eligible, "Overlapping keys"]).any():
            summarize(group, route=str(route))
    for day, group in table.groupby("Day"):
        summarize(group, day=str(day))
    summarize(table)
    return pd.DataFrame(rows)


def export(table: pd.DataFrame, path: Path, source: Path, month: str) -> None:
    """Save each table and its corresponding source and settings log."""
    settings = dict(
        WORKBOOK=str(source.resolve()),
        REPORT_MONTH=month,
        OUTPUT_DIR=str(path.parent.resolve()),
        REQUIRE_RUN_LOG=REQUIRE_RUN_LOG,
        ROUTES=ROUTES,
        EXCLUDED=EXCLUDED,
    )
    log = path.with_name(path.stem + "_runlog.txt")
    try:
        log.write_text(
            "# === BEGIN CONFIG ===\n"
            + "".join(f"{k} = {v!r}\n" for k, v in settings.items())
            + "# === END CONFIG ===\n"
            + f"Rows = {len(table)}\n"
            + "Daily inputs = ACTUAL_TRIPS, ASCH_TRIPS, REV_MILES\n"
            + "Monthly inputs = MTH_BOARD, MTH_REV_HOURS, MTH_PASS_MILES, "
            + "MTH_REV_MILES (only if REV_MILES absent)\n",
            encoding="utf-8",
        )
    except OSError:
        if REQUIRE_RUN_LOG:
            raise
        logging.warning("Could not write %s", log)
    table.to_csv(path, index=False, encoding="utf-8-sig")


def main(*, validate_only: bool = False) -> int:
    """Run from the configuration block or the planning runner's isolated adapter."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    source, dest = Path(WORKBOOK), Path(OUTPUT_DIR)
    try:
        data, flags, summary = read_detail(source, REPORT_MONTH)
        result = by_day(data, route_index(ROUTES, EXCLUDED))
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        logging.error("%s | %s", source, exc)
        return 2
    dest.mkdir(parents=True, exist_ok=True)
    export(flags, dest / "ntd_flags.csv", source, REPORT_MONTH)
    unresolved = result[~result.Match.isin(["Passenger", "Excluded", "Unchecked"])]
    if len(unresolved):
        summary += f" | {len(unresolved)} unresolved matches. Check ROUTE_NAME at Excel rows "
        summary += ", ".join(unresolved["Excel rows"].head(8))
        if len(unresolved) > 8:
            summary += " (first eight groups)"
    if not validate_only:
        export(data, dest / "ntd_detail.csv", source, REPORT_MONTH)
        export(result, dest / "ntd_by_day.csv", source, REPORT_MONTH)
        feed_count = len(set(ROUTES).difference(EXCLUDED)) if ROUTES is not None else None
        totals = monthly_totals(result, feed_count)
        export(totals, dest / "ntd_totals.csv", source, REPORT_MONTH)
        summary += " | See ntd_by_day.csv and ntd_totals.csv"
    logger = logging.warning if data.attrs["review"] or len(unresolved) else logging.info
    logger("%s", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
