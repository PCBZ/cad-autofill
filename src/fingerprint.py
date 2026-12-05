"""Extract fingerprints (#50): reuse a shipment's extraction when nothing that decides it changed.

The fingerprint is a SHA-256 over the PDFs' bytes (each hashed, then sorted, so file names and
attachment order do not matter), the prompt files and the model name. Code changes are left out
on purpose; after one, `main.py extract --fresh` extracts again.

The fingerprint goes to output/<shipment>/fingerprint.json and the extractor's shipment to
extraction.json, both written atomically (temporary file, then rename), the fingerprint last.
"""

import hashlib
import json
import os
import tempfile
from pathlib import Path

FINGERPRINT = "fingerprint.json"
EXTRACTION = "extraction.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_fingerprint(pdfs: list[Path], config_dir: Path, model: str) -> str:
    """The extract fingerprint of these PDFs, the prompt files in config_dir and the model."""
    documents = sorted(_sha256(p.read_bytes()) for p in pdfs)
    prompts = sorted(
        f"{p.relative_to(config_dir).as_posix()}:{_sha256(p.read_bytes())}"
        for p in config_dir.rglob("*")
        if p.is_file()
    )
    return _sha256(
        json.dumps({"documents": documents, "prompts": prompts, "model": model}).encode()
    )


def write_atomic(path: Path, text: str) -> None:
    """Write text to path through a temporary file in the same folder, then rename it."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def saved_extract_fingerprint(output_dir: Path) -> str | None:
    """The extract fingerprint saved in output_dir; None if there is none or it is unreadable."""
    try:
        saved = json.loads((output_dir / FINGERPRINT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = saved.get("extract") if isinstance(saved, dict) else None
    return value if isinstance(value, str) else None


def save_extract_fingerprint(output_dir: Path, fingerprint: str) -> None:
    """Record the extract fingerprint, keeping any other keys fingerprint.json holds."""
    path = output_dir / FINGERPRINT
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    saved["extract"] = fingerprint
    write_atomic(path, json.dumps(saved, indent=2) + "\n")
