"""Build a reusable population-plus-jobs intensity grid from Census blocks.

Use the block polygons produced by uscensus_tiger_join_gpd.py (or equivalent
joined blocks). Allocate counts by polygon overlap, then measure activity per
gross acre in a circular neighborhood at each grid-cell center. Default grid
size is 500 feet; neighborhood radius is 0.25 mile. These are independent knobs:
grid size controls sampling, while radius controls the scale of the measure.

Inputs
------
- Unclipped, nonoverlapping block polygons (.shp, zipped shapefile, or .gpkg)
  with GEOID20, total_pop, and tot_empl. Counts must be finite and nonnegative.
- Optional study-area polygons; source blocks should extend at least one radius
  plus a cell diagonal beyond this boundary. Keep zero-activity/water blocks.

Outputs
-------
- land_use_intensity.shp: clipped grid cells, raw cell counts, neighborhood
  counts, intensity, coverage, coarse-source diagnostic, and optional classes.
- land_use_intensity_runlog.txt: verbatim configuration, effective settings,
  methods, field dictionary, source fingerprints, and QA totals.

Typical usage
-------------
Edit CONFIGURATION or run with --blocks-path joined_blocks.shp --output-dir out.
Use --study-area-path boundary.shp to limit the output without clipping sources.
Use --config a_previous_runlog.txt to replay effective settings; CLI flags win.

Limitations
-----------
Uniform allocation cannot locate buildings within large blocks. This is gross
activity density (including water/open space), not parcel land use, unique
people, pedestrian accessibility, or a stop-spacing standard. Missing source
coverage produces -1 values and valid=0, never a low-intensity classification.
Class breaks are deliberately unset; choose and calibrate them separately.
The stop-spacing flaggers are not modified by this script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence

import geopandas as gpd
import numpy as np
import pandas as pd
from pyproj import CRS
from pyproj.exceptions import CRSError
from shapely.geometry import Point, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
BLOCKS_PATH: str = r"Path\To\joined_blocks.shp"  # .shp, .zip, or single-layer .gpkg
STUDY_AREA_PATH: str | None = None  # same formats; None uses source footprint
OUTPUT_DIR: str = r"Path\To\Output_Folder"
OUTPUT_FILENAME: str = "land_use_intensity.shp"
BLOCK_ID_FIELD: str = "GEOID20"
POPULATION_FIELD: str = "total_pop"  # use POP20 for TIGER population
JOBS_FIELD: str = "tot_empl"  # joined LODES WAC C000; not RAC workers
PROJECTED_CRS: str = "EPSG:2248"  # DC-area default; EPSG:2283 for Virginia North (ftUS)
CELL_SIZE_FT: float = 500.0
RADIUS_MILES: float = 0.25
JOB_WEIGHT: float = 1.0  # activity = population + JOB_WEIGHT * jobs
MIN_COVERAGE: float = 0.99  # fraction of window covered by supplied source blocks
CLASS_BREAKS: tuple[float, ...] = ()  # activity/gross acre; empty = no classification
POPULATION_VINTAGE: str = "2020"
JOBS_VINTAGE: str = "unspecified"  # record the WAC year; do not infer from filename
SOURCE_NOTE: str = ""  # upstream run log, LODES release, supplemental jobs, etc.
MAX_CELLS: int = 250_000  # safety limit on the bounding-box grid before clipping
REQUIRE_RUN_LOG: bool = True
# === END CONFIG ===

SQ_METERS_PER_ACRE = 4046.8564224
FIELDS = {
    "cell_id": "Stable column_row index on a grid anchored at projected CRS (0, 0).",
    "area_ac": "Gross acres of the output cell after study-area clipping.",
    "cell_cov": "Percent of output-cell area covered by source block polygons.",
    "pop_cell": "Area-allocated population in output cell; -1 if coverage fails.",
    "job_cell": "Area-allocated jobs in output cell; -1 if coverage fails.",
    "act_ac": "Raw cell (population + weighted jobs) / gross acres; -1 if unknown.",
    "pop_near": "Area-allocated population in neighborhood; -1 if unknown.",
    "job_near": "Area-allocated jobs in neighborhood; -1 if unknown.",
    "int_ac": "Neighborhood (population + weighted jobs) / full gross acres; -1 if unknown.",
    "cover_pct": "Percent of full neighborhood area covered by source polygons.",
    "valid": "1 if neighborhood coverage meets MIN_COVERAGE; 0 otherwise.",
    "lu_class": "-1 unknown; 0 valid/unbinned; 1..N ascending intensity bins.",
    "big_pct": "Percent of observed neighborhood activity from blocks larger than window.",
}


def notebook_safe_argv(argv: Optional[Sequence[str]]) -> Optional[List[str]]:
    """Return the argv to parse, shielding notebook kernels from stray flags.

    When a script's ``main()`` runs with no explicit ``argv`` inside a
    Jupyter/IPython kernel, ``sys.argv`` holds kernel plumbing (for example
    ``-f /path/kernel.json``) rather than flags meant for the script, and
    strict ``argparse.parse_args`` would reject it and abort.  This helper
    detects the notebook case and substitutes an empty argument list so the
    CONFIGURATION constants stay in charge, while shell runs keep strict
    parsing (a typo in a flag fails loudly instead of being silently ignored).

    Canonical implementation: ``utils/cli_helpers.py``.

    Args:
        argv: Explicit argument list passed to ``main()``, or ``None`` to
            fall back to ``sys.argv``.

    Returns:
        ``list(argv)`` when *argv* was provided; ``[]`` when running inside a
        notebook kernel; otherwise ``None`` so argparse reads ``sys.argv[1:]``.
    """
    if argv is not None:
        return list(argv)
    if "ipykernel" in sys.modules:
        return []
    return None


def load_shapefile(path: str, member: Optional[str] = None) -> gpd.GeoDataFrame:
    """Load a shapefile given a direct ``.shp`` path or a ``.zip`` archive.

    Args:
        path: Path to a ``.shp`` file, or to a ``.zip`` archive containing
            one. A zipped shapefile is opened directly via GDAL's ``zip://``
            virtual filesystem, so the archive is never extracted to disk.
        member: For a ``.zip`` containing more than one ``.shp``, the name
            of the one to load (matched case-insensitively against its
            base filename, e.g. ``"Hospitals.shp"``). Ignored when *path*
            is a direct ``.shp`` file. Required when the archive contains
            more than one shapefile. macOS metadata entries (anything under
            ``__MACOSX/`` and ``._*`` files) are not counted as shapefiles.

    Returns:
        The loaded :class:`geopandas.GeoDataFrame`.

    Raises:
        OSError: *path* does not exist.
        ValueError: *path* is neither a ``.shp`` nor a ``.zip`` file; the
            zip is unreadable/corrupt; the zip contains no shapefile; the
            zip contains more than one shapefile and *member* was not
            supplied; or *member* does not match any shapefile in the zip.
    """
    if not os.path.exists(path):
        raise OSError(f"The path '{path}' does not exist.")

    lower_path = path.lower()
    if lower_path.endswith(".shp"):
        logging.info("Reading %s", path)
        return gpd.read_file(path)

    if not lower_path.endswith(".zip"):
        raise ValueError(f"'{path}' is neither a .shp nor a .zip file.")

    try:
        with zipfile.ZipFile(path) as archive:
            # Zips made with macOS Finder add __MACOSX/._<name>.shp metadata
            # files next to the real ones; they are not shapefiles.
            shp_members = [
                name
                for name in archive.namelist()
                if name.lower().endswith(".shp")
                and not name.startswith("__MACOSX/")
                and not os.path.basename(name).startswith("._")
            ]
    except zipfile.BadZipFile as exc:
        raise ValueError(f"'{path}' is not a valid zip archive.") from exc

    if not shp_members:
        raise ValueError(f"No .shp file found inside '{path}'.")

    if member is not None:
        matches = [name for name in shp_members if os.path.basename(name).lower() == member.lower()]
        if not matches:
            raise ValueError(f"'{member}' not found inside '{path}'. Available: {shp_members}")
        chosen = matches[0]
    elif len(shp_members) == 1:
        chosen = shp_members[0]
    else:
        raise ValueError(
            f"'{path}' contains {len(shp_members)} shapefiles; pass `member=` to "
            f"choose one of: {shp_members}"
        )

    source = f"zip://{path}!{chosen}"
    logging.info("Reading %s", source)
    return gpd.read_file(source)


def read_polygons(path: str, crs: str) -> gpd.GeoDataFrame:
    """Read polygons, rejecting missing CRS, empty/invalid shapes, and nonpolygons."""
    if path.lower().endswith(".gpkg") and len(gpd.list_layers(path)) != 1:
        raise ValueError(f"{path}: use a GeoPackage containing exactly one polygon layer.")
    frame = gpd.read_file(path) if path.lower().endswith(".gpkg") else load_shapefile(path)
    if frame.empty or frame.crs is None:
        raise ValueError(f"{path}: need nonempty polygons with a declared CRS.")
    if (
        frame.geometry.isna().any()
        or frame.geometry.is_empty.any()
        or not frame.geometry.is_valid.all()
        or not frame.geom_type.isin(["Polygon", "MultiPolygon"]).all()
    ):
        raise ValueError(f"{path}: repair invalid, empty, or nonpolygon geometry upstream.")
    frame = frame.to_crs(crs).reset_index(drop=True)
    if not frame.geometry.is_valid.all() or not np.isfinite(frame.total_bounds).all():
        raise ValueError(f"{path}: projection produced invalid geometry; check the CRS.")
    if (frame.geometry.area <= 0).any():
        raise ValueError(f"{path}: zero-area polygons cannot carry additive counts.")
    return gpd.GeoDataFrame(frame, geometry="geometry", crs=crs)


def prepare_blocks(frame: gpd.GeoDataFrame, settings: argparse.Namespace) -> gpd.GeoDataFrame:
    """Validate unique block IDs, numeric counts, and a nonoverlapping source partition."""
    required = [settings.block_id_field, settings.population_field, settings.jobs_field]
    missing = [name for name in required if name not in frame.columns]
    if missing:
        raise ValueError(f"Missing block fields {missing}; available: {list(frame.columns)}")
    ids = frame[settings.block_id_field].astype("string").str.strip()
    if ids.isna().any() or not ids.str.fullmatch(r"[0-9]{15}").all() or ids.duplicated().any():
        raise ValueError("Block IDs must be unique 15-digit strings, with leading zeroes intact.")
    result = gpd.GeoDataFrame({"block_id": ids}, geometry=frame.geometry, crs=frame.crs)
    for source, target in [(settings.population_field, "pop"), (settings.jobs_field, "jobs")]:
        counts = pd.to_numeric(frame[source], errors="coerce").to_numpy(dtype=float)
        if not np.isfinite(counts).all() or (counts < 0).any():
            raise ValueError(
                f"{source}: missing, nonnumeric, negative, or infinite counts. Resolve upstream; "
                "only assign zero jobs after verifying complete WAC coverage for that state/year."
            )
        result[target] = counts
    result["src_area"] = result.geometry.area
    index = result.sindex
    last_log = time.monotonic()
    for i, geom in enumerate(result.geometry):
        candidates = np.asarray(index.query(geom, predicate="intersects"))
        others = result.iloc[candidates[candidates > i]]
        if not others.empty:
            areas = others.geometry.intersection(geom).area.to_numpy()
            # Ignore only numerical slivers: a billionth of the smaller polygon.
            tolerance = np.minimum(others["src_area"].to_numpy(), geom.area) * 1e-9
            if (areas > tolerance).any():
                raise ValueError(f"Overlapping source blocks near {result.iloc[i]['block_id']}.")
        if time.monotonic() - last_log >= 30:
            logging.info("Validated overlap for %s / %s blocks", i + 1, len(result))
            last_log = time.monotonic()
    return result


def summarize_window(
    window: BaseGeometry, blocks: gpd.GeoDataFrame, job_weight: float
) -> tuple[float, float, float, float]:
    """Return area-allocated population, jobs, coverage, and coarse-source activity percent."""
    candidates = blocks.sindex.query(window, predicate="intersects")
    selected = blocks.iloc[candidates]
    if selected.empty:
        return 0.0, 0.0, 0.0, 0.0
    overlap = selected.geometry.intersection(window).area.to_numpy()
    fraction = np.clip(overlap / selected["src_area"].to_numpy(), 0, 1)
    population = selected["pop"].to_numpy() * fraction
    jobs = selected["jobs"].to_numpy() * fraction
    activity = population + job_weight * jobs
    large = selected["src_area"].to_numpy() > window.area
    big_pct = 100 * activity[large].sum() / activity.sum() if activity.sum() > 0 else 0.0
    return (
        float(population.sum()),
        float(jobs.sum()),
        min(float(overlap.sum() / window.area), 1.0),
        float(big_pct),
    )


def build_intensity_grid(
    blocks: gpd.GeoDataFrame, study_area: BaseGeometry, settings: argparse.Namespace
) -> gpd.GeoDataFrame:
    """Sample circular neighborhoods on a fixed grid, clipping only output cells."""
    crs = CRS.from_user_input(settings.projected_crs)
    meters_per_unit = crs.axis_info[0].unit_conversion_factor
    step = settings.cell_size_ft * 0.3048 / meters_per_unit
    radius = settings.radius_miles * 1609.344 / meters_per_unit
    acre_factor = meters_per_unit**2 / SQ_METERS_PER_ACRE
    xmin, ymin, xmax, ymax = study_area.bounds
    col_min, row_min = math.floor(xmin / step), math.floor(ymin / step)
    col_max, row_max = math.ceil(xmax / step), math.ceil(ymax / step)
    candidate_count = (col_max - col_min) * (row_max - row_min)
    if candidate_count > settings.max_cells:
        raise ValueError(
            f"Grid has {candidate_count:,} candidate cells (limit {settings.max_cells:,}). "
            "Use a smaller study area, larger cells, or deliberately raise MAX_CELLS."
        )
    records = []
    last_log = time.monotonic()
    # Restrict sources by bounding box, without clipping source polygons/counts.
    halo = box(
        xmin - radius - step, ymin - radius - step, xmax + radius + step, ymax + radius + step
    )
    blocks = blocks.iloc[blocks.sindex.query(halo, predicate="intersects")].reset_index(drop=True)
    for row in range(row_min, row_max):
        for col in range(col_min, col_max):
            square = box(col * step, row * step, (col + 1) * step, (row + 1) * step)
            if not square.intersects(study_area):
                continue
            cell = square.intersection(study_area)
            if cell.area <= 0:
                continue
            if cell.geom_type == "GeometryCollection":
                cell = unary_union(
                    [part for part in cell.geoms if part.geom_type in {"Polygon", "MultiPolygon"}]
                )
            # Boundary clipping never moves the sample point off the stable grid.
            center = Point((col + 0.5) * step, (row + 0.5) * step)
            window = center.buffer(radius, 32)
            pop, jobs, cover, big_pct = summarize_window(window, blocks, settings.job_weight)
            cp, cj, cc, _ = summarize_window(cell, blocks, settings.job_weight)
            valid = cover + 1e-9 >= settings.min_coverage
            cell_valid = cc + 1e-9 >= settings.min_coverage
            intensity = (pop + settings.job_weight * jobs) / (window.area * acre_factor)
            intensity_class = -1
            if valid:
                intensity_class = (
                    int(np.searchsorted(settings.class_breaks, intensity, side="right")) + 1
                    if settings.class_breaks
                    else 0
                )
            records.append(
                {
                    "cell_id": f"{col}_{row}",
                    "area_ac": cell.area * acre_factor,
                    "cell_cov": cc * 100,
                    "pop_cell": cp if cell_valid else -1.0,
                    "job_cell": cj if cell_valid else -1.0,
                    "act_ac": (
                        (cp + settings.job_weight * cj) / (cell.area * acre_factor)
                        if cell_valid
                        else -1.0
                    ),
                    "pop_near": pop if valid else -1.0,
                    "job_near": jobs if valid else -1.0,
                    "int_ac": intensity if valid else -1.0,
                    "cover_pct": cover * 100,
                    "valid": int(valid),
                    "lu_class": intensity_class,
                    "big_pct": big_pct,
                    "geometry": cell,
                }
            )
        if time.monotonic() - last_log >= 30:
            logging.info(
                "Built %s cells; grid row %s / %s",
                len(records),
                row - row_min + 1,
                row_max - row_min,
            )
            last_log = time.monotonic()
    if not records:
        raise ValueError("Study area produced no polygon cells.")
    return gpd.GeoDataFrame(records, crs=crs)


def build_arg_parser() -> argparse.ArgumentParser:
    """Mirror editable constants with CLI flags; accept a previous run log as defaults."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", help="Previous runlog; explicit CLI flags override it")
    for name, default in [
        ("blocks-path", BLOCKS_PATH),
        ("study-area-path", STUDY_AREA_PATH),
        ("output-dir", OUTPUT_DIR),
        ("output-filename", OUTPUT_FILENAME),
        ("block-id-field", BLOCK_ID_FIELD),
        ("population-field", POPULATION_FIELD),
        ("jobs-field", JOBS_FIELD),
        ("projected-crs", PROJECTED_CRS),
        ("population-vintage", POPULATION_VINTAGE),
        ("jobs-vintage", JOBS_VINTAGE),
        ("source-note", SOURCE_NOTE),
    ]:
        parser.add_argument(f"--{name}", default=default, help=name.replace("-", " "))
    for name, default in [
        ("cell-size-ft", CELL_SIZE_FT),
        ("radius-miles", RADIUS_MILES),
        ("job-weight", JOB_WEIGHT),
        ("min-coverage", MIN_COVERAGE),
    ]:
        parser.add_argument(f"--{name}", type=float, default=default, help=name.replace("-", " "))
    parser.add_argument(
        "--class-breaks",
        type=float,
        nargs="*",
        default=list(CLASS_BREAKS),
        help="Increasing activity/acre boundaries; equality enters upper bin",
    )
    parser.add_argument("--max-cells", type=int, default=MAX_CELLS, help="Bounding-grid size limit")
    parser.add_argument(
        "--require-run-log",
        action=argparse.BooleanOptionalAction,
        default=REQUIRE_RUN_LOG,
        help="Abort if required run log cannot be written",
    )
    return parser


def parse_settings(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    """Read only JSON settings from replay logs, without executing saved Python."""
    argv = notebook_safe_argv(argv)
    parser = build_arg_parser()
    probe, _ = parser.parse_known_args(argv)
    if probe.config:
        text = Path(probe.config).read_text(encoding="utf-8")
        try:
            payload = text.split("EFFECTIVE_SETTINGS_JSON\n", 1)[1].split("\nEND_SETTINGS", 1)[0]
            settings = json.loads(payload)
            allowed = set(vars(parser.parse_args([]))) - {"config"}
            if not isinstance(settings, dict) or set(settings) != allowed:
                raise ValueError("Settings keys do not match this version of the script.")
            parser.set_defaults(**settings)
        except (IndexError, json.JSONDecodeError) as exc:
            raise ValueError("--config must be a run log produced by this script.") from exc
    return parser.parse_args(argv)


def validate_settings(settings: argparse.Namespace) -> None:
    """Reject unsafe paths and invalid analysis parameters before creating any files."""
    for value in (settings.blocks_path, settings.output_dir):
        if not value or "Path\\To" in value:
            raise ValueError("Set BLOCKS_PATH and OUTPUT_DIR (or their CLI flags).")
    for path in (settings.blocks_path, settings.study_area_path):
        if path and not Path(path).is_file():
            raise ValueError(f"Input file not found: {path}")
    name = settings.output_filename
    if (
        Path(name).name != name
        or "/" in name
        or "\\" in name
        or Path(name).suffix.lower() != ".shp"
    ):
        raise ValueError("OUTPUT_FILENAME must be a filename ending in .shp, without directories.")
    target = (Path(settings.output_dir) / name).resolve()
    for path in (settings.blocks_path, settings.study_area_path):
        if path and Path(path).resolve() == target:
            raise ValueError("Output must not overwrite an input layer.")
    crs = CRS.from_user_input(settings.projected_crs)
    if not crs.is_projected or len(crs.axis_info) < 2:
        raise ValueError("PROJECTED_CRS must be a local projected CRS, not longitude/latitude.")
    if crs.axis_info[0].unit_conversion_factor != crs.axis_info[1].unit_conversion_factor:
        raise ValueError("Projected CRS horizontal axes must use the same distance unit.")
    for name in ("cell_size_ft", "radius_miles", "job_weight", "min_coverage"):
        value = getattr(settings, name)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be positive and finite.")
    if settings.min_coverage > 1 or settings.max_cells < 1:
        raise ValueError("MIN_COVERAGE must be <=1 and MAX_CELLS must be >=1.")
    breaks = settings.class_breaks
    if any(not math.isfinite(b) or b <= 0 for b in breaks) or any(
        b <= a for a, b in zip(breaks, breaks[1:])
    ):
        raise ValueError("CLASS_BREAKS must be strictly increasing, positive, finite values.")


def source_fingerprints(path: str) -> dict[str, str]:
    """Hash the source file or all essential shapefile parts for reproducibility."""
    source = Path(path).resolve()
    parts = [source]
    if source.suffix.lower() == ".shp":
        parts = sorted(
            p
            for p in source.parent.glob(source.stem + ".*")
            if p.suffix.lower() in {".shp", ".shx", ".dbf", ".prj", ".cpg"}
        )
    result = {}
    for part in parts:
        digest = hashlib.sha256()
        with part.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        result[str(part)] = digest.hexdigest()
    return result


def write_run_log(
    path: Path, settings: argparse.Namespace, grid: gpd.GeoDataFrame, block_count: int
) -> None:
    """Write replayable effective settings, verbatim config, methods, and QA provenance."""
    source_text, source_label = source_snapshot()
    config = source_text.split("# === BEGIN CONFIG ===", 1)[1]
    config = config.split("# === END CONFIG ===", 1)[0]
    effective = {k: v for k, v in vars(settings).items() if k != "config"}
    for key in ("blocks_path", "study_area_path", "output_dir"):
        if effective[key]:
            effective[key] = str(Path(effective[key]).resolve())
    fingerprints = source_fingerprints(settings.blocks_path)
    if settings.study_area_path:
        fingerprints.update(source_fingerprints(settings.study_area_path))
    fingerprints[source_label] = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    unknown = int((grid["valid"] == 0).sum())
    lines = [
        "LAND USE INTENSITY RUN LOG",
        f"UTC: {datetime.now(timezone.utc).isoformat()}",
        f"Source script: {source_label}",
        "CONFIGURATION (verbatim)",
        config,
        "EFFECTIVE_SETTINGS_JSON",
        json.dumps(effective, indent=2),
        "END_SETTINGS",
        "METHOD",
        "Uniform areal allocation from UNCLIPPED source block polygons.",
        "Neighborhoods use the ORIGINAL square center, even in clipped edge cells.",
        "Gross denominator includes water/open space; incomplete windows are NOT renormalized.",
        "Circles approximated using 128 sides; denominator uses the same polygon area.",
        "Neighborhood counts overlap and MUST NOT be summed across cells.",
        "Raw cell counts may be summed only when cell_cov passes and no values equal -1.",
        "valid measures geometry coverage only, not Census/LODES completeness or accuracy.",
        "Already-filled upstream zeroes cannot be distinguished from true zeroes.",
        "Grid resolution is not source-data accuracy. Large blocks remain spatially uncertain.",
        "Classes are user policy, not a published stop-spacing standard.",
        "FIELD DICTIONARY",
        json.dumps(FIELDS, indent=2),
        "QA",
        f"Input blocks: {block_count}; cells: {len(grid)}; unknown neighborhoods: {unknown}",
        f"Cells dominated by blocks larger than window: {int((grid['big_pct'] > 50).sum())}",
        "SOURCE SHA256",
        json.dumps(fingerprints, indent=2),
        f"Versions: geopandas={gpd.__version__}; pandas={pd.__version__}; numpy={np.__version__}",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def source_snapshot() -> tuple[str, str]:
    """Find source configuration in the script file or a pasted Jupyter cell."""
    filename = globals().get("__file__")
    if filename:
        path = Path(filename).resolve()
        return path.read_text(encoding="utf-8"), str(path)
    ipython = sys.modules.get("IPython")
    get_ipython = getattr(ipython, "get_ipython", lambda: None)
    kernel = get_ipython()
    if kernel is not None:
        for cell in reversed(kernel.user_ns.get("In", [])):
            lines = cell.splitlines()
            if "# === BEGIN CONFIG ===" in lines and "# === END CONFIG ===" in lines:
                return cell, "<Jupyter configuration cell>"
    raise RuntimeError("Run the CONFIGURATION cell first, or run the saved script file.")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Build and export the fixture; return 0 success, 1 runtime failure, or 2 bad config."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = parse_settings(argv)
        validate_settings(settings)
    except (ValueError, OSError, TypeError, CRSError) as exc:
        logging.error("Configuration: %s", exc)
        return 2
    try:
        blocks = prepare_blocks(
            read_polygons(settings.blocks_path, settings.projected_crs), settings
        )
        study_area = unary_union(
            read_polygons(settings.study_area_path, settings.projected_crs).geometry
            if settings.study_area_path
            else blocks.geometry
        )
        if settings.jobs_vintage == "unspecified":
            logging.warning(
                "JOBS_VINTAGE is unspecified; record the WAC year before adopting fixture."
            )
        logging.info("Building intensity grid from %s blocks", len(blocks))
        grid = build_intensity_grid(blocks, study_area, settings)
        unknown = int((grid["valid"] == 0).sum())
        if unknown:
            logging.warning(
                "%s / %s neighborhoods have incomplete source coverage.", unknown, len(grid)
            )
        out = Path(settings.output_dir)
        out.mkdir(parents=True, exist_ok=True)
        target = out / settings.output_filename
        # Stage all components and the required log before exposing the output.
        with tempfile.TemporaryDirectory(prefix="intensity_", dir=out) as temporary:
            staged = Path(temporary) / target.name
            grid.to_file(staged, driver="ESRI Shapefile", index=False, encoding="UTF-8")
            try:
                write_run_log(
                    staged.with_name(staged.stem + "_runlog.txt"), settings, grid, len(blocks)
                )
            except (OSError, ValueError, RuntimeError) as exc:
                if settings.require_run_log:
                    raise RuntimeError(f"Required run log failed: {exc}") from exc
                logging.warning("Run log could not be written: %s", exc)
            # Old spatial indexes can refer to different features after a rerun.
            for suffix in (".qix", ".sbn", ".sbx"):
                target.with_suffix(suffix).unlink(missing_ok=True)
            target.with_name(target.stem + "_runlog.txt").unlink(missing_ok=True)
            for part in sorted(Path(temporary).iterdir()):
                os.replace(part, out / part.name)
        logging.info(
            "Successfully wrote %s (%s cells; %s valid)", target, len(grid), len(grid) - unknown
        )
        return 0
    except Exception as exc:
        logging.error("Intensity build failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
