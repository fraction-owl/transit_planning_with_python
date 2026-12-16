"""The old GTFS flag spellings still work as aliases of --gtfs-path (#230).

Each script's GTFS flag was renamed to --gtfs-path; the spelling it had before
(--gtfs-dir, --gtfs-folder or --gtfs-input) is kept as a second name for the
same option, so existing commands and job files keep running. arcpy scripts are
imported against a stubbed ``arcpy``.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest

# (module, old flag)
CASES = [
    ("scripts.gtfs_exports.gtfs_route_features_gpd", "--gtfs-dir"),
    ("scripts.gtfs_exports.headway_span_exporter", "--gtfs-folder"),
    ("scripts.gtfs_exports.route_stops_exporter", "--gtfs-dir"),
    ("scripts.gtfs_exports.route_transfer_calculator", "--gtfs-dir"),
    ("scripts.ridership_tools.district_ridership_share_arcpy", "--gtfs-input"),
    ("scripts.ridership_tools.district_ridership_share_gpd", "--gtfs-input"),
    ("scripts.service_coverage.cabi_coverage_by_route_gpd", "--gtfs-dir"),
    ("scripts.service_coverage.points_of_interest_coverage_gpd", "--gtfs-dir"),
    ("scripts.service_coverage.private_shuttle_coverage_by_route_arcpy", "--gtfs-dir"),
    ("scripts.service_coverage.private_shuttle_coverage_by_route_gpd", "--gtfs-dir"),
    ("scripts.service_coverage.school_coverage_by_route_gpd", "--gtfs-dir"),
    ("scripts.stop_analysis.service_cut_impact_arcpy", "--gtfs-dir"),
    ("scripts.stop_analysis.service_cut_impact_gpd", "--gtfs-dir"),
    ("scripts.stop_analysis.stop_removal_impact_arcpy", "--gtfs-dir"),
]


def _import(name: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    if name.endswith("_arcpy"):
        monkeypatch.setitem(sys.modules, "arcpy", mock.MagicMock())
        # Drop the stub-imported module afterwards so no later test sees it.
        sys.modules.pop(name, None)
        try:
            return importlib.import_module(name)
        finally:
            sys.modules.pop(name, None)
    return importlib.import_module(name)


def _parse(module: ModuleType, argv: list[str]) -> argparse.Namespace:
    if hasattr(module, "build_arg_parser"):
        return module.build_arg_parser().parse_args(argv)
    return module.parse_args(argv)


@pytest.mark.parametrize(("name", "old_flag"), CASES, ids=[c[0].rsplit(".", 1)[-1] for c in CASES])
@pytest.mark.parametrize("use_old", [False, True], ids=["gtfs-path", "old-flag"])
def test_gtfs_flag_and_its_old_spelling_set_gtfs_path(
    name: str, old_flag: str, use_old: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _import(name, monkeypatch)
    feed = str(tmp_path / "feed.zip")
    args = _parse(module, [old_flag if use_old else "--gtfs-path", feed])
    assert str(args.gtfs_path) == feed
    assert not hasattr(args, old_flag.lstrip("-").replace("-", "_"))
