"""Tests for scripts/service_coverage/site_route_proximity_arcpy.py.

ArcPy is unavailable outside ArcGIS Pro, so a stand-in module records the
geoprocessing calls. No geoprocessing runs.
"""

from __future__ import annotations

import importlib
import sys
import types
from collections.abc import Iterator

import pytest

MODULE = "scripts.service_coverage.site_route_proximity_arcpy"
SCRATCH = "C:/scratch/scratch.gdb"


@pytest.fixture()
def calls() -> list[tuple[str, str, str]]:
    """Return the list the stand-in appends (tool, input, output) to."""
    return []


@pytest.fixture()
def mod(
    monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, str, str]]
) -> Iterator[types.ModuleType]:
    """Import the script against a stand-in ``arcpy`` without leaking either module."""

    def project(src: str, out: str, sr: object) -> list[str]:
        calls.append(("Project", src, out))
        return [out]

    def copy_features(src: str, out: str) -> list[str]:
        calls.append(("CopyFeatures", src, out))
        return [out]

    stub = types.ModuleType("arcpy")
    members = {
        "env": types.SimpleNamespace(scratchGDB=SCRATCH),
        "Exists": lambda path: path == SCRATCH,
        "CreateUniqueName": lambda base, ws: f"{ws}/{base}",
        "Describe": lambda path: types.SimpleNamespace(
            spatialReference=types.SimpleNamespace(factoryCode=2248 if "2248" in path else 4326)
        ),
        "management": types.SimpleNamespace(Project=project, CopyFeatures=copy_features),
    }
    for name, member in members.items():
        setattr(stub, name, member)
    monkeypatch.setitem(sys.modules, "arcpy", stub)
    sys.modules.pop(MODULE, None)
    yield importlib.import_module(MODULE)
    sys.modules.pop(MODULE, None)


@pytest.mark.parametrize(
    ("source", "tool"),
    [("C:/data/sites_2248.shp", "CopyFeatures"), ("C:/data/sites_4326.shp", "Project")],
)
def test_working_copy_never_returns_the_input(
    mod: types.ModuleType, calls: list[tuple[str, str, str]], source: str, tool: str
) -> None:
    """Inputs already in the target CRS are copied too, so later AddField calls miss them."""
    target_sr = types.SimpleNamespace(factoryCode=2248)

    result = mod._working_copy(source, target_sr)

    assert result != source
    assert result.startswith(SCRATCH + "/")
    assert calls == [(tool, source, result)]
