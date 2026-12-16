"""ShipmentFlow: the fixed order of the extract command.

    load -> extract -> validate -+- passed -> classify -> write_excel -> done
               (same PDFs, prompts and model as last time: the saved extraction, no
                extraction call; classify still asks Jev when the HS check is on)
                                 `- failed -> write_review -> stop for a person
    load (corrections.toml found) -> apply_corrections -> validate -> ...
    load (already reviewed, no corrections.toml) -> validate -> ...  saved shipment.json, no
        extraction call;
        delete output/<shipment>/ to extract again from the PDFs

The steps that call a model are passed in from outside: `extractor` (the extraction crew,
src/crews/extraction) and `hs_checker` (Jev's HS check, src/classifier/hs_check.py, #19);
main.py builds them, tests pass fakes. The other steps are code; the review files and
corrections are src/review.py (#36), the import file is src/excel_writer.py (#11). Jev's
document types (#18) are decided inside the extractor, before the crew runs, since they
pick which PDF each specialist reads. classify runs the HS check after validation, so its
answers are not part of the saved extraction; they only flag lines in the report.

The Flow state is not persisted: a stopped run resumes from output/<shipment>/shipment.json.
"""

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from crewai.flow.flow import Flow, listen, or_, router, start
from opentelemetry.trace import Span

from src import excel_writer, handoff, report, review, validator
from src.classifier.hs_check import HsChecker, HsCheckSkipped
from src.fingerprint import EXTRACTION, write_atomic
from src.schema import Email, Shipment, ShipmentState
from src.telemetry import RunTrace
from src.text.pdf_text import PdfReadError, PdfText, read_pdf

OUTCOME_DONE = "done"
OUTCOME_NO_PDFS = "no_pdfs"
OUTCOME_UNREADABLE = "unreadable"
OUTCOME_SCANNED = "scanned"
OUTCOME_NEEDS_REVIEW = "needs_review"
OUTCOME_EXTRACTION_FAILED = "extraction_failed"
OUTCOME_WRITE_FAILED = "write_failed"

Extractor = Callable[[list[PdfText]], Shipment]
Fingerprint = Callable[[list[PdfText]], str]  # the extract fingerprint of these documents


class ExtractionError(Exception):
    """An extractor could not produce a shipment from these documents (which PDF is
    which is unclear, or the model's answers kept failing the format checks). The run
    stops for a person; other errors, such as a network failure, are not caught."""


class ShipmentFlow(Flow[ShipmentState]):
    def __init__(
        self,
        *,
        shipment_dir: Path,
        output_dir: Path,
        settings: dict,
        extractor: Extractor,
        template: excel_writer.Template,
        fingerprint: Fingerprint | None = None,
        fresh: bool = False,
        hs_checker: HsChecker | None = None,
    ):
        super().__init__(suppress_flow_events=True)
        self.hs_checker = hs_checker  # None: the HS check is off
        self.shipment_dir = shipment_dir
        self.output_dir = output_dir
        self.settings = settings
        self.extractor = extractor
        self.template = template
        self.fingerprint = fingerprint  # None: no reuse, as in tests of the other steps
        self.fresh = fresh  # extract again even when the fingerprint matches
        self.trace = RunTrace(output_dir / "trace.jsonl", shipment=shipment_dir.name)
        self.documents: list[PdfText] = []
        self.email: Email | None = None
        self.mode = "fresh"  # fresh, resume or reviewed: set by load, read by route
        self.state.shipment_dir = str(shipment_dir)

    # --- load -------------------------------------------------------------------

    @start()
    def load(self) -> None:
        with self.trace.step("load") as span:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            if (self.output_dir / review.CORRECTIONS).exists():
                span.set_attribute("mode", "resume")
                self.mode = "resume"
                saved = self.output_dir / "shipment.json"
                if not saved.exists():
                    return self._stop(
                        OUTCOME_UNREADABLE, f"{review.CORRECTIONS} found but {saved} is missing"
                    )
                self.state.shipment = Shipment.model_validate_json(
                    saved.read_text(encoding="utf-8")
                )
                return
            reviewed = self._reviewed_shipment()
            if reviewed:
                # A fresh run would overwrite the person's values and the review log, so
                # use them as saved: validate again and rewrite the outputs (the xlsx, if
                # an earlier run could not write it). No extraction call; the HS check,
                # when on, runs again on the saved lines.
                span.set_attribute("mode", "reviewed")
                self.mode = "reviewed"
                self.state.shipment = reviewed
                self.state.messages.append(
                    f"used the reviewed {self.output_dir / 'shipment.json'}; to extract again "
                    f"from the PDFs, delete {self.output_dir} first"
                )
                return
            span.set_attribute("mode", "fresh")
            self._read_inputs(span)

    def _reviewed_shipment(self) -> Shipment | None:
        """The saved shipment, if a person gave values or accepted issues at review."""
        saved = self.output_dir / "shipment.json"
        if not saved.exists():
            return None
        try:
            shipment = Shipment.model_validate_json(saved.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None  # unreadable: nothing worth keeping, extract again
        return shipment if shipment.review else None

    def _read_inputs(self, span: Span) -> None:
        pdfs = sorted(p for p in self.shipment_dir.iterdir() if p.suffix.lower() == ".pdf")
        span.set_attribute("pdfs", len(pdfs))
        if not pdfs:
            return self._stop(OUTCOME_NO_PDFS, f"no PDF files in {self.shipment_dir}")
        min_chars = self.settings["text"]["min_chars_per_page"]
        documents = []
        for pdf in pdfs:
            try:
                documents.append(read_pdf(pdf, min_chars_per_page=min_chars))
            except PdfReadError as e:
                return self._stop(OUTCOME_UNREADABLE, str(e))
        scanned = [Path(d.path).name for d in documents if d.scanned]
        if scanned:
            return self._stop(
                OUTCOME_SCANNED,
                "scanned PDF, no text layer to read; a person needs to handle it: "
                + ", ".join(scanned),
            )
        self.documents = documents
        email_file = self.shipment_dir / "email.json"
        if email_file.exists():
            try:
                self.email = Email.model_validate_json(email_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                return self._stop(OUTCOME_UNREADABLE, f"email.json is not valid: {e}")

    def _stop(self, outcome: str, message: str) -> None:
        self.state.outcome = outcome
        self.state.messages.append(message)

    @router(load)
    def route(self) -> str:
        if self.state.outcome:
            return "stopped"
        return self.mode

    # --- extract ----------------------------------------------------------------

    @listen("fresh")
    def extract(self) -> None:
        with self.trace.step("extract") as span:
            key = self.fingerprint(self.documents) if self.fingerprint else None
            shipment = self._saved_extraction(key) if key and not self.fresh else None
            span.set_attribute("cached", shipment is not None)
            if shipment is not None:
                self.state.messages.append(
                    "reused the saved extraction (same PDFs, prompts and model); to extract "
                    "again, run extract with --fresh"
                )
            else:
                try:
                    shipment = self.extractor(self.documents)
                except ExtractionError as e:
                    span.set_attribute("failed", type(e).__name__)
                    return self._stop(OUTCOME_EXTRACTION_FAILED, str(e))
                if key:
                    self._save_extraction(shipment, key)
            if shipment.email is None:
                shipment.email = self.email
            self.state.shipment = shipment
            span.set_attribute("lines", len(shipment.lines))

    def _saved_extraction(self, key: str) -> Shipment | None:
        """The saved extraction, if it was saved with this fingerprint and still loads."""
        try:
            saved = json.loads((self.output_dir / EXTRACTION).read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("fingerprint") != key:
                return None
            return Shipment.model_validate(saved.get("shipment"))
        except (OSError, ValueError):
            return None  # missing, unreadable or an older format: extract again

    def _save_extraction(self, shipment: Shipment, key: str) -> None:
        # One file, one atomic write: the fingerprint and its result are replaced together.
        saved = {
            "fingerprint": key,
            "shipment": shipment.model_dump(mode="json", by_alias=True, exclude_none=True),
        }
        write_atomic(self.output_dir / EXTRACTION, json.dumps(saved, indent=2) + "\n")

    @listen("resume")
    def apply_corrections(self) -> None:
        with self.trace.step("apply_corrections") as span:
            path = self.output_dir / review.CORRECTIONS
            try:
                corrections = review.read_corrections(path)
                self.state.corrections = corrections.correction
                still_open = corrections.open_entries()
                span.set_attribute("open_entries", len(still_open))
                if still_open:
                    return self._stop(
                        OUTCOME_NEEDS_REVIEW,
                        f"{path} still has {len(still_open)} open entr"
                        + ("y" if len(still_open) == 1 else "ies")
                        + ": "
                        + ", ".join(c.field for c in still_open)
                        + "; give a `value`, or `accept = true` with a `note`, then run "
                        "extract again",
                    )
                records = review.apply(self.state.shipment, corrections)
            except review.ReviewError as e:
                return self._stop(OUTCOME_NEEDS_REVIEW, str(e))
            span.set_attribute("applied", len(records))
            # Save before renaming: the amended shipment.json is never older than the rename.
            self._save()
            review.archive(path)

    # --- validate ---------------------------------------------------------------

    @router(or_(extract, apply_corrections, "reviewed"))
    def validate(self) -> str:
        if self.state.outcome:  # extract or apply_corrections stopped
            return "stopped"
        with self.trace.step("validate") as span:
            tolerance = self.settings["validation"]["amount_tolerance"]
            result = validator.validate(self.state.shipment, amount_tolerance=tolerance)
            self.state.shipment.validation = result
            span.set_attribute("open_issues", len(result.open_issues))
            return "passed" if result.passed else "failed"

    @listen("failed")
    def write_review(self) -> None:
        with self.trace.step("write_review"):
            # An xlsx from an earlier passing run must not sit next to a failed one.
            (self.output_dir / excel_writer.FILE_NAME).unlink(missing_ok=True)
            self._save()
            open_issues = self.state.shipment.validation.open_issues
            corrections = self.output_dir / review.CORRECTIONS
            corrections.write_text(review.corrections_toml(open_issues), encoding="utf-8")
            self._stop(
                OUTCOME_NEEDS_REVIEW,
                f"validation failed, {len(open_issues)} open issue(s); see "
                f"{self.output_dir / 'validation_report.md'}, fill in {corrections}, "
                "then run extract again",
            )

    # --- classify, write_excel ------------------------------------------------

    @listen("passed")
    def classify(self) -> None:
        with self.trace.step("classify") as span:
            shipment = self.state.shipment
            shipment.hs_checks = []  # never keep answers about lines as they were before
            if self.hs_checker is None:
                span.set_attribute("skipped", "HS check is off ([hs_check] enabled)")
                return
            try:
                shipment.hs_checks = self.hs_checker(shipment.lines)
            except HsCheckSkipped as e:
                span.set_attribute("skipped", e.reason)
                self.state.messages.append(f"HS check skipped: {e}")
                return
            # Counts only, never descriptions or codes.
            for outcome, count in Counter(c.outcome for c in shipment.hs_checks).items():
                span.set_attribute(f"hs_{outcome}", count)
            flagged = sum(c.outcome != "match" for c in shipment.hs_checks)
            if flagged:
                self.state.messages.append(
                    f"HS check: {flagged} line(s) to look at in validation_report.md"
                )

    @listen(classify)
    def write_excel(self) -> None:
        with self.trace.step("write_excel") as span:
            self._save()
            path = self.output_dir / excel_writer.FILE_NAME
            try:
                rows = excel_writer.write_lines(self.state.shipment.lines, path, self.template)
                # Pairs this xlsx with the shipment.json saved above, for fill (#28).
                handoff.write_manifest(self.output_dir)
            except OSError as e:
                span.set_attribute("failed", type(e).__name__)
                return self._stop(
                    OUTCOME_WRITE_FAILED,
                    f"could not write {path} ({e.strerror or e}); if it is open in Excel, "
                    "close it, then run extract again",
                )
            span.set_attribute("rows", rows)
            span.set_attribute("template", self.template.meta.status)
            self.state.outcome = OUTCOME_DONE
            self.state.messages.append(f"done: {path} ({rows} invoice lines)")
            if self.template.meta.status == "draft":
                self.state.messages.append(
                    f"{excel_writer.TEMPLATE.name} is still a draft: check its columns "
                    "against Candata's import template before importing"
                )

    # --- outputs ----------------------------------------------------------------

    def _save(self) -> None:
        shipment = self.state.shipment
        (self.output_dir / "shipment.json").write_text(
            shipment.model_dump_json(indent=2, by_alias=True, exclude_none=True), encoding="utf-8"
        )
        if shipment.validation is not None:
            (self.output_dir / "validation_report.md").write_text(
                report.generate_report(self.shipment_dir.name, shipment), encoding="utf-8"
            )


def run_extract(
    settings: dict,
    shipment_dir: Path,
    output_dir: Path,
    *,
    extractor: Extractor,
    template: excel_writer.Template | None = None,
    fingerprint: Fingerprint | None = None,
    fresh: bool = False,
    hs_checker: HsChecker | None = None,
) -> ShipmentState:
    """Run the extract command for one shipment folder and return the final state.

    The import template is read before anything else, so a broken
    config/excel_template.toml (excel_writer.TemplateError) costs no model call.
    With `fingerprint`, an unchanged shipment reuses its saved extraction unless `fresh`.
    With `hs_checker`, classify runs the HS check (#19); without it the check is off.
    """
    flow = ShipmentFlow(
        shipment_dir=shipment_dir,
        output_dir=output_dir,
        settings=settings,
        extractor=extractor,
        template=template or excel_writer.load_template(),
        fingerprint=fingerprint,
        fresh=fresh,
        hs_checker=hs_checker,
    )
    try:
        with flow.trace.step("run") as span:
            flow.kickoff()
            span.set_attribute("outcome", flow.state.outcome)
    finally:
        flow.trace.close()
    return flow.state
