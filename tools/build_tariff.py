"""Build the 6-digit Customs Tariff table the HS check reads (issue #19).

Downloads CBSA's Customs Tariff schedule spreadsheet (settings.toml `[hs_check] source`,
about 4 MB) to a temporary file, writes `[hs_check] tariff` (config/tariff/hs6.json by
default), and deletes the download. The table is not committed (CBSA's terms; see
src/tariff.py), so run this once on each computer that runs `extract`, and again when CBSA
issues a new edition (update `source` first).

Usage
-----
    python tools/build_tariff.py
    python tools/build_tariff.py --xlsx <schedule.xlsx>    a copy already on this computer

Needs requirements-extract.txt (openpyxl).
"""

import argparse
import shutil
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.tariff import TariffError, read_schedule, subheadings_from_rows, write_tariff

DOWNLOAD_TIMEOUT_SECONDS = 120


def download(url: str, path: Path) -> None:
    if not url.startswith("https://www.cbsa-asfc.gc.ca/"):
        raise TariffError(f"[hs_check] source must be on https://www.cbsa-asfc.gc.ca/, not {url}")
    try:
        with (
            urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response,
            path.open("wb") as f,
        ):
            shutil.copyfileobj(response, f)
    except OSError as e:  # URLError and HTTPError are OSErrors
        raise TariffError(f"could not download {url} ({e})") from None


def build(source: str, output: Path, xlsx: Path | None = None) -> int:
    """Write the table from `xlsx`, or from a download of `source`; return its size."""
    if xlsx is not None:
        subheadings = subheadings_from_rows(read_schedule(xlsx))
    else:
        with tempfile.TemporaryDirectory() as folder:  # the download is deleted on exit
            path = Path(folder) / "schedule.xlsx"
            download(source, path)
            subheadings = subheadings_from_rows(read_schedule(path))
    write_tariff(output, subheadings, source if xlsx is None else str(xlsx))
    return len(subheadings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--xlsx", type=Path, help="read this schedule file instead of downloading")
    parser.add_argument(
        "--settings", type=Path, default=ROOT / "config" / "settings.toml", help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)
    with args.settings.open("rb") as f:
        hs_check = tomllib.load(f)["hs_check"]
    output = ROOT / hs_check["tariff"]
    try:
        count = build(hs_check["source"], output, args.xlsx)
    except TariffError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"wrote {output} ({count} subheadings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
