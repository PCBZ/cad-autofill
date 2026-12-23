"""src/excel_writer.py: the invoice-lines import xlsx and its template. No model, no Candata."""

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import openpyxl

from src import excel_writer
from src.schema import Shipment
from test_validator import make_shipment

TEMPLATE_TOML = """\
[meta]
status = "draft"
sheet = "Lines"

[[column]]
heading = "HS"
field = "hs_code"
type = "text"

[[column]]
heading = "No"
field = "line_no"
type = "integer"

[[column]]
heading = "Value"
field = "amount"
type = "decimal"
format = "0.00"
"""


class TemplateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "excel_template.toml"

    def load(self, text: str) -> excel_writer.Template:
        self.path.write_text(text)
        return excel_writer.load_template(self.path)

    def test_the_repo_template_is_confirmed_and_matches_candatas_five_columns(self):
        template = excel_writer.load_template()
        self.assertEqual(template.meta.status, "confirmed")
        self.assertEqual(
            [(c.heading, c.field) for c in template.column],
            [
                ("英文产品名称", "description"),
                ("英文产品名称", "description"),
                ("HS Code", "hs_code"),
                ("数量", "quantity"),
                ("总金额", "amount"),
            ],
        )

    def test_unknown_field_is_an_error(self):
        with self.assertRaisesRegex(excel_writer.TemplateError, "'tariff' is not a Line field"):
            self.load(TEMPLATE_TOML.replace('"hs_code"', '"tariff"'))

    def test_repeated_heading_is_allowed(self):
        # Candata's own template has two columns both headed the English goods
        # description; a heading is written as literal text, never looked up by.
        template = self.load(TEMPLATE_TOML.replace('"No"', '"HS"'))
        self.assertEqual([c.heading for c in template.column], ["HS", "HS", "Value"])

    def test_text_fields_cannot_be_numbers_and_decimals_cannot_be_integers(self):
        with self.assertRaisesRegex(
            excel_writer.TemplateError, "hs_code cannot be written as decimal"
        ):
            self.load(TEMPLATE_TOML.replace('type = "text"', 'type = "decimal"'))
        text = TEMPLATE_TOML.replace(
            'field = "amount"\ntype = "decimal"\nformat = "0.00"',
            'field = "amount"\ntype = "integer"',
        )
        with self.assertRaisesRegex(
            excel_writer.TemplateError, "amount cannot be written as integer"
        ):
            self.load(text)
        # Numbers may be written as text, and an integer as a decimal.
        text = TEMPLATE_TOML.replace('type = "integer"', 'type = "text"')
        self.assertEqual(self.load(text).column[1].type, "text")

    def test_sheet_name_with_characters_excel_refuses(self):
        with self.assertRaisesRegex(excel_writer.TemplateError, "characters Excel refuses: /"):
            self.load(TEMPLATE_TOML.replace('sheet = "Lines"', 'sheet = "Lines/2026"'))

    def test_sheet_name_starting_or_ending_with_an_apostrophe(self):
        for name in ("'Lines", "Lines'"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(excel_writer.TemplateError, "apostrophe"),
            ):
                self.load(TEMPLATE_TOML.replace('sheet = "Lines"', f'sheet = "{name}"'))
        # An apostrophe inside the name is fine for Excel.
        text = TEMPLATE_TOML.replace('sheet = "Lines"', 'sheet = "Bob\'s lines"')
        self.assertEqual(self.load(text).meta.sheet, "Bob's lines")

    def test_format_only_on_decimal_columns(self):
        text = TEMPLATE_TOML.replace('type = "integer"', 'type = "integer"\nformat = "0"')
        with self.assertRaisesRegex(excel_writer.TemplateError, "only for decimal"):
            self.load(text)

    def test_the_repo_template_writes_the_hs_code_digits_only(self):
        columns = {c.field: c for c in excel_writer.load_template().column}
        self.assertTrue(columns["hs_code"].remove_dots_and_spaces)
        self.assertFalse(columns["description"].remove_dots_and_spaces)

    def test_remove_dots_and_spaces_only_on_text_columns(self):
        text = TEMPLATE_TOML.replace(
            'type = "integer"', 'type = "integer"\nremove_dots_and_spaces = true'
        )
        with self.assertRaisesRegex(excel_writer.TemplateError, "only for text"):
            self.load(text)

    def test_bad_toml_and_missing_file(self):
        with self.assertRaisesRegex(excel_writer.TemplateError, "not valid TOML"):
            self.load("[meta\n")
        with self.assertRaisesRegex(excel_writer.TemplateError, "cannot read"):
            excel_writer.load_template(self.path.with_name("missing.toml"))


class WriteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "t.toml").write_text(TEMPLATE_TOML)
        self.template = excel_writer.load_template(root / "t.toml")
        self.path = root / "out" / "invoice_lines.xlsx"

    def write(self, **line_changes) -> openpyxl.worksheet.worksheet.Worksheet:
        data = make_shipment()
        for key, value in line_changes.items():
            data["lines"][0][key] = value
        lines = Shipment.model_validate(data).lines
        self.assertEqual(excel_writer.write_lines(lines, self.path, self.template), len(lines))
        return openpyxl.load_workbook(self.path)["Lines"]

    def test_headings_then_one_row_per_line_in_template_order(self):
        sheet = self.write()
        rows = list(sheet.iter_rows(values_only=True))
        self.assertEqual(
            rows, [("HS", "No", "Value"), ("7318.15.00.10", 1, 250.0), ("7318.16.00.10", 2, 2250.0)]
        )

    def test_hs_code_stays_text_with_leading_zero(self):
        sheet = self.write(hs_code="0101.21.00")
        cell = sheet["A2"]
        self.assertEqual((cell.value, cell.data_type, cell.number_format), ("0101.21.00", "s", "@"))

    def test_hs_code_digits_only_when_the_column_asks(self):
        # Issue #81: Candata needs 1234.5678 90 as 1234567890; a leading zero stays.
        text = TEMPLATE_TOML.replace(
            'field = "hs_code"\ntype = "text"',
            'field = "hs_code"\ntype = "text"\nremove_dots_and_spaces = true',
        )
        (self.path.parent.parent / "t.toml").write_text(text)
        self.template = excel_writer.load_template(self.path.parent.parent / "t.toml")
        for printed, written in (("1234.5678 90", "1234567890"), ("0101.21.00.10", "0101210010")):
            with self.subTest(printed=printed):
                cell = self.write(hs_code=printed)["A2"]
                self.assertEqual((cell.value, cell.data_type), (written, "s"))

    def test_text_starting_with_equals_is_not_a_formula(self):
        cell = self.write(hs_code="=SUM(1,2)")["A2"]
        self.assertEqual((cell.value, cell.data_type), ("=SUM(1,2)", "s"))

    def test_decimal_format_and_integer_type(self):
        sheet = self.write()
        self.assertEqual(sheet["C2"].number_format, "0.00")
        self.assertIsInstance(sheet["B2"].value, int)

    def test_rows_follow_line_numbers(self):
        data = make_shipment()
        data["lines"].reverse()
        lines = Shipment.model_validate(data).lines
        excel_writer.write_lines(lines, self.path, self.template)
        sheet = openpyxl.load_workbook(self.path)["Lines"]
        self.assertEqual([row[1] for row in sheet.iter_rows(min_row=2, values_only=True)], [1, 2])

    def test_text_goes_in_a_shared_strings_table_not_inline(self):
        # Candata's Details Importer reads inline strings as empty cells.
        self.write()
        with zipfile.ZipFile(self.path) as z:
            sheet_xml = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
            shared = z.read("xl/sharedStrings.xml").decode("utf-8")
        self.assertNotIn("inlineStr", sheet_xml)
        self.assertIn('t="s"', sheet_xml)
        self.assertIn("<t>HS</t>", shared)
        self.assertIn("<t>7318.15.00.10</t>", shared)

    def test_no_lines_writes_only_the_headings(self):
        self.assertEqual(excel_writer.write_lines([], self.path, self.template), 0)
        self.assertEqual(openpyxl.load_workbook(self.path)["Lines"].max_row, 1)

    def test_an_unwritable_file_raises_oserror_with_its_strerror(self):
        # src/flow.py tells the person to close the file in Excel on an OSError.
        self.path.mkdir(parents=True)  # cannot be written, like a file open in Excel
        lines = Shipment.model_validate(make_shipment()).lines
        with self.assertRaises(OSError) as ctx:
            excel_writer.write_lines(lines, self.path, self.template)
        self.assertTrue(ctx.exception.strerror)

    def test_a_repeated_heading_writes_the_same_field_into_both_columns(self):
        dup_path = self.path.parent.parent / "dup.toml"
        dup_path.write_text(
            TEMPLATE_TOML.replace(
                'heading = "No"\nfield = "line_no"\ntype = "integer"',
                'heading = "HS"\nfield = "hs_code"\ntype = "text"',
            )
        )
        template = excel_writer.load_template(dup_path)
        lines = Shipment.model_validate(make_shipment()).lines
        excel_writer.write_lines(lines, self.path, template)
        rows = list(openpyxl.load_workbook(self.path)["Lines"].iter_rows(values_only=True))
        self.assertEqual(rows[0], ("HS", "HS", "Value"))
        self.assertEqual(rows[1][0], rows[1][1])


if __name__ == "__main__":
    unittest.main()
