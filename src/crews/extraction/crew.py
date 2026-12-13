"""The extraction crew: B/L, CI and EMF specialists in parallel, then a reconciler.

    documents -> which PDF is which (Jev, or title phrases) -> bl, ci, ci_lines, emf tasks (async)
              -> reconciler (bl, ci, emf) -> build_shipment (code) -> Shipment

Agent and task text is in config/agents.yaml and config/tasks.yaml next to this file (the
CrewAI convention). Settings are TOML: which PDF is which is decided by Jev (#18) or by
the title phrases in config/documents.toml, as settings.toml `[documents] identify_by`
says, and the model is [models] extraction.
`make_extractor(settings)` gives the function ShipmentFlow calls in its extract step.

The crew sees the document text only. It has no tools, no memory and no delegation.
"""

import functools
import tomllib
from collections.abc import Callable
from pathlib import Path

import yaml
from crewai import LLM, Agent, Crew, Process, Task
from crewai.llms.base_llm import BaseLLM
from opentelemetry import trace
from pydantic import BaseModel

from src import openrouter
from src.classifier.base import Classifier
from src.classifier.jev import open_jev
from src.crews.extraction import guardrails
from src.crews.extraction.outputs import (
    SHARED_FIELDS,
    BLReading,
    CILines,
    CIReading,
    EMFReading,
    Reading,
    Reconciled,
    SpecialistDocument,
)
from src.fingerprint import extract_fingerprint
from src.flow import ExtractionError
from src.schema import Header, HeaderField, Shipment
from src.text.pdf_text import PdfText

CONFIG_DIR = Path(__file__).parent / "config"
# CrewAI's own default, used when [crews] guardrail_max_retries is not set.
DEFAULT_MAX_RETRIES: int = Task.model_fields["guardrail_max_retries"].default
DOCUMENTS: tuple[SpecialistDocument, ...] = ("bl", "ci", "emf")
DOCUMENT_NAMES = {"bl": "bill of lading", "ci": "commercial invoice", "emf": "eManifest"}
# The specialist tasks: name -> (document it reads, output model, guardrail check).
# The invoice has two tasks, header and lines, so each has one purpose and one output.
SPECIALISTS: dict[str, tuple[SpecialistDocument, type[BaseModel], guardrails.Check]] = {
    "bl": ("bl", BLReading, guardrails.check_bl),
    "ci": ("ci", CIReading, guardrails.check_ci),
    "ci_lines": ("ci", CILines, guardrails.check_ci_lines),
    "emf": ("emf", EMFReading, guardrails.check_emf),
}


def load_config(name: str) -> dict:
    """agents.yaml or tasks.yaml: CrewAI agent and task text."""
    with (CONFIG_DIR / name).open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def document_phrases() -> dict[str, list[str]]:
    """The title phrases per document type, from documents.toml (a setting, so TOML)."""
    with (CONFIG_DIR / "documents.toml").open("rb") as f:
        return {kind: table["phrases"] for kind, table in tomllib.load(f).items()}


# --- which PDF is which ---------------------------------------------------------------

# What a PDF is: "bl", "ci" or "emf"; "other" for a document the crew does not read (it is
# left out); None when it cannot be told.
KindOf = Callable[[PdfText], str | None]
PHRASES_HINT = "add the title to src/crews/extraction/config/documents.toml"
JEV_HINT = "Jev was not sure enough; see [jev.thresholds] document_type in settings.toml"


def identify(documents: list[PdfText], kind_of: KindOf, hint: str) -> dict[str, PdfText]:
    """Map bl/ci/emf to a PDF, by what kind_of says each PDF is.

    A shipment does not need all three: a type with no matching PDF is simply absent
    from the result, and the fields only it gives are left blank downstream. At least
    one type must still be identifiable, and no type may match more than one PDF. A PDF
    that is something else ("other") is left out, and counted on the extract span.
    """
    kind_of_name = {Path(doc.path).name: kind_of(doc) for doc in documents}
    unknown = [name for name, kind in kind_of_name.items() if kind is None]
    found = {kind: [name for name, k in kind_of_name.items() if k == kind] for kind in DOCUMENTS}
    problems = [f"cannot tell what {name} is" for name in unknown] + [
        f"{DOCUMENT_NAMES[kind]}: {', '.join(names)}"
        for kind, names in found.items()
        if len(names) > 1
    ]
    if problems:
        raise ExtractionError(
            "cannot tell which PDF is the B/L, the commercial invoice and the eManifest ("
            + "; ".join(problems)
            + f"); a person needs to check, or {hint}"
        )
    trace.get_current_span().set_attribute(
        "other_documents", sum(kind == "other" for kind in kind_of_name.values())
    )
    by_kind = {
        kind: doc for doc in documents if (kind := kind_of_name[Path(doc.path).name]) in DOCUMENTS
    }
    if not by_kind:
        raise ExtractionError(
            "none of the PDFs could be told apart as a B/L, commercial invoice or eManifest; "
            f"a person needs to check, or {hint}"
        )
    return by_kind


def phrase_kind(phrases: dict[str, list[str]]) -> KindOf:
    """kind_of by the title phrases on page 1 (documents.toml): the type with the most
    matches; None if no phrase matches or two types tie. Never "other"."""

    def kind_of(doc: PdfText) -> str | None:
        first_page = doc.pages[0].text.casefold()
        scores = {k: sum(first_page.count(p.casefold()) for p in phrases[k]) for k in DOCUMENTS}
        best = max(scores.values())
        kinds = [kind for kind, score in scores.items() if score == best]
        return kinds[0] if best > 0 and len(kinds) == 1 else None

    return kind_of


def jev_kind(classifier: Classifier, threshold: float) -> KindOf:
    """kind_of by asking the classifier about page 1: its label when the label's
    probability reaches threshold, else None (a person checks)."""

    def kind_of(doc: PdfText) -> str | None:
        answer = classifier.document_type(doc.pages[0].text)
        if answer is None or answer.probability < threshold:
            return None
        return answer.label

    return kind_of


def uses_jev(settings: dict) -> bool:
    """settings.toml `[documents] identify_by`: "jev", or "phrases" (the default) for the
    title phrases in documents.toml, with no model call."""
    identify_by = settings.get("documents", {}).get("identify_by", "phrases")
    if identify_by not in ("jev", "phrases"):
        raise ValueError(f'[documents] identify_by must be "jev" or "phrases", not {identify_by!r}')
    return identify_by == "jev"


def document_type_threshold(settings: dict) -> float:
    """settings.toml `[jev.thresholds] document_type`: a number above 0 and at most 1.

    Anything else is refused before Jev is called: NaN, for one, would let every answer
    through, because no probability is ever below it.
    """
    threshold = settings["jev"]["thresholds"]["document_type"]
    number = isinstance(threshold, int | float) and not isinstance(threshold, bool)
    if not (number and 0 < threshold <= 1):
        raise ValueError(
            f"[jev.thresholds] document_type must be a number above 0 and at most 1, not {threshold!r}"
        )
    return threshold


def check_document_settings(settings: dict) -> None:
    """Raise ValueError if the settings that tell the PDFs apart are not valid."""
    if uses_jev(settings):
        document_type_threshold(settings)


def prompt_text(doc: PdfText) -> str:
    """Document text for a prompt: each page's text, then its tables one row per line."""
    parts = []
    for page in doc.pages:
        parts.append(f"=== page {page.number} ===\n{page.text.strip()}")
        for number, table in enumerate(page.tables, start=1):
            rows = "\n".join(" | ".join(row) for row in table.rows)
            parts.append(f"--- table {number} on page {page.number} ---\n{rows}")
    return "\n\n".join(parts)


# --- the crew ---------------------------------------------------------------------------


def build_crew(
    by_kind: dict[str, PdfText], llm: BaseLLM | str, max_retries: int = DEFAULT_MAX_RETRIES
) -> tuple[Crew, dict[str, Task]]:
    agents_text = load_config("agents.yaml")
    tasks_text = load_config("tasks.yaml")
    rules = tasks_text["shared"]["rules"]

    def agent(name: str) -> Agent:
        return Agent(**agents_text[name], llm=llm, allow_delegation=False, tools=[], verbose=False)

    tasks: dict[str, Task] = {}
    for name, (kind, model, check) in SPECIALISTS.items():
        if kind not in by_kind:
            continue  # this document was not given for this shipment
        doc = by_kind[kind]
        pages = len(doc.pages)
        text = tasks_text[name]
        tasks[name] = Task(
            name=name,
            # str.replace, not format: the document may contain braces.
            description=text["description"]
            .replace("{rules}", rules)
            .replace("{document}", prompt_text(doc)),
            expected_output=text["expected_output"],
            agent=agent(name),  # one agent per parallel task: CrewAI cannot share one
            output_pydantic=model,
            async_execution=True,
            guardrail=guardrails.make_guardrail(
                model, lambda parsed, check=check, pages=pages: check(parsed, pages)
            ),
            guardrail_max_retries=max_retries,
        )

    def readings() -> dict[str, BaseModel]:
        return {kind: tasks[kind].output.pydantic for kind in DOCUMENTS if kind in tasks}

    present = [kind for kind in DOCUMENTS if kind in tasks]
    available = ", ".join(f"{DOCUMENT_NAMES[kind]} ({kind})" for kind in present)
    text = tasks_text["reconciler"]
    tasks["reconciler"] = Task(
        name="reconciler",
        description=text["description"].replace("{available}", available)
        + f"\n\nThe readings are given in this order: {', '.join(present)}.",
        expected_output=text["expected_output"],
        agent=agent("reconciler"),
        context=[tasks[kind] for kind in present],
        output_pydantic=Reconciled,
        guardrail=guardrails.make_guardrail(
            Reconciled, lambda rec: guardrails.check_reconciled(rec, readings())
        ),
        guardrail_max_retries=max_retries,
    )
    crew = Crew(
        agents=[t.agent for t in tasks.values()],
        tasks=list(tasks.values()),
        process=Process.sequential,
        memory=False,
        verbose=False,
    )
    return crew, tasks


def make_llm(settings: dict) -> LLM:
    """The crew's model from settings.toml `[models] extraction`. An openrouter/ model is sent
    to `[openrouter] base_url` with the OpenRouter key, the same address and key Jev uses."""
    name = settings["models"]["extraction"]
    if not openrouter.uses_openrouter(name):
        return LLM(model=name, temperature=0)
    return LLM(
        model=name,
        base_url=openrouter.chat_base_url(settings),
        api_key=openrouter.api_key(settings),
        temperature=0,
    )


def extract_shipment(
    documents: list[PdfText],
    settings: dict,
    *,
    llm: BaseLLM | None = None,
    classifier: Classifier | None = None,
) -> Shipment:
    by_kind = identify_documents(documents, settings, classifier)
    model = llm or make_llm(settings)
    max_retries = settings.get("crews", {}).get("guardrail_max_retries", DEFAULT_MAX_RETRIES)
    crew, tasks = build_crew(by_kind, model, max_retries)
    try:
        crew.kickoff()
    except Exception as e:
        if "guardrail" in str(e):
            # The model kept giving answers the format checks reject.
            raise ExtractionError(f"extraction failed its format checks: {e}") from e
        raise
    _record_usage(crew)
    out = {name: task.output.pydantic for name, task in tasks.items()}
    bl = out.get("bl", BLReading())
    ci = out.get("ci", CIReading())
    ci_lines = out.get("ci_lines", CILines())
    emf = out.get("emf", EMFReading())
    shipment = build_shipment(bl, ci, ci_lines, emf, out["reconciler"])
    # Not a validation issue (#68: a missing document does not stop the run), but the
    # report names it, so a person knows why its fields are blank.
    shipment.missing_documents = [kind for kind in DOCUMENTS if kind not in by_kind]
    trace.get_current_span().set_attribute("missing_documents", len(shipment.missing_documents))
    return shipment


def identify_documents(
    documents: list[PdfText], settings: dict, classifier: Classifier | None = None
) -> dict[str, PdfText]:
    """identify() the way settings.toml says: with Jev (classifier, or one opened from
    `[models] jev`), or with the title phrases in documents.toml."""
    if not uses_jev(settings):
        return identify(documents, phrase_kind(document_phrases()), PHRASES_HINT)
    threshold = document_type_threshold(settings)
    if classifier is not None:
        return identify(documents, jev_kind(classifier, threshold), JEV_HINT)
    with open_jev(settings) as jev:
        return identify(documents, jev_kind(jev, threshold), JEV_HINT)


def make_extractor(settings: dict) -> Callable[[list[PdfText]], Shipment]:
    """The `extractor` ShipmentFlow calls with the PDFs: extract_shipment, settings filled in."""
    return functools.partial(extract_shipment, settings=settings)


def make_fingerprint(settings: dict) -> Callable[[list[PdfText]], str]:
    """The extract fingerprint ShipmentFlow checks before calling the extractor (#50): the PDFs,
    the prompt files in config/ and the model, plus the Jev model and threshold when Jev
    tells the PDFs apart (they decide which PDF each specialist reads)."""
    model = settings["models"]["extraction"]
    if uses_jev(settings):
        model += f" + {settings['models']['jev']} >= {document_type_threshold(settings)}"
    return lambda documents: extract_fingerprint(
        [Path(d.path) for d in documents], CONFIG_DIR, model
    )


def _record_usage(crew: Crew) -> None:
    """Token counts on the run trace's extract span (numbers only, for issue #13)."""
    usage = crew.usage_metrics
    if usage is None:
        return
    span = trace.get_current_span()
    span.set_attribute("prompt_tokens", usage.prompt_tokens)
    span.set_attribute("completion_tokens", usage.completion_tokens)
    span.set_attribute("model_requests", usage.successful_requests)


# --- readings -> Shipment (code, no model) ------------------------------------------


def _field(reading: Reading, source: SpecialistDocument) -> HeaderField:
    return HeaderField(value=reading.value, source=source, page=reading.page)


def build_shipment(
    bl: BLReading, ci: CIReading, ci_lines: CILines, emf: EMFReading, rec: Reconciled
) -> Shipment:
    # Each reading as a plain {field name: value} dict, so fields are looked up by name.
    fields: dict[SpecialistDocument, dict] = {"bl": dict(bl), "ci": dict(ci), "emf": dict(emf)}
    picks = dict(rec)
    header: dict[str, HeaderField] = {
        # The shared fields are filled below, from every document that gives them.
        name: _field(value, kind)
        for kind, values in fields.items()
        for name, value in values.items()
        if isinstance(value, Reading) and name in Header.model_fields and name not in SHARED_FIELDS
    }
    for name, documents in SHARED_FIELDS.items():
        given = {doc: fields[doc][name] for doc in documents if fields[doc][name].value != ""}
        choice = picks[name]
        if choice is not None and choice.source in given:
            source = choice.source  # only the document: the value is that document's reading
        elif given:
            source = next(iter(given))  # SHARED_FIELDS order: the B/L first
        else:
            source = documents[0]
        header[name] = HeaderField(
            value=given[source].value if source in given else "",
            source=source,
            found={doc: r.value for doc, r in given.items()},
            page=given[source].page if source in given else None,
        )
    return Shipment(
        header=Header(**header),
        invoice_total=_field(ci.invoice_total, "ci"),
        lines=ci_lines.lines,
    )
