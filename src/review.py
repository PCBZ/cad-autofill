"""Human review of validation failures (issue #36): corrections.toml and applying what a
person filled in. The report next to it is src/report.py.

    validate failed -> write_review: shipment.json, validation_report.md, corrections.toml
    a person fills in corrections.toml (a `value`, or `accept = true` with a `note`)
    main.py extract again -> apply_corrections -> validate -> ...

Plain code, no model: a resumed run never calls the extraction crew. Every change is
logged in `Shipment.review`, and an applied corrections.toml is renamed to
corrections.<n>.toml so it is never applied twice.
"""

import tomllib
from pathlib import Path

import tomli_w
from pydantic import ValidationError

from src.schema import (
    CorrectionsFile,
    Header,
    HeaderField,
    ReviewAccepted,
    ReviewCorrected,
    ReviewRecord,
    Shipment,
    ValidationIssue,
)

CORRECTIONS = "corrections.toml"

CORRECTIONS_HELP = """\
# Corrections for this shipment: one [[correction]] per open validation issue.
# See validation_report.md next to this file for each document's value and page.
#
# For each entry, do one of these:
#   value = "..."                the correct value (a number may be written as a number)
#   accept = true, note = "..."  the documents really differ and the extracted value
#                                stands; say why in the note
# Leave `field`, `issue` and the [correction.found] values as they are.
# Then run `python main.py extract <shipment folder>` again. It applies these without
# reading the PDFs again, and renames this file to corrections.<n>.toml.

"""


class ReviewError(Exception):
    """corrections.toml cannot be read or applied; the message says what to fix."""


# --- writing ---------------------------------------------------------------------------


def corrections_toml(issues: list[ValidationIssue]) -> str:
    """corrections.toml text: one entry per open issue, `value` left empty."""
    entries = [
        {
            "field": issue.field,
            "issue": issue.issue,
            "value": "",
            "accept": False,
            "note": "",
            # TOML has no null.
            "found": {k: v for k, v in issue.found.items() if v is not None},
        }
        for issue in issues
    ]
    return CORRECTIONS_HELP + tomli_w.dumps({"correction": entries})


# --- reading and applying -------------------------------------------------------------


def read_corrections(path: Path) -> CorrectionsFile:
    try:
        with path.open("rb") as f:
            return CorrectionsFile.model_validate(tomllib.load(f))
    except tomllib.TOMLDecodeError as e:
        raise ReviewError(f"{path.name} is not valid TOML: {e}") from e
    except ValidationError as e:
        raise ReviewError(f"{path.name} has an entry that is not right: {e}") from e


def apply(shipment: Shipment, corrections: CorrectionsFile) -> list[ReviewRecord]:
    """Apply every filled-in entry to `shipment` and log it in `shipment.review`.

    Checks all entries first, so a file with a mistake changes nothing.
    """
    problems = [p for c in corrections.correction if (p := _cannot_apply(c.field, c.accept))]
    if problems:
        raise ReviewError(f"{CORRECTIONS}: " + "; ".join(problems))
    current = {i.field: i.found for i in shipment.validation.issues} if shipment.validation else {}
    records: list[ReviewRecord] = []
    for c in corrections.correction:
        if c.accept:
            # The values the acceptance holds for: the issue as validated, not as edited.
            values = current.get(c.field, c.found)
            records.append(
                ReviewAccepted(field=c.field, action="accepted", values=values, note=c.note)
            )
            continue
        old = get_field(shipment, c.field)
        _set(
            shipment,
            c.field,
            HeaderField(value=c.value, source="human", found=old.found if old else {}),
        )
        records.append(
            ReviewCorrected(
                field=c.field,
                action="corrected",
                old=old.value if old else None,
                new=c.value,
                note=c.note,
            )
        )
    shipment.review.extend(records)
    return records


def _cannot_apply(field: str, accept: bool) -> str | None:
    if accept:
        return None
    if field == "lines":
        return "lines: invoice lines cannot be typed here; accept the issue or fix the documents"
    if field.startswith("lines["):
        return (
            f"{field}: a line's value cannot be typed here; accept the issue (the xlsx then "
            "has it as shown under for_candata, to fix in Candata) or fix the documents"
        )
    if field == "invoice_total" or _header_name(field) in Header.model_fields:
        return None
    return f"{field}: not a field a value can be given for"


def _header_name(field: str) -> str:
    return field.removeprefix("header.") if field.startswith("header.") else ""


def get_field(shipment: Shipment, field: str) -> HeaderField | None:
    """The value a validation issue is about: "invoice_total" or "header.<name>"."""
    if field == "invoice_total":
        return shipment.invoice_total
    name = _header_name(field)
    return getattr(shipment.header, name) if name in Header.model_fields else None


def _set(shipment: Shipment, field: str, value: HeaderField) -> None:
    if field == "invoice_total":
        shipment.invoice_total = value
    else:
        setattr(shipment.header, _header_name(field), value)


def archive(path: Path) -> Path:
    """Rename corrections.toml to the first free corrections.<n>.toml."""
    n = 1
    while (target := path.with_name(f"corrections.{n}.toml")).exists():
        n += 1
    return path.rename(target)


def waiting_for_review(output_root: Path) -> list[str]:
    """Shipments in output/ that stopped for a person (a corrections.toml is waiting)."""
    if not output_root.is_dir():
        return []
    return sorted(d.name for d in output_root.iterdir() if (d / CORRECTIONS).is_file())
