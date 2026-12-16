"""The extract -> fill handoff: which shipment.json and invoice_lines.xlsx belong
together (issue #28).

extract writes output/<shipment>/fill_manifest.json right after it writes the xlsx,
with the SHA-256 of both files. fill checks both files against it before touching
Candata, and checks the xlsx again just before the import. A pair copied over
separately, or a file from another extract run, is refused, so a fill never types the
header of one extract and imports the lines of another (row count and total alone
cannot tell them apart).

Standard library only: fill's computer does not install requirements-extract.txt.
"""

import hashlib
import json
from pathlib import Path

MANIFEST = "fill_manifest.json"
MANIFEST_FORMAT = 1
SHIPMENT_FILE = "shipment.json"
# The same as src.excel_writer.FILE_NAME (a test checks): excel_writer needs
# requirements-extract.txt, which the Candata (fill-only) computer does not install.
XLSX_FILE = "invoice_lines.xlsx"


class HandoffError(RuntimeError):
    """The manifest is missing or unreadable, or a file does not match it."""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_manifest(output_dir: Path) -> Path:
    """Record the SHA-256 of shipment.json and invoice_lines.xlsx as they are now.
    Written to a temporary file first, so a reader never sees half of it."""
    data = {
        "format": MANIFEST_FORMAT,
        "files": {name: sha256(output_dir / name) for name in (SHIPMENT_FILE, XLSX_FILE)},
    }
    path = output_dir / MANIFEST
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def check_manifest(output_dir: Path) -> dict[str, str]:
    """The recorded hashes ({file name: sha256}), once both files match them. Raises
    `HandoffError` naming what to do."""
    path = output_dir / MANIFEST
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HandoffError(
            f"{path} does not exist: run extract again (it writes this file with the xlsx)"
        ) from None
    except (OSError, ValueError) as e:
        raise HandoffError(f"cannot read {path}: {e}") from e
    if not isinstance(data, dict):
        data = {}
    files = data.get("files")
    if data.get("format") != MANIFEST_FORMAT or not isinstance(files, dict):
        raise HandoffError(f"{path} is not a format {MANIFEST_FORMAT} manifest: run extract again")
    for name in (SHIPMENT_FILE, XLSX_FILE):
        file = output_dir / name
        if not file.is_file():
            raise HandoffError(f"{file} does not exist: run extract again")
        if files.get(name) != sha256(file):
            raise HandoffError(
                f"{file} does not match {MANIFEST}: it is not the file extract wrote with the "
                "other one. Run extract again, and copy the whole output folder together"
            )
    return files
