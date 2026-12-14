"""Jev (TypeSafe AI) through OpenRouter, with the TypeSafe Python SDK.

The SDK's base URL and key are OpenRouter's (settings.toml `[openrouter]`, read through
src/openrouter.py), so there is no TypeSafe account. The model is pinned in
`[models] jev`: probabilities change between versions, so a new version means retuning
the thresholds in `[jev.thresholds]`.

Jev is not a chat model, so it is called here from code, never through CrewAI.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace
from typesafe_sdk import Choice, TypeSafeClient

from src import openrouter
from src.classifier.base import Answer

# Above about 32,000 bytes of text Jev runs in its long-context mode, which TypeSafe says is
# slower and less accurate. A first page is far below this; the cut is only a guard.
MAX_STATE_BYTES = 30_000

DOCUMENT_TYPE = Choice(
    instructions=(
        "This is the first page of one document sent for a Canadian customs entry. "
        "Which document is it?"
    ),
    criteria={
        "bl": "A bill of lading, sea waybill or air waybill issued by a carrier",
        "ci": "A commercial invoice from the seller, listing the goods and their prices",
        "emf": "A Canadian eManifest (ACI) or cargo control document with a cargo control number",
        "other": "Any other document, such as a packing list, arrival notice or certificate",
    },
)


HS_CHECK = Choice(
    instructions=(
        "An invoice line for a Canadian customs entry gives an HS code and a goods "
        "description. With them is the Canadian Customs Tariff text for the code's first "
        "six digits. Judge only from these texts: does the description fit that tariff text?"
    ),
    criteria={
        "match": "The goods described are of the kind the tariff text covers",
        "mismatch": "The goods described are clearly not of the kind the tariff text covers",
        "cannot_tell": "The description is too vague or too short to say either way",
    },
)


def hs_state(description: str, hs_code: str, tariff_text: str) -> str:
    """The text Jev reads for one line's HS check. The description comes last, so if the
    text is too long, clip() cuts only the description, never the code or tariff text
    (the longest tariff text in the T2026-3 schedule is about 9,200 characters)."""
    return (
        f"HS code on the invoice: {hs_code}\n"
        f"Customs Tariff text for its first six digits: {tariff_text}\n"
        f"Goods description on the invoice: {description}"
    )


def clip(text: str) -> str:
    """text, cut to MAX_STATE_BYTES of UTF-8 without splitting a character."""
    return text.encode("utf-8")[:MAX_STATE_BYTES].decode("utf-8", errors="ignore")


class JevClassifier:
    def __init__(self, client: TypeSafeClient):
        self.client = client
        self.requests = 0
        self.input_tokens = 0

    def document_type(self, first_page: str) -> Answer | None:
        return self._ask("document_type", DOCUMENT_TYPE, first_page)

    def hs_check(self, description: str, hs_code: str, tariff_text: str) -> Answer | None:
        return self._ask("hs_check", HS_CHECK, hs_state(description, hs_code, tariff_text))

    def _ask(self, name: str, question: Choice, state: str) -> Answer | None:
        response = self.client.system_one(state=clip(state), questions={name: question})
        self._record(response.usage.input_tokens)
        # The SDK leaves out an answer the model declined (a "refusal"), so it may be missing.
        answer = response.choices.get(name)
        if answer is None:
            return None
        return Answer(answer.choice, answer.probabilities.get(answer.choice, 0.0))

    def _record(self, input_tokens: int | None) -> None:
        """Running totals on the current span, for the cost measurement of issue #13."""
        self.requests += 1
        self.input_tokens += input_tokens or 0
        span = trace.get_current_span()
        span.set_attribute("jev_requests", self.requests)
        span.set_attribute("jev_input_tokens", self.input_tokens)


@contextmanager
def open_jev(settings: dict) -> Iterator[JevClassifier]:
    """A JevClassifier for settings.toml `[models] jev`; its HTTP client is closed on exit."""
    with TypeSafeClient(
        api_key=openrouter.api_key(settings),
        model=settings["models"]["jev"],
        base_url=openrouter.base_url(settings),
    ) as client:
        yield JevClassifier(client)
