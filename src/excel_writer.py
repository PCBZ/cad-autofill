"""The invoice-lines import file (issue #11): output/<shipment>/invoice_lines.xlsx.

Headings, column order and formats come from config/excel_template.toml, so a change
in Candata's template is a config change. Values are written as extracted: HS codes as
printed on the invoice (as text, so leading zeros and dots survive), units as on the
invoice until Jev maps them to Candata unit codes (#19).
"""

import tomllib
from pathlib import Path
from typing import Literal

from openpyxl import Workbook
from openpyxl.cell import Cell
from pydantic import Field, ValidationError, model_validator

from src.schema import Line, Scalar, Strict

TEMPLATE = Path(__file__).resolve().parent.parent / "config" / "excel_template.toml"
FILE_NAME = "invoice_lines.xlsx"
TEXT_FORMAT = "@"  # Excel's text format: the cell keeps "0101.21" as typed
# Column types each Line field can be written as: text stays text ("0101.21" must not
# become 101.21), and a decimal is never cut to an integer (2.5 must not become 2).
ALLOWED_TYPES = {
    str: {"text"},
    float: {"decimal", "text"},
    int: {"integer", "decimal", "text"},
}
SHEET_NAME_FORBIDDEN = set("/\\*?:[]")  # characters Excel refuses in a sheet name


class TemplateError(Exception):
    """excel_template.toml cannot be read; the message says what to fix."""


class Column(Strict):
    heading: str = Field(min_length=1)
    field: str
    type: Literal["text", "integer", "decimal"]
    format: str = ""

    @model_validator(mode="after")
    def _known_field(self) -> "Column":
        if self.field not in Line.model_fields:
            raise ValueError(f"{self.field!r} is not a Line field ({', '.join(Line.model_fields)})")
        allowed = ALLOWED_TYPES[Line.model_fields[self.field].annotation]
        if self.type not in allowed:
            raise ValueError(
                f"{self.heading}: {self.field} cannot be written as {self.type}; "
                f"use {' or '.join(sorted(allowed))}"
            )
        if self.format and self.type != "decimal":
            raise ValueError(f"{self.heading}: `format` is only for decimal columns")
        return self


class Meta(Strict):
    status: Literal["draft", "confirmed"]
    sheet: str = Field(min_length=1, max_length=31)  # Excel's sheet name limit

    @model_validator(mode="after")
    def _sheet_name(self) -> "Meta":
        refused = sorted(SHEET_NAME_FORBIDDEN & set(self.sheet))
        if refused:
            raise ValueError(
                f"sheet name {self.sheet!r} has characters Excel refuses: {' '.join(refused)}"
            )
        return self


class Template(Strict):
    meta: Meta
    column: list[Column] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_headings(self) -> "Template":
        headings = [c.heading for c in self.column]
        repeated = sorted({h for h in headings if headings.count(h) > 1})
        if repeated:
            raise ValueError(f"headings used twice: {', '.join(repeated)}")
        return self


def load_template(path: Path | None = None) -> Template:
    """Read config/excel_template.toml, or `path`."""
    path = path or TEMPLATE
    try:
        with path.open("rb") as f:
            return Template.model_validate(tomllib.load(f))
    except OSError as e:
        raise TemplateError(f"cannot read {path}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise TemplateError(f"{path.name} is not valid TOML: {e}") from e
    except ValidationError as e:
        raise TemplateError(f"{path.name} is not right: {e}") from e


def write_lines(lines: list[Line], path: Path, template: Template) -> int:
    """Write one row per line under the headings; return the number of rows written."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = template.meta.sheet
    sheet.append([c.heading for c in template.column])
    for line in sorted(lines, key=lambda line: line.line_no):
        sheet.append([_value(getattr(line, c.field), c) for c in template.column])
    for row in sheet.iter_rows(min_row=2):
        for cell, column in zip(row, template.column, strict=True):
            _format(cell, column)
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return len(lines)


def _value(value: Scalar, column: Column) -> Scalar:
    if column.type == "text":
        return str(value)
    if column.type == "integer":
        return int(value)
    return float(value)


def _format(cell: Cell, column: Column) -> None:
    if column.type == "text":
        cell.number_format = TEXT_FORMAT
        # openpyxl stores a string starting with "=" as a formula; keep it as text.
        cell.data_type = "s"
    elif column.format:
        cell.number_format = column.format
