"""Tests for the route-list loaders."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from scripts.ridership_tools.trip_cut_savings import read_route_list
from utils.gtfs_helpers import (
    load_event_route_ids,
    load_express_route_ids,
    load_non_revenue_route_ids,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NON_REVENUE_FIXTURE = FIXTURES / "planning_settings" / "non_revenue_routes.txt"
EVENT_FIXTURE = FIXTURES / "planning_settings" / "event_routes.txt"
EXPRESS_FIXTURE = FIXTURES / "planning_settings" / "express_routes.txt"


def test_load_express_route_ids_reads_fixture() -> None:
    # The fixture annotates one route inline; the express loader drops text after "#".
    assert load_express_route_ids(None, str(EXPRESS_FIXTURE)) == {"101", "303"}


def test_load_non_revenue_route_ids_reads_fixture() -> None:
    assert load_non_revenue_route_ids(None, str(NON_REVENUE_FIXTURE)) == {"990", "991", "992"}


def test_load_event_route_ids_reads_fixture() -> None:
    assert load_event_route_ids(None, str(EVENT_FIXTURE)) == {"60E"}


def test_loaders_union_inline_and_file() -> None:
    assert load_event_route_ids([" 70E ", "60E"], str(EVENT_FIXTURE)) == {"60E", "70E"}


@pytest.mark.parametrize("loader", [load_non_revenue_route_ids, load_event_route_ids])
def test_loaders_missing_file_warns_and_keeps_inline(
    loader, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        result = loader(["990"], str(tmp_path / "nope.txt"))
    assert result == {"990"}
    assert "not found" in caplog.text


@pytest.mark.parametrize(
    ("path", "expected"),
    [(NON_REVENUE_FIXTURE, ("990", "991", "992")), (EVENT_FIXTURE, ("60E",))],
)
def test_trip_cut_savings_reads_route_lists(path: Path, expected: tuple[str, ...]) -> None:
    routes, fingerprint = read_route_list(str(path), "FIXTURE", path.parent)
    assert routes == expected
    assert fingerprint is not None
