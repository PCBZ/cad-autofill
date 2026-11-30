"""src/review.py: corrections.toml, applying it, and the report. Plain code, no model."""

import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from src import review, validator
from src.schema import Correction, CorrectionsFile, ReviewAccepted, ReviewCorrected, Shipment
from test_validator import make_shipment


def validated(**changes) -> Shipment:
    shipment = Shipment.model_validate(make_shipment(**changes))
    shipment.validation = validator.validate(shipment, amount_tolerance=0.01)
    return shipment


def weight_conflict() -> Shipment:
    return validated(
        header={
            "gross_weight": {
                "value": 1240,
                "source": "bl",
                "page": 2,
                "found": {"bl": 1240, "emf": 1300},
            }
        }
    )


class CorrectionsTomlTests(unittest.TestCase):
    def test_one_open_entry_per_issue_that_reads_back(self):
        shipment = validated(invoice_total={"value": 9999.0, "source": "ci"})
        text = review.corrections_toml(shipment.validation.open_issues)
        self.assertTrue(text.startswith("# Corrections for this shipment"))
        corrections = CorrectionsFile.model_validate(tomllib.loads(text))
        [entry] = corrections.correction
        self.assertEqual(entry.field, "invoice_total")
        self.assertEqual(entry.found, {"lines_sum": 2500.0, "ci": 9999.0})
        self.assertTrue(entry.is_open)

    def test_none_is_left_out_because_toml_has_no_null(self):
        shipment = weight_conflict()
        issue = shipment.validation.issues[0].model_copy(update={"found": {"bl": 1, "emf": None}})
        text = review.corrections_toml([issue])
        self.assertEqual(tomllib.loads(text)["correction"][0]["found"], {"bl": 1})


class ApplyTests(unittest.TestCase):
    def test_value_becomes_a_human_value_and_is_logged(self):
        shipment = weight_conflict()
        corrections = CorrectionsFile(
            correction=[
                Correction(field="header.gross_weight", issue="x", value=1300, note="scale")
            ]
        )
        records = review.apply(shipment, corrections)
        field = shipment.header.gross_weight
        self.assertEqual((field.value, field.source), (1300, "human"))
        self.assertEqual(field.found, {"bl": 1240, "emf": 1300})  # kept for the record
        self.assertEqual(
            records,
            [
                ReviewCorrected(
                    field="header.gross_weight",
                    action="corrected",
                    old=1240,
                    new=1300,
                    note="scale",
                )
            ],
        )
        self.assertTrue(validator.validate(shipment, amount_tolerance=0.01).passed)

    def test_a_missing_field_can_be_given_a_value(self):
        shipment = validated()
        corrections = CorrectionsFile(
            correction=[Correction(field="header.eta", issue="x", value="2026-12-01")]
        )
        review.apply(shipment, corrections)
        self.assertEqual(shipment.header.eta.value, "2026-12-01")
        self.assertIsNone(shipment.review[0].old)

    def test_accepting_holds_for_the_validated_values_not_the_edited_ones(self):
        shipment = weight_conflict()
        corrections = CorrectionsFile(
            correction=[
                Correction(
                    field="header.gross_weight",
                    issue="x",
                    found={"bl": 1, "emf": 2},  # a person edited `found`
                    accept=True,
                    note="EMF counts pallets",
                )
            ]
        )
        review.apply(shipment, corrections)
        [record] = shipment.review
        self.assertIsInstance(record, ReviewAccepted)
        self.assertEqual(record.values, {"bl": 1240, "emf": 1300})
        self.assertEqual(shipment.header.gross_weight.value, 1240)
        self.assertTrue(validator.validate(shipment, amount_tolerance=0.01).passed)

    def test_a_bad_entry_changes_nothing(self):
        shipment = weight_conflict()
        corrections = CorrectionsFile(
            correction=[
                Correction(field="header.gross_weight", issue="x", value=1300),
                Correction(field="header.weight", issue="x", value=1),
                Correction(field="lines", issue="x", value="2 lines"),
            ]
        )
        with self.assertRaisesRegex(review.ReviewError, "header.weight.*lines: invoice lines"):
            review.apply(shipment, corrections)
        self.assertEqual(shipment.header.gross_weight.value, 1240)
        self.assertEqual(shipment.review, [])

    def test_lines_can_be_accepted(self):
        shipment = validated(lines=[])
        corrections = CorrectionsFile(
            correction=[Correction(field="lines", issue="x", accept=True, note="lines on paper")]
        )
        review.apply(shipment, corrections)
        self.assertTrue(validator.validate(shipment, amount_tolerance=0.01).passed)


class FileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_read_reports_bad_toml_and_bad_entries(self):
        path = self.root / "corrections.toml"
        path.write_text("[[correction]\n")
        with self.assertRaisesRegex(review.ReviewError, "not valid TOML"):
            review.read_corrections(path)
        path.write_text('[[correction]]\nfield = "a"\nissue = "b"\nvalue = 1\naccept = true\n')
        with self.assertRaisesRegex(review.ReviewError, "not both"):
            review.read_corrections(path)

    def test_archive_takes_the_next_free_number(self):
        (self.root / "corrections.1.toml").write_text("")
        path = self.root / "corrections.toml"
        path.write_text("x")
        self.assertEqual(review.archive(path).name, "corrections.2.toml")
        self.assertFalse(path.exists())

    def test_waiting_for_review(self):
        for name, waiting in (("b", True), ("a", True), ("c", False)):
            (self.root / name).mkdir()
            if waiting:
                (self.root / name / "corrections.toml").write_text("")
        self.assertEqual(review.waiting_for_review(self.root), ["a", "b"])
        self.assertEqual(review.waiting_for_review(self.root / "missing"), [])


class ReportTests(unittest.TestCase):
    def test_open_issue_shows_each_document_and_the_page(self):
        text = review.report("s1", weight_conflict())
        self.assertIn("Result: FAILED, 1 open issue(s)", text)
        self.assertIn("### `header.gross_weight`", text)
        self.assertIn("| B/L | 1240 | 2 |", text)
        self.assertIn("| EMF | 1300 |  |", text)
        self.assertIn("Value used now: 1240 (from B/L)", text)
        self.assertIn("corrections.toml", text)

    def test_passed_report_is_short(self):
        text = review.report("s1", validated())
        self.assertEqual(text, "# Validation report: s1\n\nResult: passed\n")

    def test_pipes_in_values_do_not_break_the_table(self):
        shipment = validated(
            header={
                "consignee": {
                    "value": "A|B",
                    "source": "bl",
                    "found": {"bl": "A|B", "ci": "Other Co"},
                }
            }
        )
        self.assertIn("| B/L | A\\|B |", review.report("s1", shipment))


if __name__ == "__main__":
    unittest.main()
