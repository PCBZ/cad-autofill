"""The 6-digit Customs Tariff table the HS check reads (#19).

Built by tools/build_tariff.py from CBSA's Customs Tariff schedule spreadsheet, on the
computer that runs `extract`. Not committed: CBSA's terms allow reproducing its content
for non-commercial use only, and the repository is public.

The spreadsheet has one row per code, its own text only, in DESC1 (DESC2 and DESC3 carry
the rest of a long text):
    01.01          heading        Live horses, asses, mules and hinnies.
    0101.2         group          Horses:
    0101.21        subheading     (only when Canada splits it into several tariff items)
    0101.21.00     tariff item    Pure-bred breeding animals
    0101.21.00.00  statistical    Pure-bred breeding animals
A subheading's text in the table is heading, then group, then its own text, joined by
" - " as in CBSA's HTML schedule: "Live horses, asses, mules and hinnies. - Horses: -
Pure-bred breeding animals". Subheading text alone is often just "Other".
"""

import datetime as dt
import json
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

from src.fingerprint import write_atomic

TARIFF_FORMAT = 1  # the table's layout; raise it when the layout changes


class TariffError(Exception):
    """The tariff table or its source is missing or unreadable."""


def subheadings_from_rows(rows: Iterable[tuple[str, str]]) -> dict[str, str]:
    """(code, text) rows of the schedule -> {"0101.21": "heading - group - own text"}.

    A subheading's own text is its 6-digit row's when there is one; otherwise its one
    8-digit tariff item's (Canada did not split it, so the item's text is the subheading's).
    A subheading met only in longer codes (one in the T2026-3 schedule) gets the heading
    and group text alone.
    """
    headings: dict[str, str] = {}  # 4 digits
    groups: dict[str, str] = {}  # 5 digits
    own: dict[str, str] = {}  # 6 digits
    items: dict[str, str] = {}  # 6 digits -> the first 8-digit item's text
    seen: set[str] = set()  # 6 digits of every code with 6 digits or more
    for code, text in rows:
        digits = re.sub(r"\D", "", code)
        text = " ".join(text.split())
        if len(digits) >= 6:
            seen.add(digits[:6])
        if not text:
            continue
        if len(digits) == 4:
            headings[digits] = text
        elif len(digits) == 5:
            groups[digits] = text
        elif len(digits) == 6:
            own[digits] = text
        elif len(digits) == 8:
            items.setdefault(digits[:6], text)
    table = {}
    for six in sorted(seen):
        parts = [headings.get(six[:4]), groups.get(six[:5]), own.get(six) or items.get(six)]
        table[f"{six[:4]}.{six[4:]}"] = " - ".join(p for p in parts if p)
    return table


def read_schedule(path: Path) -> list[tuple[str, str]]:
    """(code, text) rows from CBSA's schedule spreadsheet (sheet "Data")."""
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        workbook = load_workbook(path, read_only=True)
    except (OSError, KeyError, zipfile.BadZipFile, InvalidFileException) as e:
        raise TariffError(f"cannot read {path} as a spreadsheet ({e})") from None
    try:
        sheet = workbook["Data"] if "Data" in workbook.sheetnames else workbook.worksheets[0]
        rows = sheet.iter_rows(values_only=True)
        heading = [str(c or "").strip() for c in next(rows, ())]
        try:
            code_col = heading.index("TARIFF")
            text_cols = [heading.index(name) for name in ("DESC1", "DESC2", "DESC3")]
        except ValueError:
            raise TariffError(
                f"{path} has no TARIFF and DESC1-DESC3 columns: CBSA changed the layout"
            ) from None
        out = []
        for row in rows:
            code = str(row[code_col] or "").strip()
            text = " ".join(str(row[i] or "").strip() for i in text_cols)
            if code:
                out.append((code, text))
        return out
    finally:
        workbook.close()


def write_tariff(path: Path, subheadings: dict[str, str], source: str) -> None:
    if not subheadings:
        raise TariffError(f"no subheadings found in {source}")
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "format": TARIFF_FORMAT,
        "source": source,
        "built": dt.date.today().isoformat(),
        "subheadings": subheadings,
    }
    write_atomic(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def load_tariff(path: Path) -> dict[str, str]:
    """The table's subheadings: "8406.90" -> its text, heading first."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TariffError(
            f"{path} not found; build it with `python tools/build_tariff.py`"
        ) from None
    except (OSError, ValueError) as e:
        raise TariffError(f"cannot read {path} ({e}); build it again") from None
    if not isinstance(data, dict) or data.get("format") != TARIFF_FORMAT:
        raise TariffError(f"{path} has an unknown layout; build it again")
    subheadings = data.get("subheadings")
    if not isinstance(subheadings, dict) or not subheadings:
        raise TariffError(f"{path} lists no subheadings; build it again")
    return subheadings
