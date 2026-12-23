"""The invoice-lines import file (issue #11): output/<shipment>/invoice_lines.xlsx.

Headings, column order and formats come from config/excel_template.toml, so a change
in Candata's template is a config change. Values are written as extracted, except
that a column with `remove_dots_and_spaces` (the HS code) has its dots and spaces
removed, as Candata needs (#81); text columns stay text, so leading zeros survive.
shipment.json keeps the code as printed.
"""

import tomllib
from pathlib import Path
from typing import Literal

import xlsxwriter
from pydantic import Field, ValidationError, model_validator
from xlsxwriter.exceptions import FileCreateError
from xlsxwriter.format import Format

from src.schema import Line, Strict, hs_for_candata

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
    remove_dots_and_spaces: bool = False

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
        if self.remove_dots_and_spaces and self.type != "text":
            raise ValueError(f"{self.heading}: `remove_dots_and_spaces` is only for text columns")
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
        if self.sheet.startswith("'") or self.sheet.endswith("'"):
            raise ValueError(
                f"sheet name {self.sheet!r} cannot start or end with an apostrophe (Excel refuses it)"
            )
        return self


class Template(Strict):
    """A heading may repeat (Candata's own template has two columns both headed the
    English goods description, both meant to hold the same value): headings are
    written as literal text for a person to read, not used to look a column up, so
    nothing here depends on them being unique."""

    meta: Meta
    column: list[Column] = Field(min_length=1)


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
    """Write one row per line under the headings; return the number of rows written.

    Written with XlsxWriter, not openpyxl: openpyxl stores every text cell as an inline
    string, which Candata's Details Importer reads as empty, while XlsxWriter uses a
    shared-strings table the way Excel itself does.

    Raises OSError if the file cannot be written (e.g. it is open in Excel).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = xlsxwriter.Workbook(str(path))
    sheet = workbook.add_worksheet(template.meta.sheet)
    formats = [_format(workbook, column) for column in template.column]
    for col, column in enumerate(template.column):
        sheet.write_string(0, col, column.heading)
    for row, line in enumerate(sorted(lines, key=lambda line: line.line_no), start=1):
        for col, column in enumerate(template.column):
            value = getattr(line, column.field)
            if column.type == "text":
                text = str(value)
                if column.remove_dots_and_spaces:
                    text = hs_for_candata(text)
                # write_string, never write: a string starting with "=" stays text.
                sheet.write_string(row, col, text, formats[col])
            else:
                number = int(value) if column.type == "integer" else float(value)
                sheet.write_number(row, col, number, formats[col])
    try:
        workbook.close()
    except FileCreateError as e:
        # XlsxWriter wraps the OSError; hand callers the original, strerror and all.
        cause = e.args[0] if e.args and isinstance(e.args[0], OSError) else OSError(str(e))
        raise cause from e
    return len(lines)


def _format(workbook: xlsxwriter.Workbook, column: Column) -> Format | None:
    if column.type == "text":
        return workbook.add_format({"num_format": TEXT_FORMAT})
    if column.format:
        return workbook.add_format({"num_format": column.format})
    return None
