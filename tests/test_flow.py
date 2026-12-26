"""ShipmentFlow and `main.py extract`, with a fake extractor: no model, no network."""

import contextlib
import copy
import importlib.util
import io
import json
import sys
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import openpyxl
import pymupdf

from src.review import read_corrections
from src.schema import HsCheck, Shipment
from test_pdf_text import INVOICE_LINES, add_text_page, make_scan
from test_validator import make_shipment

HAVE_CREWAI = importlib.util.find_spec("crewai") is not None
SETTINGS = {
    "text": {"min_chars_per_page": 50},
    "validation": {"amount_tolerance": 0.01},
    "models": {"extraction": "openrouter/anthropic/claude-haiku-5.5"},
    "crews": {"guardrail_max_retries": 1},
    "openrouter": {"api_key_env": "OPENROUTER_API_KEY", "base_url": "https://openrouter.ai/api"},
}
EMAIL = {
    "message_id": "18c2f0a9d3e4b5c6",
    "thread_id": "18c2f0a9d3e4b5c6",
    "from": "docs@client.example",
    "subject": "",
    "received": "2026-11-23T14:05:00Z",
}


class FakeExtractor:
    """Stands in for the extraction crew and remembers how it was called."""

    def __init__(self, shipment: dict):
        self.shipment = shipment
        self.calls: list[list] = []

    def __call__(self, documents):
        self.calls.append(documents)
        return Shipment.model_validate(copy.deepcopy(self.shipment))


def bad_total_shipment() -> dict:
    return make_shipment(invoice_total={"value": 9999.0, "source": "ci"})


def weight_conflict_shipment() -> dict:
    """The B/L and the EMF give different gross weights."""
    data = make_shipment()
    data["header"]["gross_weight"] = {
        "value": 1240,
        "source": "bl",
        "page": 2,
        "found": {"bl": 1240, "emf": 1300},
    }
    return data


def conflict_shipment() -> dict:
    """A wrong invoice total and a gross weight the documents disagree on."""
    data = weight_conflict_shipment()
    data["invoice_total"] = {"value": 9999.0, "source": "ci"}
    return data


def fill_in(output_dir: Path, values: dict, accept: dict | None = None) -> None:
    """Fill in corrections.toml the way a person would: by editing the text."""
    path = output_dir / "corrections.toml"
    entries = path.read_text().split("[[correction]]")
    for i, entry in enumerate(entries):
        for field, value in values.items():
            if f'field = "{field}"' in entry:
                entry = entry.replace('value = ""', f'value = "{value}"')
        for field, note in (accept or {}).items():
            if f'field = "{field}"' in entry:
                entry = entry.replace("accept = false", "accept = true")
                entry = entry.replace('note = ""', f'note = "{note}"')
        entries[i] = entry
    path.write_text("[[correction]]".join(entries))


@unittest.skipUnless(HAVE_CREWAI, "needs requirements-extract.txt")
class FlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.shipment_dir = root / "inbox" / "20261123-abc"
        self.shipment_dir.mkdir(parents=True)
        self.output_dir = root / "output" / "20261123-abc"

    def add_pdfs(self, count: int = 3) -> None:
        for name in ("bl", "ci", "emf")[:count]:
            doc = pymupdf.open()
            add_text_page(doc, [f"{name.upper()} " + line for line in INVOICE_LINES])
            doc.save(self.shipment_dir / f"{name}.pdf")
            doc.close()

    def run_flow(self, extractor):
        from src.flow import run_extract

        return run_extract(SETTINGS, self.shipment_dir, self.output_dir, extractor=extractor)

    def test_passing_shipment_is_written(self):
        from src.flow import OUTCOME_DONE

        self.add_pdfs()
        (self.shipment_dir / "email.json").write_text(json.dumps(EMAIL))
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertEqual(len(extractor.calls), 1)
        self.assertEqual(len(extractor.calls[0]), 3)  # all three documents were read
        saved = Shipment.model_validate_json((self.output_dir / "shipment.json").read_text())
        self.assertTrue(saved.validation.passed)
        self.assertEqual(saved.email.message_id, "18c2f0a9d3e4b5c6")  # from email.json
        self.assertIn("Result: passed", (self.output_dir / "validation_report.md").read_text())
        sheet = openpyxl.load_workbook(self.output_dir / "invoice_lines.xlsx").active
        self.assertEqual(sheet.max_row, 3)  # headings and the two lines
        self.assertIn("done: ", state.messages[0])
        self.assertIn("(2 invoice lines)", state.messages[0])
        self.assertEqual(len(state.messages), 1)  # the repo template is confirmed, no warning

    def test_failed_validation_stops_for_a_person(self):
        from src.flow import OUTCOME_NEEDS_REVIEW

        self.add_pdfs()
        state = self.run_flow(FakeExtractor(bad_total_shipment()))
        self.assertEqual(state.outcome, OUTCOME_NEEDS_REVIEW)
        report = (self.output_dir / "validation_report.md").read_text()
        self.assertIn("FAILED", report)
        self.assertIn("invoice_total", report)
        self.assertFalse((self.output_dir / "invoice_lines.xlsx").exists())
        saved = Shipment.model_validate_json((self.output_dir / "shipment.json").read_text())
        self.assertFalse(saved.validation.passed)

    def test_scanned_pdf_stops_before_extraction(self):
        from src.flow import OUTCOME_SCANNED

        self.add_pdfs(2)
        source = pymupdf.open()
        add_text_page(source, INVOICE_LINES)
        scan = make_scan(source)
        scan.save(self.shipment_dir / "emf.pdf")
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_SCANNED)
        self.assertIn("emf.pdf", state.messages[0])
        self.assertEqual(extractor.calls, [])
        self.assertFalse((self.output_dir / "shipment.json").exists())

    def test_folder_without_pdfs(self):
        from src.flow import OUTCOME_NO_PDFS

        extractor = FakeExtractor(make_shipment())
        self.assertEqual(self.run_flow(extractor).outcome, OUTCOME_NO_PDFS)
        self.assertEqual(extractor.calls, [])

    def test_unreadable_pdf(self):
        from src.flow import OUTCOME_UNREADABLE

        self.add_pdfs(2)
        (self.shipment_dir / "emf.pdf").write_text("not a pdf")
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_UNREADABLE)
        self.assertIn("emf.pdf", state.messages[0])
        self.assertEqual(extractor.calls, [])

    def test_invalid_email_json_stops(self):
        from src.flow import OUTCOME_UNREADABLE

        self.add_pdfs()
        (self.shipment_dir / "email.json").write_text('{"message_id": 1}')
        extractor = FakeExtractor(make_shipment())
        self.assertEqual(self.run_flow(extractor).outcome, OUTCOME_UNREADABLE)
        self.assertEqual(extractor.calls, [])

    def test_missing_email_json_is_fine(self):
        from src.flow import OUTCOME_DONE

        self.add_pdfs()
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertIsNone(state.shipment.email)

    def test_extraction_error_stops_for_a_person(self):
        from src.flow import OUTCOME_EXTRACTION_FAILED, ExtractionError

        def extractor(documents):
            raise ExtractionError("cannot tell which PDF is the B/L")

        self.add_pdfs()
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_EXTRACTION_FAILED)
        self.assertEqual(state.messages, ["cannot tell which PDF is the B/L"])
        self.assertIsNone(state.shipment)
        self.assertNotIn("validate", [s["name"] for s in self.spans()])

    def test_failed_validation_writes_corrections_toml(self):
        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        corrections = read_corrections(self.output_dir / "corrections.toml")
        self.assertEqual(
            [c.field for c in corrections.correction], ["invoice_total", "header.gross_weight"]
        )
        self.assertTrue(all(c.is_open for c in corrections.correction))
        weight = corrections.correction[1]
        self.assertEqual(weight.found, {"bl": 1240, "emf": 1300})
        report = (self.output_dir / "validation_report.md").read_text()
        self.assertIn("| EMF | 1300 |", report)
        self.assertIn("| B/L | 1240 | 2 |", report)  # the page of the value used

    def test_filled_in_corrections_finish_without_the_extractor(self):
        from src.flow import OUTCOME_DONE

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertEqual(extractor.calls, [])
        saved = self.saved()
        self.assertTrue(saved.validation.passed)
        self.assertEqual(saved.header.gross_weight.source, "human")
        self.assertEqual(saved.invoice_total.value, "2500")  # as typed; the validator reads it
        self.assertEqual([r.field for r in saved.review], ["invoice_total", "header.gross_weight"])
        self.assertFalse((self.output_dir / "corrections.toml").exists())
        self.assertTrue((self.output_dir / "corrections.1.toml").exists())
        self.assertIn(
            "Values corrected at review", (self.output_dir / "validation_report.md").read_text()
        )

    def test_an_open_entry_stops_without_the_extractor(self):
        from src.flow import OUTCOME_NEEDS_REVIEW

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500"})
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_NEEDS_REVIEW)
        self.assertEqual(extractor.calls, [])
        self.assertIn("1 open entry: header.gross_weight", state.messages[0])
        self.assertTrue((self.output_dir / "corrections.toml").exists())  # not applied
        self.assertEqual(self.saved().review, [])

    def test_a_second_round_keeps_the_first_rounds_corrections(self):
        from src.flow import OUTCOME_DONE, OUTCOME_NEEDS_REVIEW

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        # Round 1: the weight is right, the total still wrong.
        fill_in(self.output_dir, {"invoice_total": "2400", "header.gross_weight": "1240"})
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_NEEDS_REVIEW)
        corrections = read_corrections(self.output_dir / "corrections.toml")
        self.assertEqual([c.field for c in corrections.correction], ["invoice_total"])
        # Round 2.
        fill_in(self.output_dir, {"invoice_total": "2500"})
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_DONE)
        saved = self.saved()
        self.assertEqual(saved.header.gross_weight.value, "1240")
        self.assertEqual(saved.header.gross_weight.source, "human")
        self.assertEqual(len(saved.review), 3)
        self.assertTrue((self.output_dir / "corrections.2.toml").exists())

    def test_an_accepted_issue_does_not_block_and_stays_in_the_report(self):
        from src.flow import OUTCOME_DONE

        self.add_pdfs()
        self.run_flow(FakeExtractor(weight_conflict_shipment()))
        fill_in(self.output_dir, {}, accept={"header.gross_weight": "EMF counts the pallets"})
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertIn("write_excel", [s["name"] for s in self.spans()])
        saved = self.saved()
        self.assertTrue(saved.validation.passed)
        self.assertTrue(saved.validation.issues[0].accepted)
        self.assertEqual(saved.header.gross_weight.value, 1240)  # unchanged
        report = (self.output_dir / "validation_report.md").read_text()
        self.assertIn("Accepted issues", report)
        self.assertIn("EMF counts the pallets", report)

    def test_a_reviewed_shipment_is_reused_not_extracted_again(self):
        from src.flow import OUTCOME_DONE

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        self.assertEqual(self.run_flow(FakeExtractor(make_shipment())).outcome, OUTCOME_DONE)
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertIn("used the reviewed", state.messages[0])
        self.assertIn("delete", state.messages[0])
        self.assertEqual(extractor.calls, [])
        self.assertEqual(len(self.saved().review), 2)  # kept
        self.assertEqual(self.saved().invoice_total.source, "human")
        # Deleting the output folder starts over.
        shutil.rmtree(self.output_dir)
        self.assertEqual(self.run_flow(extractor).outcome, OUTCOME_DONE)
        self.assertEqual(len(extractor.calls), 1)

    def test_an_xlsx_that_could_not_be_written_is_written_on_the_next_run(self):
        from src.flow import OUTCOME_DONE, OUTCOME_WRITE_FAILED

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        xlsx = self.output_dir / "invoice_lines.xlsx"
        xlsx.mkdir()  # cannot be written, like a file open in Excel on Windows
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_WRITE_FAILED)
        self.assertIn("close it, then run extract again", state.messages[-1])
        self.assertFalse((self.output_dir / "corrections.toml").exists())  # applied, archived
        xlsx.rmdir()
        extractor = FakeExtractor(make_shipment())
        self.assertEqual(self.run_flow(extractor).outcome, OUTCOME_DONE)
        self.assertEqual(extractor.calls, [])
        self.assertTrue(xlsx.is_file())
        self.assertEqual(len(self.saved().review), 2)

    def test_a_failed_run_removes_the_xlsx_of_an_earlier_passing_run(self):
        from src.flow import OUTCOME_NEEDS_REVIEW

        self.add_pdfs()
        self.run_flow(FakeExtractor(make_shipment()))
        self.assertTrue((self.output_dir / "invoice_lines.xlsx").exists())
        state = self.run_flow(FakeExtractor(bad_total_shipment()))
        self.assertEqual(state.outcome, OUTCOME_NEEDS_REVIEW)
        self.assertFalse((self.output_dir / "invoice_lines.xlsx").exists())

    def test_a_second_round_report_shows_the_typed_total_as_the_persons(self):
        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2400", "header.gross_weight": "1240"})
        self.run_flow(FakeExtractor(make_shipment()))
        report = (self.output_dir / "validation_report.md").read_text()
        self.assertIn("| person | 2400.0 |", report)
        self.assertNotIn("| CI |", report)

    def test_a_mistake_in_corrections_changes_nothing(self):
        from src.flow import OUTCOME_NEEDS_REVIEW

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        path = self.output_dir / "corrections.toml"
        path.write_text(path.read_text().replace('"header.gross_weight"', '"header.weight"'))
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_NEEDS_REVIEW)
        self.assertIn("header.weight", state.messages[0])
        self.assertEqual(self.saved().review, [])
        self.assertTrue(path.exists())

    def saved(self) -> Shipment:
        return Shipment.model_validate_json((self.output_dir / "shipment.json").read_text())

    def test_unreadable_email_json_stops(self):
        from src.flow import OUTCOME_UNREADABLE

        self.add_pdfs()
        (self.shipment_dir / "email.json").mkdir()
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_UNREADABLE)

    def test_resume_without_saved_shipment_stops(self):
        from src.flow import OUTCOME_UNREADABLE

        self.output_dir.mkdir(parents=True)
        (self.output_dir / "corrections.toml").write_text("")
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_UNREADABLE)

    def spans(self) -> list[dict]:
        text = (self.output_dir / "trace.jsonl").read_text()
        return [json.loads(line) for line in text.splitlines()]

    def test_trace_has_steps_but_no_document_text(self):
        self.add_pdfs()
        self.run_flow(FakeExtractor(make_shipment()))
        text = (self.output_dir / "trace.jsonl").read_text()
        spans = self.spans()
        self.assertEqual(
            [s["name"] for s in spans],
            ["load", "extract", "validate", "classify", "write_excel", "run"],
        )
        load = spans[0]
        self.assertEqual(load["attributes"]["pdfs"], 3)
        self.assertEqual(load["resource"]["attributes"]["shipment"], "20261123-abc")
        self.assertEqual(spans[-1]["attributes"]["outcome"], "done")
        self.assertNotIn("INV-2026", text)
        self.assertNotIn("Shenzhen", text)

    def run_with_hs_checker(self, hs_checker):
        from src.flow import run_extract

        return run_extract(
            SETTINGS,
            self.shipment_dir,
            self.output_dir,
            extractor=FakeExtractor(make_shipment()),
            hs_checker=hs_checker,
        )

    def test_the_hs_check_flags_lines_in_the_report_and_goes_on(self):
        from src.flow import OUTCOME_DONE

        def hs_checker(lines):
            self.assertEqual([line.hs_code for line in lines], ["7318.15.00.10", "7318.16.00.10"])
            return [
                HsCheck(line_no=1, outcome="match", subheading="7318.15", probability=0.9),
                HsCheck(line_no=2, outcome="mismatch", subheading="7318.16", probability=0.85),
            ]

        self.add_pdfs()
        state = self.run_with_hs_checker(hs_checker)
        self.assertEqual(state.outcome, OUTCOME_DONE)  # a flagged line does not stop the run
        self.assertIn("HS check: 1 line(s) to look at in validation_report.md", state.messages)
        saved = Shipment.model_validate_json((self.output_dir / "shipment.json").read_text())
        self.assertEqual([c.outcome for c in saved.hs_checks], ["match", "mismatch"])
        report = (self.output_dir / "validation_report.md").read_text()
        self.assertIn("does not fit the tariff text (0.85)", report)
        self.assertTrue((self.output_dir / "invoice_lines.xlsx").exists())
        classify = {s["name"]: s for s in self.spans()}["classify"]["attributes"]
        self.assertEqual((classify["hs_match"], classify["hs_mismatch"]), (1, 1))
        trace = (self.output_dir / "trace.jsonl").read_text()
        # Dotted forms only: a bare "7318" also turns up in random trace and span ids.
        for code in ("7318.15.00.10", "7318.16.00.10", "7318.15", "7318.16"):
            self.assertNotIn(code, trace)

    def test_when_every_line_matches_nothing_is_flagged(self):
        from src.flow import OUTCOME_DONE
        from src.schema import HsCheck

        def hs_checker(lines):
            return [HsCheck(line_no=line.line_no, outcome="match") for line in lines]

        self.add_pdfs()
        state = self.run_with_hs_checker(hs_checker)
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertFalse([m for m in state.messages if m.startswith("HS check")])
        classify = {s["name"]: s for s in self.spans()}["classify"]["attributes"]
        self.assertEqual(classify["hs_match"], 2)
        self.assertNotIn("hs_mismatch", classify)

    def test_a_skipped_check_still_writes_the_report_and_the_xlsx(self):
        from src.classifier.hs_check import HsCheckSkipped
        from src.flow import OUTCOME_DONE

        def hs_checker(lines):
            raise HsCheckSkipped("a Jev request failed (TypeSafeAPIConnectionError)", "jev")

        self.add_pdfs()
        state = self.run_with_hs_checker(hs_checker)
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertIn(
            "HS check skipped: a Jev request failed (TypeSafeAPIConnectionError)", state.messages
        )
        self.assertTrue((self.output_dir / "invoice_lines.xlsx").exists())
        self.assertTrue((self.output_dir / "validation_report.md").exists())
        self.assertEqual(self.saved().hs_checks, [])
        classify = {s["name"]: s for s in self.spans()}["classify"]["attributes"]
        self.assertEqual(classify["skipped"], "jev")

    def test_answers_saved_by_an_earlier_run_are_not_kept(self):
        from src.flow import OUTCOME_DONE

        self.add_pdfs()
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        self.run_with_hs_checker(lambda lines: [HsCheck(line_no=1, outcome="mismatch")])
        self.assertEqual(len(self.saved().hs_checks), 1)
        # Reviewed now: the next run loads that shipment.json, answers and all, and runs
        # with the check off. The saved answer must not survive into the new outputs.
        state = self.run_flow(FakeExtractor(make_shipment()))
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertIn("used the reviewed", state.messages[0])
        self.assertEqual(self.saved().hs_checks, [])
        self.assertNotIn("HS code check", (self.output_dir / "validation_report.md").read_text())

    def test_trace_marks_a_failed_step_without_the_message(self):
        def extractor(documents):
            raise RuntimeError("connection reset while sending INV-2026")

        self.add_pdfs()
        with self.assertRaises(RuntimeError):
            self.run_flow(extractor)
        spans = {s["name"]: s for s in self.spans()}
        self.assertEqual(spans["load"]["status"]["status_code"], "UNSET")
        self.assertEqual(spans["extract"]["status"]["status_code"], "ERROR")
        self.assertEqual(spans["extract"]["status"]["description"], "RuntimeError")
        self.assertNotIn("INV-2026", (self.output_dir / "trace.jsonl").read_text())
        self.assertEqual(spans["extract"]["events"], [])  # no exception text recorded
        self.assertEqual(spans["run"]["status"]["status_code"], "ERROR")


@unittest.skipUnless(HAVE_CREWAI, "needs requirements-extract.txt")
class ExtractCacheTests(unittest.TestCase):
    """#50: an unchanged shipment reuses its saved extraction; --fresh calls the extractor."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.shipment_dir = root / "inbox" / "s1"
        self.shipment_dir.mkdir(parents=True)
        self.output_dir = root / "output" / "s1"
        for name in ("bl", "ci", "emf"):
            doc = pymupdf.open()
            add_text_page(doc, [f"{name.upper()} " + line for line in INVOICE_LINES])
            doc.save(self.shipment_dir / f"{name}.pdf")
            doc.close()
        self.key = "k1"

    def fingerprint(self, documents):
        self.assertEqual(len(documents), 3)
        return self.key

    def saved(self) -> dict:
        return json.loads((self.output_dir / "extraction.json").read_text())

    def run_flow(self, extractor, *, fresh: bool = False):
        from src.flow import run_extract

        return run_extract(
            SETTINGS,
            self.shipment_dir,
            self.output_dir,
            extractor=extractor,
            fingerprint=self.fingerprint,
            fresh=fresh,
        )

    def test_an_unchanged_shipment_reuses_the_saved_extraction(self):
        from src.flow import OUTCOME_DONE

        extractor = FakeExtractor(make_shipment())
        self.assertEqual(self.run_flow(extractor).outcome, OUTCOME_DONE)
        first = (self.output_dir / "shipment.json").read_text()
        self.assertEqual(self.saved()["fingerprint"], "k1")
        state = self.run_flow(extractor)
        self.assertEqual(state.outcome, OUTCOME_DONE)
        self.assertEqual(len(extractor.calls), 1)  # no second call
        self.assertIn("reused the saved extraction", state.messages[0])
        self.assertIn("--fresh", state.messages[0])
        self.assertEqual((self.output_dir / "shipment.json").read_text(), first)

    def test_a_changed_fingerprint_extracts_again(self):
        extractor = FakeExtractor(make_shipment())
        self.run_flow(extractor)
        self.key = "k2"  # a PDF, a prompt or the model changed
        state = self.run_flow(extractor)
        self.assertEqual(len(extractor.calls), 2)
        self.assertNotIn("reused", " ".join(state.messages))
        self.assertEqual(self.saved()["fingerprint"], "k2")

    def test_an_extraction_saved_under_another_fingerprint_is_not_reused(self):
        """The fingerprint travels with its result: going back to k1 after a k2 run (k2's
        result now saved) extracts again instead of reusing k2's result for k1 (PR #71)."""
        extractor = FakeExtractor(make_shipment())
        self.run_flow(extractor)
        self.key = "k2"
        self.run_flow(extractor)
        self.key = "k1"
        self.run_flow(extractor)
        self.assertEqual(len(extractor.calls), 3)
        self.assertEqual(self.saved()["fingerprint"], "k1")

    def test_a_saved_extraction_without_a_fingerprint_extracts_again(self):
        extractor = FakeExtractor(make_shipment())
        self.run_flow(extractor)
        shipment = self.saved()["shipment"]
        for saved in (shipment, [shipment], {"shipment": shipment}):
            (self.output_dir / "extraction.json").write_text(json.dumps(saved))
            self.run_flow(extractor)
        self.assertEqual(len(extractor.calls), 4)

    def test_fresh_extracts_again_and_replaces_the_saved_extraction(self):
        self.run_flow(FakeExtractor(make_shipment()))
        redone = make_shipment(invoice_total={"value": 2500.0, "source": "ci"})
        extractor = FakeExtractor(redone)
        state = self.run_flow(extractor, fresh=True)
        self.assertEqual(len(extractor.calls), 1)
        self.assertNotIn("reused", " ".join(state.messages))
        saved = Shipment.model_validate(self.saved()["shipment"])
        self.assertEqual(saved.invoice_total.value, 2500.0)

    def test_a_failed_extraction_leaves_nothing_cached(self):
        from src.flow import OUTCOME_EXTRACTION_FAILED, ExtractionError

        def extractor(documents):
            raise ExtractionError("cannot tell what x.pdf is")

        self.assertEqual(self.run_flow(extractor).outcome, OUTCOME_EXTRACTION_FAILED)
        self.assertFalse((self.output_dir / "extraction.json").exists())

    def test_an_unreadable_saved_extraction_extracts_again(self):
        extractor = FakeExtractor(make_shipment())
        self.run_flow(extractor)
        (self.output_dir / "extraction.json").write_text("{not json")
        self.run_flow(extractor)
        self.assertEqual(len(extractor.calls), 2)

    def test_the_saved_extraction_is_the_extractors_answer(self):
        """Validation and corrections go to shipment.json, never into extraction.json."""
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        extractor = FakeExtractor(make_shipment())
        self.run_flow(extractor)  # resume: corrections applied, no extractor
        self.assertEqual(extractor.calls, [])
        saved = Shipment.model_validate(self.saved()["shipment"])
        self.assertIsNone(saved.validation)
        self.assertEqual(saved.review, [])

    def test_reviewed_mode_comes_first_even_with_fresh(self):
        self.run_flow(FakeExtractor(conflict_shipment()))
        fill_in(self.output_dir, {"invoice_total": "2500", "header.gross_weight": "1240"})
        self.run_flow(FakeExtractor(make_shipment()))
        extractor = FakeExtractor(make_shipment())
        state = self.run_flow(extractor, fresh=True)
        self.assertEqual(extractor.calls, [])
        self.assertIn("used the reviewed", state.messages[0])


class MainExtractTests(unittest.TestCase):
    """`main.extract` end to end: exit codes and what it tells the person."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shipment_dir = self.root / "inbox" / "s1"
        self.shipment_dir.mkdir(parents=True)
        self.settings = {**SETTINGS, "paths": {"output": str(self.root / "output")}}

    def run_main(self, *, key_missing: bool = False) -> tuple[int, str, str]:
        import main

        out, err = io.StringIO(), io.StringIO()
        # No .env and no real key: the flow stops before any model call in these tests.
        with (
            mock.patch.object(main, "load_env", lambda: None),
            mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key-not-used"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            if key_missing:
                del os.environ["OPENROUTER_API_KEY"]
            code = main.extract(self.settings, self.shipment_dir)
        return code, out.getvalue(), err.getvalue()

    def test_missing_openrouter_key_exits_1(self):
        code, _, err = self.run_main(key_missing=True)
        self.assertEqual(code, 1)
        self.assertIn("OPENROUTER_API_KEY", err)

    def test_the_key_is_read_from_the_variable_settings_name(self):
        self.settings = {**self.settings, "openrouter": {"api_key_env": "CAD_TEST_KEY"}}
        code, _, err = self.run_main()  # OPENROUTER_API_KEY is set, CAD_TEST_KEY is not
        self.assertEqual(code, 1)
        self.assertIn("CAD_TEST_KEY is not set", err)

    def test_jev_needs_the_key_too(self):
        self.settings = {
            **self.settings,
            "models": {"extraction": "local/model"},
            "documents": {"identify_by": "jev"},
            "jev": {"thresholds": {"document_type": 0.8}},
        }
        code, _, err = self.run_main(key_missing=True)
        self.assertEqual(code, 1)
        self.assertIn("OPENROUTER_API_KEY is not set", err)

    def test_a_bad_document_type_threshold_exits_1(self):
        self.settings = {
            **self.settings,
            "documents": {"identify_by": "jev"},
            "jev": {"thresholds": {"document_type": float("nan")}},
        }
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("[jev.thresholds] document_type", err)

    def test_the_hs_check_needs_the_key_too(self):
        self.settings = {
            **self.settings,
            "models": {"extraction": "local/model"},
            "hs_check": {"enabled": True, "tariff": "config/tariff/hs6.json"},
            "jev": {"thresholds": {"hs_check": 0.8}},
        }
        code, _, err = self.run_main(key_missing=True)
        self.assertEqual(code, 1)
        self.assertIn("OPENROUTER_API_KEY is not set", err)

    def test_a_bad_hs_check_setting_exits_1(self):
        self.settings = {**self.settings, "hs_check": {"enabled": "yes"}}
        code, _, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("settings.toml: [hs_check] enabled must be true or false", err)

    def test_scanned_pdf_exits_4(self):
        source = pymupdf.open()
        add_text_page(source, INVOICE_LINES)
        make_scan(source).save(self.shipment_dir / "ci.pdf")
        code, out, _ = self.run_main()
        self.assertEqual(code, 4)
        self.assertIn("ci.pdf", out)

    def test_empty_folder_exits_4(self):
        self.assertEqual(self.run_main()[0], 4)

    def test_broken_import_template_exits_1_before_any_model_call(self):
        template = self.root / "excel_template.toml"
        template.write_text("[meta]\n")
        with mock.patch("src.excel_writer.TEMPLATE", template):
            code, out, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("excel_template.toml is not right", err)
        self.assertEqual(out, "")
        self.assertFalse((self.root / "output" / "s1").exists())

    def test_fresh_is_an_extract_option_only(self):
        import main

        folder = str(self.shipment_dir)
        self.assertFalse(main.parse_args(["extract", folder]).fresh)
        self.assertTrue(main.parse_args(["extract", folder, "--fresh"]).fresh)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main.parse_args(["fill", folder, "--fresh"])

    def test_lists_other_shipments_waiting_for_review(self):
        waiting = self.root / "output" / "s0"
        waiting.mkdir(parents=True)
        (waiting / "corrections.toml").write_text("")
        _, out, _ = self.run_main()
        self.assertIn("other shipments waiting for review: s0", out)


if __name__ == "__main__":
    unittest.main()
