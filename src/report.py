"""validation_report.md: what failed validation, with every document's value and page.

The layout is the Jinja2 template templates/validation_report.md.j2; this module only
gathers what the template shows. `generate_report` returns the text and ShipmentFlow
writes it next to shipment.json and corrections.toml (src/review.py).
"""

import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from src.review import CORRECTIONS, get_field
from src.schema import ReviewAccepted, ReviewCorrected, Scalar, Shipment, ValidationIssue
from src.validator import DOCUMENT_NAMES

TEMPLATES = Path(__file__).parent / "templates"
SOURCE_NAMES = {**DOCUMENT_NAMES, "lines_sum": "sum of lines", "human": "person"}


def cell(value: Scalar | None) -> str:
    """A value for a Markdown table cell or line: `|` escaped, one line, "(none)" if empty."""
    if value is None or value == "":
        return "(none)"
    return str(value).replace("|", "\\|").replace("\n", " ")


_env = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=False,  # Markdown, not HTML; table cells go through `cell`
    undefined=StrictUndefined,  # a misspelled name in the template fails loudly
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)
_env.filters["cell"] = cell


def generate_report(name: str, shipment: Shipment) -> str:
    validation = shipment.validation
    notes = {r.field: r.note for r in shipment.review if isinstance(r, ReviewAccepted)}
    text = _env.get_template("validation_report.md.j2").render(
        name=name,
        passed=validation.passed,
        open_issues=[_issue(i, shipment) for i in validation.open_issues],
        accepted=[
            {**_issue(i, shipment), "note": notes.get(i.field, "")}
            for i in validation.issues
            if i.accepted
        ],
        corrected=[r for r in shipment.review if isinstance(r, ReviewCorrected)],
        corrections_file=CORRECTIONS,
        missing=[DOCUMENT_NAMES[kind] for kind in shipment.missing_documents],
    )
    # Sections end with a blank line and start with one; keep a single blank line.
    return re.sub(r"\n{3,}", "\n\n", text).rstrip() + "\n"


def _issue(issue: ValidationIssue, shipment: Shipment) -> dict:
    """One issue for the template: a row per document, and the value used now."""
    field = get_field(shipment, issue.field)
    return {
        "field": issue.field,
        "issue": issue.issue,
        "rows": [
            {
                "document": SOURCE_NAMES.get(source, source),
                "value": value,
                # Only the page of the value in use is known.
                "page": field.page if field and field.source == source and field.page else "",
            }
            for source, value in issue.found.items()
        ],
        "used": None
        if field is None
        else {"value": field.value, "source": SOURCE_NAMES.get(field.source, field.source)},
    }
