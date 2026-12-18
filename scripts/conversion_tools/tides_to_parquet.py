"""Archive TIDES tables in Parquet, verify an archive or recover CSV copies.

Inputs
------
A CSV, an XLSX workbook or a folder of TIDES exports. The default folder
patterns select stop_visits and trips_performed only. Change PATTERNS for
other tables. Use a completed archive directory for verify and restore.

Outputs
-------
Archive mode writes one Parquet file per table, a conversion summary and
run logs. Restore creates UTF-8 CSVs in a fresh directory. Verify only reads.
Existing data is never deleted or overwritten.

Limitations
-----------
All fields are stored as UTF-8 text, including empty strings. Row order,
headers and parsed CSV fields are preserved. XLSX conversion reads cell
values, not styles, charts or formulas. Use text for identifiers in Excel.
Only restore trusted archives made by this tool.

Typical usage
-------------
Set INPUT_PATH and paste this file into one notebook cell. Default output
is a new sibling folder. Set MODE to "restore" and INPUT_PATH to the archive
folder to export CSVs for planning tools. Use --help for terminal options.
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import hashlib
import logging
import re
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from itertools import islice
from pathlib import Path
from typing import Any, Generator, Iterator, List, Optional, Sequence
from zipfile import BadZipFile

# =============================================================================
# CONFIGURATION
# =============================================================================
# === BEGIN CONFIG ===
INPUT_PATH = r""  # One CSV, one XLSX or a TIDES folder. Avoid the raw CLEVER tree.
OUTPUT_DIR = r""  # New directory only. Blank creates a sibling automatically.
MODE = "archive"  # archive, verify or restore
COMPRESSION = "zstd"  # zstd, snappy or gzip
BATCH_ROWS = 50000
CSV_ENCODING = "utf-8-sig"
RECURSIVE = False
PATTERNS = (
    "stop_visits*.csv",
    "trips_performed*.csv",
    "stop_visits*.xlsx",
    "trips_performed*.xlsx",
)
SHEETS = ()  # XLSX only. For multiple sheets give exact titles or use standard table names.
REQUIRE_RUN_LOG = True
# === END CONFIG ===

SUMMARY_FILENAME = "parquet_summary.csv"
COLUMNS = (
    "input_file",
    "sheet",
    "output_file",
    "rows",
    "columns",
    "compression",
    "input_bytes",
    "parquet_bytes",
    "values_sha256",
    "parquet_sha256",
)
LOG = logging.getLogger("tides_archive")
Rows = Iterator[Sequence[str]]


def status(message: str) -> None:
    """Keep results visible in a kernel with preconfigured logging."""
    if "ipykernel" in sys.modules:
        sys.stdout.write(message + "\n")
    else:
        LOG.info("%s", message)


def arrow() -> tuple[Any, Any]:
    """Load optional packages only for an actual conversion."""
    try:
        from importlib import import_module

        pa = import_module("pyarrow")
        pq = import_module("pyarrow.parquet")
    except (ImportError, OSError) as exc:
        raise ValueError(
            f"Enable PyArrow in this Python environment ({sys.executable}). {exc}"
        ) from exc
    return pa, pq


def file_hash(path: Path) -> str:
    """Compute a streaming digest of the physical file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Digest:
    """Hash a fixed CSV serialization to compare field boundaries and values."""

    def __init__(self) -> None:
        """Start a new table fingerprint."""
        self.hash = hashlib.sha256()
        self.writer = csv.writer(self, quoting=csv.QUOTE_ALL, lineterminator="\r\n")

    def write(self, text: str) -> int:
        """Accept a row from csv.writer without creating a second CSV."""
        self.hash.update(text.encode("utf-8"))
        return len(text)

    def add(self, record: Sequence[str]) -> None:
        """Hash one row in column order."""
        self.writer.writerow(record)


def header(values: Sequence[str]) -> list[str]:
    """Reject ambiguous header names while retaining spelling and order."""
    names = [v.strip().casefold() for v in values]
    if not names or "" in names or len(set(names)) != len(names):
        raise ValueError("Row 1 must contain unique, nonblank column names.")
    return list(values)


def excel_value(cell: Any, name: str) -> str:
    """Normalize Excel scalars and guard against lossy numeric identifiers."""
    value = cell.value
    if value is None:
        return ""
    if cell.data_type in ("f", "e"):
        raise ValueError(
            f"{cell.coordinate} contains a formula or Excel error. Supply values only."
        )
    if isinstance(value, datetime) and name.strip().casefold() == "service_date":
        if value.time() != time():
            raise ValueError(f"{cell.coordinate} contains a time in service_date. Check its value.")
        return value.date().isoformat()
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        raise ValueError(f"{cell.coordinate} is a duration. Export it as text first.")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        key = name.strip().casefold()
        if key == "id" or key.endswith("_id") or "_id_" in key:
            if int(value) != value or abs(value) >= 10**15:
                raise ValueError(f"{cell.coordinate} needs the original identifier stored as text.")
            fmt = str(cell.number_format)
            if re.fullmatch("0+", fmt):
                return str(int(value)).zfill(len(fmt))
            if fmt not in ("General", "@"):
                raise ValueError(f"Use text for the formatted ID at {cell.coordinate}.")
            return str(int(value))
    return str(value)


def excel_rows(sheet: Any) -> Rows:
    """Read the first row as headers and reject ragged or ambiguous data."""
    if hasattr(sheet, "reset_dimensions"):
        sheet.reset_dimensions()
    data = iter(sheet.iter_rows())
    first = next(data, ())
    names = header([excel_value(c, "") for c in first])
    yield names
    for i, row in enumerate(data, 2):
        if len(row) > len(names):
            raise ValueError(f"{sheet.title} row {i} extends beyond the header.")
        values = [excel_value(cell, names[j]) for j, cell in enumerate(row)]
        if not any(values):
            raise ValueError(f"{sheet.title} row {i} is blank. Supply a rectangular table.")
        yield values + [""] * (len(names) - len(values))


def sheet_stem(name: str) -> str:
    """Make a portable filename and recognize common TIDES sheet names."""
    clean = re.sub(r"[^\w.-]+", "_", name.strip()).strip("_.")
    if not clean or clean.upper() in {"CON", "AUX", "PRN", "NUL"}:
        raise ValueError(f"Rename this sheet before export: {name!r}")
    return clean.lower()


def source_tables(path: Path, args: argparse.Namespace) -> Iterator[tuple[str, str, Rows]]:
    """Keep only the current workbook or CSV stream open."""
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding=args.csv_encoding, newline="") as handle:
            yield "", path.stem, iter(csv.reader(handle, strict=True))
        return
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise ValueError("XLSX input requires openpyxl. CSV input does not.") from exc
    book = load_workbook(str(path), read_only=True, data_only=False)
    try:
        selected = list(args.sheets or book.sheetnames)
        if not selected or set(selected) - set(book.sheetnames):
            raise ValueError(f"Select valid worksheet names in {path.name}: {book.sheetnames}")
        known = {"trips_performed", "stop_visits"}
        if (
            not args.sheets
            and len(selected) > 1
            and any(sheet_stem(s) not in known for s in selected)
        ):
            raise ValueError(f"Set SHEETS explicitly for {path.name}. Found {book.sheetnames}")
        for sheet in selected:
            stem = sheet_stem(sheet)
            if (
                len(book.sheetnames) == 1
                and not path.stem.lower().startswith(tuple(known))
                and stem in known
            ):
                target = stem
            else:
                target = path.stem if len(book.sheetnames) == 1 else stem
            yield sheet, target, excel_rows(book[sheet])
    finally:
        book.close()


def discover(src: Path, args: argparse.Namespace) -> list[Path]:
    """Avoid unrelated files and preserve relative directories without merging."""
    if src.is_file():
        if src.suffix.lower() not in {".csv", ".xlsx"}:
            raise ValueError("Select a CSV or XLSX table for archive mode.")
        return [src]
    items = src.rglob("*") if args.recursive else src.iterdir()
    files = sorted(
        p
        for p in items
        if p.is_file()
        and not p.name.startswith("~$")
        and p.suffix.lower() in {".csv", ".xlsx"}
        and any(fnmatch.fnmatchcase(p.name.casefold(), pat.casefold()) for pat in args.patterns)
    )
    if not files:
        raise ValueError("No matching tables. Check INPUT_PATH, PATTERNS and RECURSIVE.")
    return files


def encode(data: Rows, dest: Path, args: argparse.Namespace) -> tuple[int, int, str]:
    """Write fixed-schema string batches with dictionary encoding and compression."""
    pa, pq = arrow()
    names = header(next(data, ()))
    digest = Digest()
    digest.add(names)
    schema = pa.schema([(name, pa.string()) for name in names])
    count = 0
    writer = pq.ParquetWriter(
        str(dest),
        schema,
        version="1.0",
        compression=args.compression,
        use_dictionary=True,
        write_statistics=True,
    )
    try:
        while True:
            batch = list(islice(data, args.batch_rows))
            if not batch:
                break
            for record in batch:
                if len(record) != len(names):
                    raise ValueError(
                        f"Record {count + 2} has {len(record)} fields. Expected {len(names)}."
                    )
                digest.add(record)
                count += 1
            arrays = [pa.array(col, type=pa.string()) for col in zip(*batch)]
            writer.write_table(
                pa.Table.from_arrays(arrays, schema=schema), row_group_size=args.batch_rows
            )
            del batch, arrays
    finally:
        writer.close()
    return count, len(names), digest.hash.hexdigest()


def decode(path: Path, output: Any = None) -> tuple[int, int, str]:
    """Inspect a single row group at a time and optionally write the recovered rows."""
    pa, pq = arrow()
    digest = Digest()
    count = 0
    with path.open("rb") as handle:
        reader = pq.ParquetFile(handle)
        names = header(reader.schema_arrow.names)
        if any(field.type != pa.string() for field in reader.schema_arrow):
            raise ValueError("Expected a text archive produced by this converter.")
        digest.add(names)
        if output is not None:
            output.writerow(names)
        for index in range(reader.num_row_groups):
            table = reader.read_row_group(index)
            if any(col.null_count for col in table.columns):
                raise ValueError(f"Unexpected nulls in {path.name}")
            values = table.to_pydict()
            for row in zip(*(values[k] for k in names)):
                digest.add(row)
                count += 1
                if output is not None:
                    output.writerow(row)
            del table, values
    return count, len(names), digest.hash.hexdigest()


def extract_config_block(source_file: Path) -> str:
    r"""Return the text between the CONFIG markers in *source_file*.

    Reads ``source_file`` as UTF-8 text and slices out the lines strictly
    *between* the first occurrence of ``# === BEGIN CONFIG ===`` and the first
    subsequent occurrence of ``# === END CONFIG ===``.  The marker lines
    themselves are excluded; whitespace and inline comments inside the block
    are preserved verbatim.

    Args:
        source_file: Path to the Python source file to scan (typically
            ``Path(__file__)`` from the calling script).

    Returns:
        The verbatim text of the configuration block, joined with ``\n``.

    Raises:
        ValueError: If either marker is missing or they appear out of order.
        OSError: If ``source_file`` cannot be read.
    """
    _BEGIN = "# === BEGIN CONFIG ==="
    _END = "# === END CONFIG ==="

    lines: list[str] = source_file.read_text(encoding="utf-8").splitlines()

    begin_idx: int | None = None
    end_idx: int | None = None
    for i, line in enumerate(lines):
        stripped: str = line.strip()
        if begin_idx is None and stripped == _BEGIN:
            begin_idx = i
        elif begin_idx is not None and stripped == _END:
            end_idx = i
            break

    if begin_idx is None or end_idx is None:
        raise ValueError(
            f"Config markers not found in '{source_file}'. Expected '{_BEGIN}' and '{_END}'."
        )

    return "\n".join(lines[begin_idx + 1 : end_idx])


def write_run_log(path: Path, args: argparse.Namespace, detail: str) -> None:
    """Record the source configuration, resolved settings and table fingerprint."""
    script = Path(globals().get("__file__") or ".")
    source = "pasted notebook cell"
    if script.is_file() and script.name == "tides_to_parquet.py":
        config = extract_config_block(script)
        source = str(script.resolve())
    else:
        config = "\n".join(
            f"{key.upper()} = {globals()[key.upper()]!r}"
            for key in vars(args)
            if key.upper() in globals()
        )
    log = path.with_name(path.stem + "_runlog.txt")
    try:
        with log.open("x", encoding="utf-8") as handle:
            handle.write(f"Created {datetime.now().astimezone().isoformat()}\nSource {source}\n")
            handle.write(f"# === BEGIN CONFIG ===\n{config}\n# === END CONFIG ===\n")
            handle.write(f"PyArrow {arrow()[0].__version__}\nEffective settings\n")
            for k, v in vars(args).items():
                handle.write(f"{k} = {v!r}\n")
            handle.write(detail + "\n")
    except OSError:
        if args.require_run_log:
            raise
        LOG.warning("Unable to write %s", log)


@contextmanager
def staging(target: Path) -> Generator[Path, None, None]:
    """Publish a verified batch together and discard only our own temporary files."""
    if target.exists() or target.is_symlink():
        raise ValueError(f"Choose a new output directory. Already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".tides-", dir=str(target.parent)))
    try:
        yield temp
        if target.exists() or target.is_symlink():
            raise ValueError(f"Output appeared during processing. Choose a new path: {target}")
        temp.rename(target)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def archive(src: Path, temp: Path, args: argparse.Namespace) -> str:
    """Compress all selected tables, budget each workbook once and check every value."""
    pa, _ = arrow()
    if not pa.Codec.is_available(args.compression):
        raise ValueError(f"Compression {args.compression} unavailable. Try snappy or gzip.")
    files = discover(src, args)
    root = src if src.is_dir() else src.parent
    seen = set()
    original = compressed = 0
    summary = temp / SUMMARY_FILENAME
    with summary.open("x", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        for path in files:
            rel = path.relative_to(root)
            before = path.stat()
            original += before.st_size
            allocated = False
            status(f"Reading {rel}")
            for sheet, stem, records in source_tables(path, args):
                if any(c in str(rel.as_posix()) for c in ("\\", ":")):
                    raise ValueError(f"Rename the source for a portable archive: {rel}")
                relative = rel.parent / (stem + ".parquet")
                if relative.as_posix().casefold() in seen:
                    raise ValueError(f"Two tables would create {relative}. Separate the exports.")
                seen.add(relative.as_posix().casefold())
                output = temp / relative
                output.parent.mkdir(parents=True, exist_ok=True)
                try:
                    expected = encode(records, output, args)
                except (ValueError, csv.Error) as exc:
                    raise ValueError(f"Check {rel} {sheet}. {exc}") from exc
                if decode(output) != expected:
                    raise ValueError(f"Read-back mismatch in {relative}. Retain the original.")
                size = output.stat().st_size
                compressed += size
                count, width, digest = expected
                fingerprint = file_hash(output)
                writer.writerow(
                    [
                        rel.as_posix(),
                        sheet,
                        relative.as_posix(),
                        count,
                        width,
                        args.compression,
                        "" if allocated else before.st_size,
                        size,
                        digest,
                        fingerprint,
                    ]
                )
                allocated = True
                write_run_log(output, args, f"{rel} {sheet}\nRows {count}\nValues SHA256 {digest}")
                status(f"Verified {relative} | {count:,} rows | {size:,} bytes")
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError(f"The source changed during conversion: {path}")
    if not original or not seen:
        raise ValueError("No data tables were found.")
    saving = 100 * (1 - compressed / original)
    change = "smaller" if saving >= 0 else "larger"
    result = (
        f"{len(seen)} tables | {original:,} input bytes | {compressed:,} Parquet bytes | "
        f"{abs(saving):.1f}% {change} (excludes logs and summary)"
    )
    write_run_log(summary, args, result)
    return result


def check_csv(path: Path) -> tuple[int, int, str]:
    """Independently read the restored CSV and confirm its serialized field values."""
    digest = Digest()
    count = 0
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        data = csv.reader(handle, strict=True)
        names = header(next(data, ()))
        digest.add(names)
        for row in data:
            digest.add(row)
            count += 1
    return count, len(names), digest.hash.hexdigest()


def review(src: Path, temp: Path | None, args: argparse.Namespace) -> str:
    """Verify manifest-listed files and optionally reconstruct ordinary CSV tables."""
    seen = set()
    summary = src / SUMMARY_FILENAME
    with summary.open(encoding="utf-8-sig", newline="") as handle:
        records = csv.DictReader(handle)
        if tuple(records.fieldnames or ()) != COLUMNS:
            raise ValueError(f"Unrecognized archive summary in {src}")
        for row in records:
            if None in row or None in row.values():
                raise ValueError("Incomplete archive summary row.")
            rel = Path(row["output_file"])
            key = rel.as_posix().casefold()
            if (
                rel.anchor
                or ".." in rel.parts
                or rel.suffix != ".parquet"
                or key in seen
                or "\\" in row["output_file"]
                or ":" in row["output_file"]
            ):
                raise ValueError(f"Invalid or repeated relative table path {rel}")
            seen.add(key)
            source = (src / rel).resolve()
            if src not in source.parents or file_hash(source) != row["parquet_sha256"]:
                raise ValueError(f"File integrity check failed for {rel}.")
            expected = (int(row["rows"]), int(row["columns"]), row["values_sha256"])
            if temp is not None:
                dest = temp / rel.with_suffix(".csv")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("x", encoding="utf-8-sig", newline="") as out:
                    actual = decode(source, csv.writer(out))
                if check_csv(dest) != expected:
                    raise ValueError(f"CSV recovery failed verification for {rel}")
                write_run_log(dest, args, f"Restored {rel}\nValues SHA256 {expected[2]}")
            else:
                actual = decode(source)
            if actual != expected:
                raise ValueError(f"Field integrity check failed for {rel}")
            status(f"Verified {rel} | {actual[0]:,} rows")
    if not seen or seen != {
        p.relative_to(src).as_posix().casefold() for p in src.rglob("*.parquet")
    }:
        raise ValueError("Archive table set differs from its summary.")
    return f"Verified {len(seen)} archived tables"


def build_arg_parser() -> argparse.ArgumentParser:
    """Expose notebook options to terminal users."""
    p = argparse.ArgumentParser(
        description="Archive, verify or recover TIDES tables.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--input-path", default=INPUT_PATH, help="Source table, folder or archive")
    p.add_argument("--output-dir", default=OUTPUT_DIR, help="New directory for completed files")
    p.add_argument(
        "--mode", choices=["archive", "verify", "restore"], default=MODE, help="Operation"
    )
    p.add_argument(
        "--compression",
        choices=["zstd", "snappy", "gzip"],
        default=COMPRESSION,
        help="Parquet compression",
    )
    p.add_argument("--batch-rows", type=int, default=BATCH_ROWS, help="Rows per write batch")
    p.add_argument("--csv-encoding", default=CSV_ENCODING, help="Encoding of source CSV files")
    p.add_argument(
        "--recursive", action="store_true", default=RECURSIVE, help="Search nested input folders"
    )
    p.add_argument("--patterns", nargs="+", default=PATTERNS, help="Folder filename patterns")
    p.add_argument("--sheets", nargs="+", default=SHEETS, help="Excel worksheet titles")
    p.add_argument(
        "--no-require-run-log",
        dest="require_run_log",
        action="store_false",
        default=REQUIRE_RUN_LOG,
        help="Continue if writing a log fails",
    )
    return p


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


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run one conversion or verification and preserve the original inputs."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    parser = build_arg_parser()
    args = parser.parse_args(notebook_safe_argv(argv))
    previous_limit = csv.field_size_limit()
    try:
        if not args.input_path or args.batch_rows <= 0:
            raise ValueError("Set INPUT_PATH and use a positive BATCH_ROWS value.")
        if args.mode not in ("archive", "verify", "restore"):
            raise ValueError("MODE must be archive, verify or restore.")
        src = Path(args.input_path).expanduser().resolve()
        if not src.exists() or (args.mode != "archive" and not src.is_dir()):
            raise ValueError(f"Check the input path for {args.mode}: {src}")
        args.input_path = str(src)
        csv.field_size_limit(max(previous_limit, 16 * 1024 * 1024))
        if args.mode == "verify":
            result = review(src, None, args)
            status(f"Success | {result} | {src}")
            return 0
        stem = src.name if src.is_dir() else src.stem
        suffix = "_parquet" if args.mode == "archive" else "_restored_csv"
        target = (
            Path(args.output_dir).expanduser().resolve()
            if args.output_dir
            else src.parent / (stem + suffix)
        )
        if src.is_dir() and src in target.parents:
            raise ValueError("Choose an output folder outside the source tree.")
        args.output_dir = str(target)
        with staging(target) as temp:
            result = archive(src, temp, args) if args.mode == "archive" else review(src, temp, args)
        if "ipykernel" in sys.modules:
            status(f"Success | {result}\nSaved in {target}")
        else:
            LOG.info("Successfully completed %s | %s\nSaved in %s", args.mode, result, target)
        return 0
    except (ValueError, LookupError, csv.Error, BadZipFile) as exc:
        LOG.error("Check inputs and settings. %s", exc)
        return 2
    except Exception as exc:
        LOG.error("Conversion failed. Keep the source files. %s: %s", type(exc).__name__, exc)
        return 1
    finally:
        csv.field_size_limit(previous_limit)


if __name__ == "__main__":
    if "ipykernel" in sys.modules:
        exit_code = main()
    else:
        raise SystemExit(main())
