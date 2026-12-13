"""src/report.py: validation_report.md from its Jinja2 template."""

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from src import validator
from src.report import generate_report
from src.schema import ReviewAccepted, ReviewCorrected
from test_review import validated, weight_conflict

FAILED_REPORT = """\
# Validation report: s1

Result: FAILED, 2 open issue(s)

## Open issues

### `invoice_total`

sum of lines 2,500.00 does not equal invoice total 9,999.00

| Document | Value | Page |
| --- | --- | --- |
| sum of lines | 2500.0 |  |
| CI | 9999.0 |  |

Value used now: 9999.0 (from CI)

### `header.gross_weight`

B/L and EMF disagree

| Document | Value | Page |
| --- | --- | --- |
| B/L | 1240 | 2 |
| EMF | 1300 |  |

Value used now: 1240 (from B/L)

Fill in corrections.toml next to this report, then run `python main.py extract <shipment folder>` again.
"""


class ReportTests(unittest.TestCase):
    def test_failed_report_shows_each_document_and_the_page(self):
        shipment = validated(
            invoice_total={"value": 9999.0, "source": "ci"},
            header=weight_conflict().header.model_dump(exclude_none=True),
        )
        self.assertEqual(generate_report("s1", shipment), FAILED_REPORT)

    def test_missing_documents_are_named(self):
        shipment = validated()
        shipment.missing_documents = ["bl", "emf"]
        self.assertIn(
            "\nMissing from this shipment: B/L, EMF. The fields only these documents give are "
            "blank: fill them in by hand.\n",
            generate_report("s1", shipment),
        )

    def test_passed_report_is_short(self):
        self.assertEqual(
            generate_report("s1", validated()), "# Validation report: s1\n\nResult: passed\n"
        )

    def test_accepted_and_corrected_sections(self):
        shipment = weight_conflict()
        shipment.review = [
            ReviewAccepted(
                field="header.gross_weight",
                action="accepted",
                values={"bl": 1240, "emf": 1300},
                note="EMF counts pallets",
            ),
            ReviewCorrected(field="header.eta", action="corrected", new="2026-12-01", note="email"),
        ]
        shipment.validation = validator.validate(shipment, amount_tolerance=0.01)
        text = generate_report("s1", shipment)
        self.assertIn("Result: passed", text)
        self.assertNotIn("## Open issues", text)
        self.assertIn(
            "## Accepted issues (check these at final review)\n\n### `header.gross_weight`", text
        )
        self.assertIn("Value used now: 1240 (from B/L)\n\nAccepted: EMF counts pallets\n", text)
        self.assertIn("- `header.eta`: (none) -> 2026-12-01 (email)\n", text)
        self.assertNotIn("\n\n\n", text)

    def test_pipes_in_values_do_not_break_the_table(self):
        shipment = validated(
            header={
                "consignee": {"value": "A|B", "source": "bl", "found": {"bl": "A|B", "ci": "Other"}}
            }
        )
        self.assertIn("| B/L | A\\|B |", generate_report("s1", shipment))


if __name__ == "__main__":
    unittest.main()
