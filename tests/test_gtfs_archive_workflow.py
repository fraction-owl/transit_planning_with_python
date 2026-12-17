"""Archive checks on small local schedules with independent expected dates."""

from __future__ import annotations

import csv
from pathlib import Path
from zipfile import ZipFile

import pytest

import run_planning_tools as runner
from scripts.field_tools import gtfs_service_change_dates as archive


def revision(
    root: Path,
    name: str,
    start: str,
    end: str,
    time: str = "07:00:00",
    sid: str = "1",
    exception: str = "",
    zipped: bool = False,
) -> Path:
    files = {
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        f"start_date,end_date\n{sid},1,1,1,1,1,1,1,{start},{end}\n",
        "agency.txt": "agency_name,agency_timezone\nTest,America/New_York\n",
        "feed_info.txt": f"feed_version,feed_start_date,feed_end_date\n{name},{start},{end}\n",
        "routes.txt": "route_id,route_short_name\nr,01\n",
        "stops.txt": "stop_id,stop_code\na,0001\nb,0002\n",
        "trips.txt": f"trip_id,service_id,route_id\n{name},{sid},r\n",
        "stop_times.txt": "trip_id,stop_sequence,stop_id,arrival_time,departure_time\n"
        f"{name},1,a,{time},{time}\n{name},2,b,08:00:00,08:00:00\n",
    }
    if exception:
        files["calendar_dates.txt"] = "service_id,date,exception_type\n" + exception + "\n"
    root.mkdir(exist_ok=True, parents=True)
    if zipped:
        path = root / (name + ".zip")
        with ZipFile(path, "w") as z:
            for key, body in files.items():
                z.writestr("wrapper/" + key, body)
        return path
    path = root / name
    path.mkdir()
    for key, body in files.items():
        (path / key).write_text(body, encoding="utf-8")
    return path


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def check(root: Path, *more: str) -> int:
    return archive.main(
        [
            "--current",
            str(root / "now"),
            "--feeds-dir",
            str(root / "history"),
            "--output-dir",
            str(root / "out"),
            *more,
        ]
    )


def test_schedule_changed_without_id_change(tmp_path: Path) -> None:
    revision(tmp_path / "history", "A", "20250101", "20250107", zipped=True)
    revision(tmp_path / "now", "B", "20250108", "20250114", time="07:02:00")
    assert check(tmp_path) == 0
    out = tmp_path / "out"
    assert len(rows(out / "daily_service.csv")) == 14
    changes = rows(out / "route_changes.csv")
    assert len(changes) == 7
    assert {x["change"] for x in changes} == {"changed"}
    assert {x["route"] for x in changes} == {"01"}


def test_only_ids_changed(tmp_path: Path) -> None:
    revision(tmp_path / "history", "A", "20250101", "20250107", sid="NA")
    revision(tmp_path / "now", "B", "20250108", "20250114", sid="09", time="7:00:00")
    assert check(tmp_path) == 0
    assert rows(tmp_path / "out/route_changes.csv") == []


@pytest.mark.parametrize(
    "end,exception,problem",
    [
        ("20250108", "", "Overlapping"),
        ("20250106", "", "No scheduled"),
        ("20250107", "1,20250105,2", "No scheduled"),
        ("20250107", "1,20250108,1", "extend beyond"),
        ("20250107", "1,20250108,3", "exception_type"),
    ],
)
def test_blocked_dates(tmp_path: Path, end: str, exception: str, problem: str) -> None:
    revision(tmp_path / "history", "A", "20250101", end, exception=exception)
    revision(tmp_path / "now", "B", "20250108", "20250114")
    assert check(tmp_path) == 2
    issues = rows(tmp_path / "out/archive_issues.csv")
    assert any(problem in x["problem"] for x in issues)
    assert not (tmp_path / "out/daily_service.csv").exists()


def test_hidden_missing_feed(tmp_path: Path) -> None:
    revision(tmp_path / "history", "A", "20250101", "20250114")
    revision(tmp_path / "now", "C", "20250115", "20250121")
    expected = tmp_path / "changes.csv"
    expected.write_text("start_date,feed_version\n2025-01-08,B\n")
    assert check(tmp_path, "--expected-periods", str(expected), "--check-only") == 2
    assert "2025-01-08" in (tmp_path / "out/archive_issues.csv").read_text()


def test_bad_zip_among_good_versions(tmp_path: Path) -> None:
    revision(tmp_path / "history", "A", "20250101", "20250107")
    revision(tmp_path / "now", "B", "20250108", "20250114")
    (tmp_path / "history/bad.zip").write_bytes(b"not a ZIP")
    assert check(tmp_path) == 2
    assert rows(tmp_path / "out/archive_issues.csv")[0]["feed"] == "bad.zip"


def test_runner_rejects_multiple_current_feeds(tmp_path: Path) -> None:
    revision(tmp_path, "A", "20250101", "20250107")
    revision(tmp_path, "B", "20250108", "20250114", zipped=True)
    with pytest.raises(ValueError, match="one ZIP"):
        runner.current_feed(tmp_path)


def test_auto_selects_history(tmp_path: Path) -> None:
    runner.templates(tmp_path)
    path = tmp_path / "input_paths.txt"
    current = revision(tmp_path / "now", "B", "20250108", "20250114", zipped=True)
    path.write_text(
        path.read_text()
        .replace("gtfs_current = \n", "gtfs_current = now\n")
        .replace("gtfs_historical = \n", "gtfs_historical = history\n")
    )
    cfg = runner.settings_from(tmp_path)
    assert Path(cfg["gtfs"]) == current.resolve()
    assert "archive" in runner.selection(cfg)
