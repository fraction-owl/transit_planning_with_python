"""Generate two tiny GTFS ZIP fixtures that test alternate stop join keys.

Run from the repository root::

    python dev_tools/generate_stop_upgrade_join_fixtures.py

The actual AVL/APC sample is read, never rewritten. Output is deterministic.
The non-join key deliberately contains a permutation of the ridership IDs:
joining on the *wrong* field returns misleading matches instead of no match.
"""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path
from typing import Dict, List, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
RIDERSHIP = ROOT / "tests/fixtures/avl_apc_exports/stop_usage_by_stop_id_sample.csv"
FIXTURES = ROOT / "tests/fixtures/stop_upgrades_join_modes"
EXPECTED_STOP_IDS = ("1257", "2169", "9839", "8434", "5572")

# The amenity inventory describes the physical stop indexed by the *source*
# ridership STOP_ID. It is re-keyed to the GTFS stop_id for each generated feed.
# 0 = unknown; 1 = present; 2 = absent; 3 = nearby (not installed at stop).
STATUS_BY_STOP: Dict[str, Dict[str, str]] = {
    "1257": {"shelter": "1", "seating": "1", "waste-containers": "2"},
    "2169": {"shelter": "2", "seating": "2", "waste-containers": "1"},
    "9839": {"shelter": "0", "seating": "3", "waste-containers": "2"},
    "8434": {"shelter": "3", "seating": "1", "waste-containers": "0"},
    "5572": {"shelter": "2", "seating": "2", "waste-containers": "3"},
    "9000": {"shelter": "1", "seating": "1", "waste-containers": "1"},
}


def _csv_bytes(columns: Sequence[str], rows: Sequence[Mapping[str, object]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(columns), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _read_source_stops() -> List[Dict[str, str]]:
    with RIDERSHIP.open("r", newline="", encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    ids = [row["STOP_ID"].strip() for row in rows]
    if tuple(ids) != EXPECTED_STOP_IDS:
        raise ValueError(
            "AVL/APC fixture STOP_ID values have changed. Review the expected "
            "amenity decisions and update EXPECTED_STOP_IDS before regenerating."
        )
    if len(set(ids)) != len(ids):
        raise ValueError("STOP_ID values must be unique for this five-stop fixture.")
    return rows


def _tables(mode: str, source_rows: Sequence[Mapping[str, str]]) -> Dict[str, bytes]:
    if mode not in ("stop_code", "stop_id"):
        raise ValueError("mode must be stop_code or stop_id")

    ids = [row["STOP_ID"] for row in source_rows]
    rotated = ids[1:] + ids[:1]
    stops: List[Dict[str, str]] = []
    amenities: List[Dict[str, str]] = []
    stop_times: List[Dict[str, str]] = []
    for i, (row, other_key) in enumerate(zip(source_rows, rotated)):
        source_id = row["STOP_ID"]
        gtfs_id = source_id if mode == "stop_id" else other_key
        stop_code = source_id if mode == "stop_code" else other_key
        stops.append(
            {
                "stop_id": gtfs_id,
                "stop_code": stop_code,
                "stop_name": row["STOP_NAME"],
                "stop_lat": f"{38.8600 + 0.005 * i:.4f}",
                "stop_lon": f"{-77.3500 + 0.003 * i:.4f}",
            }
        )
        for amenity, status in STATUS_BY_STOP[source_id].items():
            amenities.append(
                {"stop_id": gtfs_id, "amenity_type": amenity, "amenity_status": status}
            )
        t = 8 * 60 + 10 * i
        hhmm = f"{t // 60:02d}:{t % 60:02d}:00"
        stop_times.append(
            {
                "trip_id": "T1",
                "arrival_time": hhmm,
                "departure_time": hhmm,
                "stop_id": gtfs_id,
                "stop_sequence": str(i + 1),
            }
        )

    # Sixth inventory-only stop checks the Missing Ridership tab. It does not
    # affect the five records that participate in the join-key collision test.
    stops.append(
        {
            "stop_id": "9000",
            "stop_code": "9000",
            "stop_name": "Fixture-only Stop (no ridership)",
            "stop_lat": "38.8850",
            "stop_lon": "-77.3350",
        }
    )
    for amenity, status in STATUS_BY_STOP["9000"].items():
        amenities.append({"stop_id": "9000", "amenity_type": amenity, "amenity_status": status})
    stop_times.append(
        {
            "trip_id": "T1",
            "arrival_time": "08:50:00",
            "departure_time": "08:50:00",
            "stop_id": "9000",
            "stop_sequence": "6",
        }
    )

    data = {
        "agency.txt": _csv_bytes(
            ("agency_id", "agency_name", "agency_url", "agency_timezone"),
            [
                {
                    "agency_id": "MOCK",
                    "agency_name": "Mock Transit",
                    "agency_url": "https://example.org",
                    "agency_timezone": "America/New_York",
                }
            ],
        ),
        "calendar.txt": _csv_bytes(
            (
                "service_id",
                "monday",
                "tuesday",
                "wednesday",
                "thursday",
                "friday",
                "saturday",
                "sunday",
                "start_date",
                "end_date",
            ),
            [
                {
                    "service_id": "WD",
                    "monday": 1,
                    "tuesday": 1,
                    "wednesday": 1,
                    "thursday": 1,
                    "friday": 1,
                    "saturday": 0,
                    "sunday": 0,
                    "start_date": "20260101",
                    "end_date": "20261231",
                }
            ],
        ),
        "routes.txt": _csv_bytes(
            ("route_id", "agency_id", "route_short_name", "route_long_name", "route_type"),
            [
                {
                    "route_id": "R1",
                    "agency_id": "MOCK",
                    "route_short_name": "1",
                    "route_long_name": "Stop Amenity Test",
                    "route_type": 3,
                }
            ],
        ),
        "trips.txt": _csv_bytes(
            ("route_id", "service_id", "trip_id"),
            [{"route_id": "R1", "service_id": "WD", "trip_id": "T1"}],
        ),
        "stops.txt": _csv_bytes(
            ("stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"), stops
        ),
        "stop_times.txt": _csv_bytes(
            ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"),
            stop_times,
        ),
        # Experimental google/transit#608, not part of the official GTFS spec.
        "stop_amenities.txt": _csv_bytes(("stop_id", "amenity_type", "amenity_status"), amenities),
    }
    return data


def generate_feeds(output_folder: Path = FIXTURES) -> None:
    """Write byte-for-byte reproducible fixtures under output_folder."""
    output_folder.mkdir(parents=True, exist_ok=True)
    source_rows = _read_source_stops()
    for mode in ("stop_code", "stop_id"):
        destination = output_folder / f"gtfs_{mode}_join.zip"
        with zipfile.ZipFile(destination, "w") as archive:
            for filename, content in sorted(_tables(mode, source_rows).items()):
                info = zipfile.ZipInfo(filename, date_time=(2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, content)
        label = destination.relative_to(ROOT) if destination.is_relative_to(ROOT) else destination
        print(f"Wrote {label}")


if __name__ == "__main__":
    generate_feeds()
