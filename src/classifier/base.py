"""The classifier interface (design doc, "Jev classification").

Code decides with these answers, so each one carries the probability of the label chosen:
TypeSafe's guidance for a Choice is to act on that probability, compared with a threshold
from settings.toml `[jev.thresholds]`. Jev is the one implementation (classifier/jev.py);
another decision model on OpenRouter can replace it behind this interface.

Tasks: document type (#18) and HS check (#19).
"""

from dataclasses import dataclass
from typing import Literal, Protocol

DocumentType = Literal["bl", "ci", "emf", "other"]
HsMatch = Literal["match", "mismatch", "cannot_tell"]


@dataclass(frozen=True)
class Answer:
    label: str
    probability: float  # of `label`, from 0 to 1


class Classifier(Protocol):
    def document_type(self, first_page: str) -> Answer | None:
        """Which document this first page belongs to: one of DocumentType.

        None when the model gave no answer (it declined the question).
        """
        ...

    def hs_check(self, description: str, hs_code: str, tariff_text: str) -> Answer | None:
        """Whether an invoice line's goods description fits the Customs Tariff text of its
        HS code's subheading: one of HsMatch. None when the model declined."""
        ...


def jev_threshold(settings: dict, name: str) -> float:
    """settings.toml `[jev.thresholds] <name>`: a number above 0 and at most 1.

    Anything else is refused before Jev is called: NaN, for one, would let every answer
    through, because no probability is ever below it.
    """
    threshold = settings["jev"]["thresholds"][name]
    number = isinstance(threshold, int | float) and not isinstance(threshold, bool)
    if not (number and 0 < threshold <= 1):
        raise ValueError(
            f"[jev.thresholds] {name} must be a number above 0 and at most 1, not {threshold!r}"
        )
    return threshold
