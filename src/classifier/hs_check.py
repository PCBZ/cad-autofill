"""The HS check of each invoice line (#19).

An invoice from China carries the exporter's national code (8 or 10 digits); only the
first 6 digits are harmonized across countries, so only they are checked. Jev is given
the Customs Tariff text of those 6 digits rather than asked what the code means: models
are poor at HS codes from memory, and comparing a description with a given text is the
easier task.

Code decides first, with no model call:
  - fewer than 6 digits             -> code_too_short
  - 6 digits not in the tariff table -> not_in_tariff
Then one Jev request per line: match, mismatch or cannot_tell when its probability reaches
`[jev.thresholds] hs_check`, not_checked below that or when Jev declines.

The check only flags lines. The code written to the xlsx stays as printed, and the broker
decides (design doc: the program does not correct HS codes).

The tariff table (`[hs_check] tariff`) is built locally by tools/build_tariff.py and is
not committed: CBSA's terms do not allow redistributing its content. Without the table,
or when a Jev request fails (network, timeout, a refused key), the whole check is skipped
(HsCheckSkipped) and the run goes on: an optional check never keeps the xlsx from being
written.

This module does not import the TypeSafe SDK; make_hs_checker opens Jev only when called.
"""

import re
from collections.abc import Callable
from pathlib import Path
from typing import get_args

from src.classifier.base import Classifier, HsMatch, jev_threshold
from src.schema import HsCheck, Line
from src.tariff import TariffError, load_tariff

HsChecker = Callable[[list[Line]], list[HsCheck]]


class HsCheckSkipped(Exception):
    """The HS check could not run; the message says why, `reason` is for the trace."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


def subheading(hs_code: str) -> str | None:
    """The first 6 digits of an HS code as "8406.90"; None with fewer than 6 digits."""
    digits = re.sub(r"\D", "", hs_code)
    if len(digits) < 6:
        return None
    return f"{digits[:4]}.{digits[4:6]}"


def check_lines(
    lines: list[Line], classifier: Classifier, subheadings: dict[str, str], threshold: float
) -> list[HsCheck]:
    return [_check(line, classifier, subheadings, threshold) for line in lines]


def _check(
    line: Line, classifier: Classifier, subheadings: dict[str, str], threshold: float
) -> HsCheck:
    code = subheading(line.hs_code)
    if code is None:
        return HsCheck(line_no=line.line_no, outcome="code_too_short")
    text = subheadings.get(code)
    if text is None:
        return HsCheck(line_no=line.line_no, outcome="not_in_tariff", subheading=code)
    answer = classifier.hs_check(line.description, line.hs_code, text)
    if answer is None:
        return HsCheck(line_no=line.line_no, outcome="not_checked", subheading=code)
    if answer.label not in get_args(HsMatch) or answer.probability < threshold:
        return HsCheck(
            line_no=line.line_no,
            outcome="not_checked",
            subheading=code,
            probability=answer.probability,
        )
    return HsCheck(
        line_no=line.line_no,
        outcome=answer.label,
        subheading=code,
        probability=answer.probability,
    )


def uses_hs_check(settings: dict) -> bool:
    """settings.toml `[hs_check] enabled` (off when the section is missing)."""
    enabled = settings.get("hs_check", {}).get("enabled", False)
    if not isinstance(enabled, bool):
        # ValueError, like every settings error main.py reports before a run.
        raise ValueError(f"[hs_check] enabled must be true or false, not {enabled!r}")  # noqa: TRY004
    return enabled


def check_hs_settings(settings: dict) -> None:
    """Raise ValueError if the HS check's settings are not valid."""
    if uses_hs_check(settings):
        jev_threshold(settings, "hs_check")


def make_hs_checker(settings: dict, root: Path) -> HsChecker | None:
    """The HS check for ShipmentFlow's classify step, or None when it is off.

    The table is read when the check runs, so a missing table skips the check instead of
    stopping a run before extraction. A failed Jev request skips the whole check rather
    than marking lines "not checked", which would read as Jev being unsure.
    """
    if not uses_hs_check(settings):
        return None
    threshold = jev_threshold(settings, "hs_check")
    path = root / settings["hs_check"]["tariff"]

    def check(lines: list[Line]) -> list[HsCheck]:
        try:
            subheadings = load_tariff(path)
        except TariffError as e:
            raise HsCheckSkipped(str(e), "no tariff table") from None
        from typesafe_sdk import TypeSafeError

        from src.classifier.jev import open_jev

        try:
            with open_jev(settings) as classifier:
                return check_lines(lines, classifier, subheadings, threshold)
        except TypeSafeError as e:
            # The type only: an error's text is the service's and is not needed here.
            raise HsCheckSkipped(
                f"a Jev request failed ({type(e).__name__}); run extract again later",
                "jev request failed",
            ) from None

    return check
