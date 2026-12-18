"""Drift tests for helper functions that are deliberately copied between scripts.

Several contracts in this repo are maintained as verbatim copies so each script
stays self-contained (runnable in a bare ArcGIS Pro / notebook environment with
no project on sys.path):

    - ``normalise_route``: the NTD-side route-token folding shared by the NTD
      ridership scripts.
    - ``extract_config_block``: the run-log helper whose canonical version lives
      in ``utils/run_log.py``.

The ``normalise_route`` copies are checked behaviorally against each other; the
run-log copies are checked behaviorally against the canonical, since they
legitimately differ in structure.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

import scripts.ridership_tools.ntd_anchor_builder as nab
import scripts.ridership_tools.ntd_monthly_trends_export as trends
from utils import run_log

REPO_ROOT = Path(__file__).resolve().parents[1]

NORMALISE_ROUTE_FILES = [
    "scripts/ridership_tools/ntd_anchor_builder.py",
    "scripts/ridership_tools/ntd_monthly_trends_export.py",
]


# ---------------------------------------------------------------------------
# normalise_route: the NTD-side copies must behave identically
# ---------------------------------------------------------------------------

ROUTE_TOKEN_SAMPLES = ["  rt 5 ", "Rt 5", "RT5", "101", "101.0", 610.0, " A-12 ", "sun 30", 42]


@pytest.mark.parametrize("value", ROUTE_TOKEN_SAMPLES)
def test_normalise_route_copies_behave_identically(value: object) -> None:
    assert nab.normalise_route(value) == trends.normalise_route(value)


# ---------------------------------------------------------------------------
# extract_config_block: every script copy identical; behavior matches canonical
# ---------------------------------------------------------------------------


def _extract_config_block_copies() -> list[Path]:
    """Every script carrying a copy of extract_config_block (excludes the canonical)."""
    copies = [
        p
        for p in (REPO_ROOT / "scripts").rglob("*.py")
        if "\ndef extract_config_block" in p.read_text(encoding="utf-8")
    ]
    assert len(copies) >= 10, "extract_config_block copies vanished — did a rename break discovery?"
    return sorted(copies)


# Unlike _canonical_key, the run-log copies legitimately differ in structure
# (some bind the markers locally, one delegates to a text-based variant), so the
# contract checked here is behavioral: every copy must slice a config block and
# reject missing markers exactly like the canonical utils/run_log.py.
@pytest.mark.parametrize(
    "relpath",
    [str(p.relative_to(REPO_ROOT)) for p in _extract_config_block_copies()],
)
def test_extract_config_block_copies_match_canonical_behavior(relpath: str, tmp_path: Path) -> None:
    module_name = ".".join(Path(relpath).with_suffix("").parts)
    try:
        module = importlib.import_module(module_name)
    except (ImportError, SystemExit) as exc:
        # e.g. arcpy scripts outside ArcGIS Pro — those environments simply
        # can't host this copy.
        pytest.skip(f"cannot import {relpath}: {exc}")

    good = tmp_path / "good.py"
    good.write_text(
        "x = 1\n# === BEGIN CONFIG ===\nA = 1\nB = 2  # inline\n# === END CONFIG ===\ny = 2\n",
        encoding="utf-8",
    )
    expected = run_log.extract_config_block(good)
    assert expected == "A = 1\nB = 2  # inline"
    assert module.extract_config_block(good) == expected

    bad = tmp_path / "bad.py"
    bad.write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        module.extract_config_block(bad)
