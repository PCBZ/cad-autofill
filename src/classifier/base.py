"""The classifier interface (design doc, "Jev classification").

Code decides with these answers, so each one carries the probability of the label chosen:
TypeSafe's guidance for a Choice is to act on that probability, compared with a threshold
from settings.toml `[jev.thresholds]`. Jev is the one implementation (classifier/jev.py);
another decision model on OpenRouter can replace it behind this interface.

Document type is the first task (#18). HS check and unit mapping (#19) are added here when
they are written.
"""

from dataclasses import dataclass
from typing import Literal, Protocol

DocumentType = Literal["bl", "ci", "emf", "other"]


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
