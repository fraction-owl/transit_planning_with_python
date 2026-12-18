#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Check in-house style rules from CONTRIBUTING.md across repository scripts.

Walks a target directory of Python files and flags violations of the house
style rules defined in CONTRIBUTING.md.  Results are printed to the console
and written to a timestamped log file in LOG_DIR.

Checks performed (per-file):
    1.  no_utils_import   – No runtime imports from utils/ at module level.
    2.  config_section    – A CONFIGURATION section is present.
    3.  run_log_present   – Run-log sidecar machinery present for output-writing scripts.
    4.  raw_string_paths  – Raw-string literals (r"…") used for path/dir config
        variables whose value contains a backslash.
    5.  dc_crs            – Washington DC CRS referenced when a CRS config variable is defined.
    6.  imperial_units    – Imperial units (feet/miles) referenced when metric distances appear.
    7.  notebook_guard    – `if __name__ == "__main__": raise SystemExit(main())`
        guard (or legacy bare `main()`) present.
    8.  main_function     – Top-level `def main()` function present.
    9.  logging_present   – `import logging` and at least one `logging.` call present.
    10. success_message   – A success/completion message via `logging` present.
    11. no_dataclasses    – No use of `dataclasses` (import or decorator).
    12. docstring_sections – Module docstring uses the canonical section names
        (`Inputs` / `Outputs` / `Typical usage`) from CONTRIBUTING.md.
    13. docstring_script_refs – Every `name.py` the module docstring mentions
        is a file that exists somewhere in the repository (catches names left
        behind by a rename).
    14. docstring_length – Module docstring runs at most DOCSTRING_MAX_LINES
        lines (CONTRIBUTING.md asks for ~50).
    15. exit_code_contract – `main()` is annotated `-> int`, never bare-`return`s,
        and the `__main__` guard propagates its value into `SystemExit`
        (CONTRIBUTING.md: `0` success, `1` runtime failure, `2` config error).
        Complements `notebook_guard`, which accepts a legacy bare `main()` call.

Exit status:
    0 – all enabled checks passed for all files
    1 – one or more violations detected
    2 – unrecoverable error (e.g. SCRIPTS_ROOT directory not found)

Configuration constants are grouped in the CONFIGURATION section below.
"""

from __future__ import annotations

import ast
import datetime as _dt
import functools
import logging
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===

# Directory to audit — relative to cwd or absolute.
SCRIPTS_ROOT: str = r"scripts"

# Where timestamped audit logs are written.
LOG_DIR: str = r"logs"

PY_EXTENSIONS: tuple[str, ...] = (".py",)
SKIP_DIRS: tuple[str, ...] = (
    "__pycache__",
    ".git",
    ".ruff_cache",
    ".mypy_cache",
    ".pytest_cache",
    "node_modules",
    "dev_tools",
    "tests",
)

# Set any check to False to disable it entirely.
CHECKS_ENABLED: dict[str, bool] = {
    "no_utils_import": True,
    "config_section": True,
    "run_log_present": True,
    "raw_string_paths": True,
    "dc_crs": True,
    "imperial_units": True,
    "notebook_guard": True,
    "main_function": True,
    "logging_present": True,
    "success_message": True,
    "no_dataclasses": True,
    "docstring_sections": True,
    "docstring_script_refs": True,
    "docstring_length": True,
    "exit_code_contract": True,
}

# Module docstrings longer than this many lines, counted from the opening quotes
# to the closing quotes, are flagged. CONTRIBUTING.md asks for ~50 lines; the
# margin above that keeps the warning to clear outliers.
DOCSTRING_MAX_LINES: int = 59

# === END CONFIG ===

# =============================================================================
# TYPES
# =============================================================================


class Violation(NamedTuple):
    """A single style-check finding."""

    check: str
    line: int | None
    message: str


class FileResult(NamedTuple):
    """Outcome of all checks on one file."""

    path: Path
    violations: list[Violation]

    @property
    def passed(self) -> bool:
        """Return True if no violations were found."""
        return not self.violations


# =============================================================================
# HELPERS
# =============================================================================

# EPSG codes appropriate for the Washington DC area.
_DC_EPSG: frozenset[int] = frozenset(
    {
        32618,  # WGS 84 / UTM zone 18N (meters)
        26918,  # NAD83 / UTM zone 18N (meters)
        2248,  # NAD83 / Maryland State Plane (feet)
        2804,  # NAD83 / Maryland State Plane (old)
        2893,  # NAD83(HARN) / Maryland
        4326,  # WGS84 geographic (universal baseline)
    }
)

# Patterns that suggest a script writes file output to disk.
_OUTPUT_WRITE_PAT: re.Pattern[str] = re.compile(
    r"\b(?:to_excel|to_csv|to_file|ExcelWriter|write_text|to_parquet|to_shapefile)\b"
    r'|open\s*\([^)]+,\s*["\']w',
    re.IGNORECASE,
)

# Non-canonical module-docstring section names and their canonical replacements
# (see the module-docstring template in CONTRIBUTING.md).
_DOCSTRING_SECTION_VARIANTS: dict[str, str] = {
    "Output": "Outputs",
    "What it produces": "Outputs",
    "WHAT IT PRODUCES": "Outputs",
    "Primary outputs include": "Outputs",
    "Input": "Inputs",
    "Typical use": "Typical usage",
    "Usage": "Typical usage",
    "RUNNING IT": "Typical usage",
    "Related scripts": "See Also",
    "Related": "See Also",
}

# Repository root (this file lives in dev_tools/). Script names mentioned in module
# docstrings are resolved against every .py file found under it.
_REPO_ROOT: Path = Path(__file__).resolve().parent.parent

# Directories never searched when collecting the repository's .py filenames.
_REPO_SCAN_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".ruff_cache",
        ".mypy_cache",
        ".pytest_cache",
        "node_modules",
        ".venv",
        "venv",
    }
)

# A `name.py` token in docstring prose. The character before it must be the start of
# the text, whitespace, a quote/backtick, an opening bracket, or a path slash, so
# glob and template forms such as `*_arcpy.py` or `<stem>.py` are not read as names.
_PY_FILENAME_PAT: re.Pattern[str] = re.compile(r"(?<![^\s`'\"(\[/])([A-Za-z_]\w*\.py)\b")


def _docstring_has_section(doc: str, name: str) -> bool:
    """Return True if *doc* has a section header *name* (colon or underlined form).

    Matches the exact header name, optionally followed by a parenthetical
    (e.g. ``Outputs (CSV):``), then either a colon (Google style) or an
    underline of dashes on the next line. Longer headers that merely start
    with *name* (e.g. ``Output structure``) do not match.
    """
    head = rf"^{re.escape(name)}[ \t]*(?:\([^)\n]*\))?[ \t]*"
    pat = re.compile(
        rf"{head}:"  # Google style: `Outputs:` / `Outputs (CSV):`
        rf"|{head}\n[ \t]*-{{3,}}[ \t]*$",  # underlined style
        re.MULTILINE,
    )
    return bool(pat.search(doc))


@functools.lru_cache(maxsize=1)
def _repo_py_filenames() -> frozenset[str]:
    """Return the bare filename of every .py file in the repository."""
    names: set[str] = set()
    for _dirpath, dirs, files in os.walk(_REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in _REPO_SCAN_SKIP_DIRS]
        names.update(f for f in files if f.endswith(".py"))
    return frozenset(names)


def _read_source(path: Path) -> str | None:
    """Return file source as UTF-8 text, or None on read error."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logging.warning("Cannot read %s: %s", path, exc)
        return None


def _extract_config_block(src: str) -> str | None:
    """Return text between # === BEGIN CONFIG === / # === END CONFIG === markers, or None."""
    m = re.search(
        r"# === BEGIN CONFIG ===\n(.*?)# === END CONFIG ===",
        src,
        re.DOTALL,
    )
    return m.group(1) if m else None


# =============================================================================
# CHECK FUNCTIONS
# Each returns a list of Violation — empty means the check passed.
# =============================================================================


def check_no_utils_import(src: str, path: Path) -> list[Violation]:
    """Flag any `import utils` or `from utils …` statement at module level."""
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    found: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "utils" or alias.name.startswith("utils."):
                    found.append(
                        Violation(
                            check="no_utils_import",
                            line=node.lineno,
                            message=(
                                f"`import {alias.name}` detected — copy helpers from "
                                "utils/ into the script instead of importing at runtime"
                            ),
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "utils" or module.startswith("utils."):
                names = ", ".join(a.name for a in node.names)
                found.append(
                    Violation(
                        check="no_utils_import",
                        line=node.lineno,
                        message=(
                            f"`from {module} import {names}` detected — copy helpers "
                            "from utils/ into the script instead of importing at runtime"
                        ),
                    )
                )
    return found


def check_config_section(src: str) -> list[Violation]:
    """Flag a missing or incomplete CONFIGURATION section.

    CONTRIBUTING.md fixes the banner's spelling as ``CONFIGURATION`` in full
    caps, so the test is case-sensitive and anchored to the start of the line.
    Rule characters around the word are allowed, since the banner's shape is
    the file's own business: ``# CONFIGURATION``, ``# ==== CONFIGURATION ====``
    and ``# CONFIGURATION -- notes`` all head a section. Prose does not,
    because it is not in caps and rarely opens a line: a wrapped comment
    continuing "# configuration block within this file" is not a banner.
    """
    has_header = any(re.match(r"#[ =\-]*CONFIGURATION\b", line) for line in src.splitlines())
    has_begin = "# === BEGIN CONFIG ===" in src
    has_end = "# === END CONFIG ===" in src

    if not has_header:
        return [
            Violation(
                check="config_section",
                line=None,
                message=(
                    "No CONFIGURATION section found — add a config block near the top "
                    "of the script, headed by a `# CONFIGURATION` banner, with "
                    "`# === BEGIN CONFIG ===` / `# === END CONFIG ===` markers"
                ),
            )
        ]

    violations: list[Violation] = []
    if has_begin and not has_end:
        violations.append(
            Violation(
                check="config_section",
                line=None,
                message="Found `# === BEGIN CONFIG ===` but no matching `# === END CONFIG ===`",
            )
        )
    elif has_end and not has_begin:
        violations.append(
            Violation(
                check="config_section",
                line=None,
                message="Found `# === END CONFIG ===` but no matching `# === BEGIN CONFIG ===`",
            )
        )
    elif not has_begin:
        violations.append(
            Violation(
                check="config_section",
                line=None,
                message=(
                    "CONFIGURATION section present but lacks BEGIN/END markers — "
                    "add `# === BEGIN CONFIG ===` / `# === END CONFIG ===` so "
                    "write_run_log can capture settings verbatim"
                ),
            )
        )
    return violations


def check_run_log_present(src: str) -> list[Violation]:
    """Flag output-writing scripts that lack run-log sidecar machinery."""
    if not _OUTPUT_WRITE_PAT.search(src):
        return []  # script doesn't appear to write files — check not applicable

    indicators = ["_runlog.txt", "write_run_log", "REQUIRE_RUN_LOG", "extract_config_block"]
    if not any(ind in src for ind in indicators):
        return [
            Violation(
                check="run_log_present",
                line=None,
                message=(
                    "Script writes output file(s) but has no run-log machinery "
                    "(_runlog.txt / write_run_log / REQUIRE_RUN_LOG / extract_config_block) — "
                    "add a _runlog.txt sidecar per CONTRIBUTING.md"
                ),
            )
        ]
    return []


def check_raw_string_paths(src: str) -> list[Violation]:
    """Flag path config variables assigned a plain string containing a backslash.

    A backslash-free literal needs no raw prefix, and CONTRIBUTING.md gives
    ``"input_data.csv"`` as a correct placeholder, so those are left alone.
    """
    # Prefer to scan only the config block; fall back to the full source.
    search_in = _extract_config_block(src) or src

    # Matches uppercase variable names with PATH|DIR|FOLDER|FILE|ROOT, then an
    # assignment whose right-hand side starts with a plain (non-raw) quote.
    assignment_pat = re.compile(
        r"^[ \t]*([A-Z_]*(?:PATH|DIR|FOLDER|FILE|ROOT)[A-Z_]*)[ \t]*(?::[^\n=]+)?=[ \t]*"
        r'(?:Path\s*\(\s*)?(["\'])',
        re.MULTILINE,
    )

    found: list[Violation] = []
    for m in assignment_pat.finditer(search_in):
        var_name = m.group(1)
        quote = m.group(2)
        # Walk back to start of line and check whether a raw prefix exists.
        line_start = search_in.rfind("\n", 0, m.start()) + 1
        line_end = search_in.find("\n", m.start())
        line = search_in[line_start : line_end if line_end != -1 else None]
        if re.search(r'=[ \t]*(?:Path\s*\(\s*)?[rR]["\']', line):
            continue  # already a raw string

        # Only a literal that actually contains a backslash can be mangled by
        # escape processing.  CONTRIBUTING.md endorses plain strings for
        # backslash-free values (e.g. "input_data.csv"), so flagging those
        # would contradict the house style this rule exists to enforce.
        body_start = m.end() - line_start
        close = line.find(quote, body_start)
        literal = line[body_start : close if close != -1 else len(line)]
        if "\\" not in literal:
            continue

        found.append(
            Violation(
                check="raw_string_paths",
                line=None,
                message=(
                    f"Config variable `{var_name}` uses a plain string for a path "
                    "containing a backslash — "
                    r'use r"…" (raw string) to avoid backslash-escape issues on Windows'
                ),
            )
        )
    return found


def check_dc_crs(src: str) -> list[Violation]:
    """Flag CRS config variables whose EPSG codes don't match a DC projection."""
    # Match uppercase config names containing CRS, EPSG, PROJECTION, or SPATIAL_REF.
    crs_var_pat = re.compile(
        r"^[ \t]*([A-Z_]*(?:CRS|EPSG|PROJECTION|SPATIAL_REF)[A-Z_]*)"
        r"[ \t]*(?::[^\n=]+)?=[ \t]*([^\n#]+)",
        re.MULTILINE,
    )

    found: list[Violation] = []
    for m in crs_var_pat.finditer(src):
        var_name = m.group(1)
        raw_value = m.group(2).strip().rstrip(",")

        # Skip type annotations, None, or empty assignments.
        if not raw_value or raw_value in {"None", "Optional[int]", "Optional[str]"}:
            continue

        epsg_numbers = [int(n) for n in re.findall(r"\b(\d{4,6})\b", raw_value)]
        for epsg in epsg_numbers:
            if epsg not in _DC_EPSG:
                found.append(
                    Violation(
                        check="dc_crs",
                        line=None,
                        message=(
                            f"Config variable `{var_name}` uses EPSG:{epsg} — "
                            "default to a Washington DC CRS "
                            "(EPSG:32618, 26918, or 2248) per CONTRIBUTING.md; "
                            "add an inline comment if a different CRS is intentional"
                        ),
                    )
                )
    return found


def check_imperial_units(src: str) -> list[Violation]:
    """Flag metric-only distance variables that lack an imperial counterpart."""
    metric_vars = re.findall(
        r"\b([A-Z_]*(?:METERS?|METRES?|_KM|_KILOMETERS?|_KILOMETRES?)[A-Z_]*)\b",
        src,
    )
    has_imperial = bool(
        re.search(
            # Underscores are word characters, so \b alone misses unit suffixes.
            r"(?:\b|_)(?:feet|foot|miles?|ft|mi|mph)(?=\b|_)",
            src,
            flags=re.IGNORECASE,
        )
    )

    if metric_vars and not has_imperial:
        preview = ", ".join(sorted({v for v in metric_vars})[:4])
        return [
            Violation(
                check="imperial_units",
                line=None,
                message=(
                    f"Metric distance variable(s) found ({preview}) "
                    "but no feet/miles reference detected — "
                    "imperial units should be the default per CONTRIBUTING.md, "
                    "with metric available as a secondary option"
                ),
            )
        ]
    return []


def _is_main_guard_test(test: ast.expr) -> bool:
    """Return True if *test* is the `__name__ == "__main__"` comparison."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    for name_node, const_node in ((left, right), (right, left)):
        if (
            isinstance(name_node, ast.Name)
            and name_node.id == "__name__"
            and isinstance(const_node, ast.Constant)
            and const_node.value == "__main__"
        ):
            return True
    return False


def _calls_main(node: ast.stmt) -> bool:
    """Return True if *node* contains a call to a bare `main(...)`."""
    return any(
        isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "main"
        for sub in ast.walk(node)
    )


def check_notebook_guard(src: str, path: Path) -> list[Violation]:
    """Flag the absence of an `if __name__ == '__main__':` guard calling main().

    Accepted guard bodies: `raise SystemExit(main())` (preferred — propagates
    main()'s integer return value as the process exit code), `sys.exit(main())`,
    and the legacy bare `main()`.  The guard body is matched structurally, so an
    intervening comment, a `try:` wrapper, or a trailing `# pragma: no cover` on
    the `if` line does not hide an otherwise valid guard.
    """
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    for node in tree.body:
        if isinstance(node, ast.If) and _is_main_guard_test(node.test):
            if any(_calls_main(stmt) for stmt in node.body):
                return []

    return [
        Violation(
            check="notebook_guard",
            line=None,
            message=(
                'Missing `if __name__ == "__main__": raise SystemExit(main())` guard — '
                "required so the script runs from both a Jupyter notebook and the CLI, "
                "and so shell callers see a non-zero exit code on failure"
            ),
        )
    ]


def check_main_function(src: str, path: Path) -> list[Violation]:
    """Flag the absence of a top-level `def main()` function."""
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "main":
            return []
    return [
        Violation(
            check="main_function",
            line=None,
            message=(
                "No top-level `def main()` function — "
                "scripts must be modular with a clearly defined main() entry point"
            ),
        )
    ]


def _returns_in_own_scope(func: ast.FunctionDef) -> list[ast.Return]:
    """Return the `return` statements belonging to *func* itself.

    `ast.walk` descends into nested `def`s and lambdas, whose returns belong to
    those inner scopes — a closure inside `main()` is free to `return` nothing.
    """
    found: list[ast.Return] = []
    stack: list[ast.AST] = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Return):
            found.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return found


def _guard_propagates_exit_code(guard: ast.If) -> bool:
    """Return True if *guard* hands a value to `SystemExit` / `sys.exit`.

    Only the presence of an argument matters, not where it came from: scripts
    that stage the code in a local first (`code = main()` … `raise
    SystemExit(code)`), so a notebook kernel never sees a `SystemExit`
    traceback, satisfy the contract just as `raise SystemExit(main())` does.
    A bare `main()` call does not — the shell always sees status 0 unless
    main() happens to raise.
    """
    for node in ast.walk(guard):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            func = node.exc.func
            if isinstance(func, ast.Name) and func.id == "SystemExit" and node.exc.args:
                return True
        if isinstance(node, ast.Call) and node.args:
            if ast.unparse(node.func) in {"sys.exit", "exit"}:
                return True
    return False


def check_exit_code_contract(src: str, path: Path) -> list[Violation]:
    """Flag `main()` entry points that cannot carry an exit code to the shell.

    CONTRIBUTING.md pins `0` success / `1` runtime failure / `2` configuration
    error, returned rather than raised so `main()` stays traceback-free in a
    notebook cell.  Three ways that breaks, all decidable from the source:

    * `main()` annotated anything but `-> int` (so it yields no code at all),
    * a bare `return` / `return None` inside `main()` (no code on that path),
    * a `__main__` guard that discards main()'s value.

    The absence of `main()` or of the guard is left to `main_function` and
    `notebook_guard`; this check only grades the ones that are present.
    """
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    violations: list[Violation] = []

    main = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"),
        None,
    )
    if main is not None:
        annotation = ast.unparse(main.returns) if main.returns else None
        if annotation != "int":
            violations.append(
                Violation(
                    check="exit_code_contract",
                    line=main.lineno,
                    message=(
                        f"`main()` is annotated `-> {annotation}` — the exit-code contract "
                        "requires `-> int` (0 success, 1 runtime failure, 2 config error)"
                    ),
                )
            )
        for node in _returns_in_own_scope(main):
            if node.value is None or (
                isinstance(node.value, ast.Constant) and node.value.value is None
            ):
                violations.append(
                    Violation(
                        check="exit_code_contract",
                        line=node.lineno,
                        message=(
                            "bare `return` in `main()` yields None rather than an exit "
                            "code — return 0, 1, or 2 explicitly"
                        ),
                    )
                )

    guard = next(
        (n for n in tree.body if isinstance(n, ast.If) and _is_main_guard_test(n.test)),
        None,
    )
    if guard is not None and not _guard_propagates_exit_code(guard):
        violations.append(
            Violation(
                check="exit_code_contract",
                line=guard.lineno,
                message=(
                    "`__main__` guard discards main()'s return value, so shell callers, "
                    "cron jobs, and Makefiles see status 0 — use "
                    "`raise SystemExit(main())`"
                ),
            )
        )

    return violations


def check_logging_present(src: str) -> list[Violation]:
    """Flag scripts that don't import and use the logging module."""
    violations: list[Violation] = []
    if not re.search(r"^import logging\b", src, re.MULTILINE):
        violations.append(
            Violation(
                check="logging_present",
                line=None,
                message=(
                    "Missing `import logging` — "
                    "prefer the logging module over print() for all diagnostics and status messages"
                ),
            )
        )
    elif not re.search(r"\blogging\.", src):
        violations.append(
            Violation(
                check="logging_present",
                line=None,
                message=(
                    "`import logging` present but no `logging.` calls found — "
                    "replace print() calls with logging.info() / logging.warning() etc."
                ),
            )
        )
    return violations


def check_success_message(src: str) -> list[Violation]:
    """Flag scripts that don't log a success or completion message.

    Accepts the module-level ``logger = logging.getLogger(__name__)`` alias as
    well as bare ``logging.*`` calls — both are the logging module, which is
    what CONTRIBUTING.md asks for.
    """
    if not re.search(
        r"(?<![A-Za-z0-9_])_?(?:logging|logger|log)\.\w+\s*\([^)]*(?:success|complet|finish|done)",
        src,
        re.IGNORECASE,
    ):
        return [
            Violation(
                check="success_message",
                line=None,
                message=(
                    "No success/completion log message detected — "
                    'add e.g. logging.info("Script completed successfully.") at the end of main()'
                ),
            )
        ]
    return []


def check_no_dataclasses(src: str, path: Path) -> list[Violation]:
    """Flag any import of dataclasses or use of the @dataclass decorator."""
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    found: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "dataclasses":
                    found.append(
                        Violation(
                            check="no_dataclasses",
                            line=node.lineno,
                            message=(
                                "`import dataclasses` detected — use a plain class or "
                                "NamedTuple instead of dataclasses per house style"
                            ),
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "") == "dataclasses":
                names = ", ".join(a.name for a in node.names)
                found.append(
                    Violation(
                        check="no_dataclasses",
                        line=node.lineno,
                        message=(
                            f"`from dataclasses import {names}` detected — use a plain "
                            "class or NamedTuple instead of dataclasses per house style"
                        ),
                    )
                )
        elif isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                is_dataclass = (
                    (isinstance(decorator, ast.Name) and decorator.id == "dataclass")
                    or (
                        isinstance(decorator, ast.Attribute)
                        and decorator.attr == "dataclass"
                        and isinstance(decorator.value, ast.Name)
                        and decorator.value.id == "dataclasses"
                    )
                    or (
                        isinstance(decorator, ast.Call)
                        and (
                            (
                                isinstance(decorator.func, ast.Name)
                                and decorator.func.id == "dataclass"
                            )
                            or (
                                isinstance(decorator.func, ast.Attribute)
                                and decorator.func.attr == "dataclass"
                            )
                        )
                    )
                )
                if is_dataclass:
                    found.append(
                        Violation(
                            check="no_dataclasses",
                            line=node.lineno,
                            message=(
                                f"`@dataclass` on class `{node.name}` detected — use a "
                                "plain class or NamedTuple instead per house style"
                            ),
                        )
                    )
    return found


def check_docstring_sections(src: str, path: Path) -> list[Violation]:
    """Flag module docstrings with variant section names or missing required sections."""
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    doc = ast.get_docstring(tree)
    if doc is None:
        return [
            Violation(
                check="docstring_sections",
                line=1,
                message=(
                    "No module docstring — add one following the module-docstring "
                    "template in CONTRIBUTING.md"
                ),
            )
        ]

    found: list[Violation] = []
    for variant, canonical in _DOCSTRING_SECTION_VARIANTS.items():
        if _docstring_has_section(doc, variant):
            found.append(
                Violation(
                    check="docstring_sections",
                    line=None,
                    message=(
                        f"Module docstring section `{variant}` should be named "
                        f"`{canonical}` — use the canonical section names from "
                        "CONTRIBUTING.md"
                    ),
                )
            )

    if _OUTPUT_WRITE_PAT.search(src) and not _docstring_has_section(doc, "Outputs"):
        found.append(
            Violation(
                check="docstring_sections",
                line=None,
                message=(
                    "Script writes output file(s) but its module docstring has no "
                    "`Outputs` section — list the files it writes per CONTRIBUTING.md"
                ),
            )
        )
    if not _docstring_has_section(doc, "Typical usage"):
        found.append(
            Violation(
                check="docstring_sections",
                line=None,
                message=(
                    "Module docstring has no `Typical usage` section — say how to "
                    "run the script per CONTRIBUTING.md"
                ),
            )
        )
    return found


def check_docstring_script_refs(
    src: str, path: Path, known_names: frozenset[str] | None = None
) -> list[Violation]:
    """Flag `name.py` mentions in the module docstring that match no file in the repo.

    Only the bare filename is compared, so a reference stays valid when it is
    written with a path prefix (``scripts/operations_tools/otp_by_route.py``) or
    without one. *known_names* defaults to every .py filename in the repository.
    """
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    doc = ast.get_docstring(tree)
    if doc is None:
        return []

    known = _repo_py_filenames() if known_names is None else known_names
    missing = sorted({m for m in _PY_FILENAME_PAT.findall(doc) if m not in known})
    if not missing:
        return []

    # Report the first source line of the docstring that mentions each missing name.
    doc_node = tree.body[0]
    doc_lines = src.splitlines()[doc_node.lineno - 1 : doc_node.end_lineno]
    found: list[Violation] = []
    for name in missing:
        offset = next((i for i, line in enumerate(doc_lines) if name in line), None)
        found.append(
            Violation(
                check="docstring_script_refs",
                line=None if offset is None else doc_node.lineno + offset,
                message=(
                    f"Module docstring mentions `{name}`, but no file by that name "
                    "exists in the repository — update the name if the script was "
                    "renamed or removed"
                ),
            )
        )
    return found


def check_docstring_length(
    src: str, path: Path, max_lines: int = DOCSTRING_MAX_LINES
) -> list[Violation]:
    """Flag a module docstring longer than *max_lines* source lines.

    Lines are counted from the opening quotes to the closing quotes, inclusive,
    so the count is what a reader scrolls past at the top of the file. A missing
    docstring is left to the docstring_sections check.
    """
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError:
        return []

    if ast.get_docstring(tree) is None:
        return []

    doc_node = tree.body[0]
    n_lines = (doc_node.end_lineno or doc_node.lineno) - doc_node.lineno + 1
    if n_lines <= max_lines:
        return []
    return [
        Violation(
            check="docstring_length",
            line=doc_node.lineno,
            message=(
                f"Module docstring is {n_lines} lines (limit {max_lines}) — keep what "
                "an analyst needs to run and trust the tool and trim the rest, per "
                "CONTRIBUTING.md"
            ),
        )
    ]


# =============================================================================
# ORCHESTRATION
# =============================================================================


def audit_file(path: Path) -> FileResult:
    """Run all enabled checks against a single Python file."""
    src = _read_source(path)
    if src is None:
        return FileResult(
            path=path,
            violations=[Violation(check="io", line=None, message="File could not be read")],
        )

    enabled = CHECKS_ENABLED
    violations: list[Violation] = []

    if enabled.get("no_utils_import", True):
        violations.extend(check_no_utils_import(src, path))
    if enabled.get("config_section", True):
        violations.extend(check_config_section(src))
    if enabled.get("run_log_present", True):
        violations.extend(check_run_log_present(src))
    if enabled.get("raw_string_paths", True):
        violations.extend(check_raw_string_paths(src))
    if enabled.get("dc_crs", True):
        violations.extend(check_dc_crs(src))
    if enabled.get("imperial_units", True):
        violations.extend(check_imperial_units(src))
    if enabled.get("notebook_guard", True):
        violations.extend(check_notebook_guard(src, path))
    if enabled.get("main_function", True):
        violations.extend(check_main_function(src, path))
    if enabled.get("logging_present", True):
        violations.extend(check_logging_present(src))
    if enabled.get("success_message", True):
        violations.extend(check_success_message(src))
    if enabled.get("no_dataclasses", True):
        violations.extend(check_no_dataclasses(src, path))
    if enabled.get("docstring_sections", True):
        violations.extend(check_docstring_sections(src, path))
    if enabled.get("docstring_script_refs", True):
        violations.extend(check_docstring_script_refs(src, path))
    if enabled.get("docstring_length", True):
        violations.extend(check_docstring_length(src, path))
    if enabled.get("exit_code_contract", True):
        violations.extend(check_exit_code_contract(src, path))

    return FileResult(path=path, violations=violations)


def collect_python_files(root: Path) -> list[Path]:
    """Walk *root* and return all Python files, skipping SKIP_DIRS."""
    found: list[Path] = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in sorted(dirs) if d not in SKIP_DIRS]
        for fname in sorted(files):
            if any(fname.endswith(ext) for ext in PY_EXTENSIONS):
                found.append(Path(dirpath) / fname)
    return found


# =============================================================================
# LOGGING SETUP
# =============================================================================


def _setup_logging() -> Path:
    """Configure console + file logging and return the log file path."""
    log_root = Path(LOG_DIR)
    log_root.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = log_root / f"style_check_{ts}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    return log_file


# =============================================================================
# MAIN
# =============================================================================


def main() -> None:
    """Audit Python scripts for in-house style compliance."""
    log_file = _setup_logging()
    logging.info("Style check log → %s", log_file)

    root = Path(SCRIPTS_ROOT).resolve()
    if not root.is_dir():
        logging.error("SCRIPTS_ROOT does not exist or is not a directory: %s", root)
        sys.exit(2)

    enabled_names = [k for k, v in CHECKS_ENABLED.items() if v]
    logging.info("Auditing: %s", root)
    logging.info("Enabled checks (%d): %s", len(enabled_names), ", ".join(enabled_names))

    py_files = collect_python_files(root)
    if not py_files:
        logging.warning("No Python files found under %s", root)
        sys.exit(0)

    logging.info("Files to audit: %d", len(py_files))

    results: list[FileResult] = [audit_file(p) for p in py_files]

    passed = [r for r in results if r.passed]
    failed = [r for r in results if not r.passed]

    logging.info("─" * 72)
    logging.info(
        "RESULTS: %d passed, %d with violations (of %d total)",
        len(passed),
        len(failed),
        len(results),
    )
    logging.info("─" * 72)

    for result in failed:
        try:
            rel = result.path.relative_to(root)
        except ValueError:
            rel = result.path
        logging.warning("✗ %s  (%d violation(s))", rel, len(result.violations))
        for v in result.violations:
            loc = f"  line {v.line}" if v.line else ""
            logging.warning("    [%s]%s  %s", v.check, loc, v.message)

    if passed:
        logging.info("─" * 72)
        logging.info("✓ Files with no violations:")
        for result in passed:
            try:
                rel = result.path.relative_to(root)
            except ValueError:
                rel = result.path
            logging.info("    %s", rel)

    logging.info("─" * 72)
    if failed:
        logging.error("Style audit complete — %d file(s) have violations.", len(failed))
        sys.exit(1)
    else:
        logging.info("Style audit complete — all %d files passed.", len(results))


if __name__ == "__main__":
    main()
