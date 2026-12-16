"""Fill drop-down/autocomplete header fields with exact-match selection and
read-back verification (issue #24).

Scope: the four `type = "autocomplete"` fields in config/header_fields.toml --
carrier_code, port_of_entry (header); package_type, currency (CCI). Only
fields already `status = "verified"`. Country, port and currency codes are
typed, then selected from the candidate list Candata shows, never left to
Enter (which could silently accept the wrong, merely-closest candidate, or do
nothing useful): per the design doc, "type the value, wait for the candidate
list to appear, and select the exact match instead of just pressing Enter."

OPEN QUESTION, not yet answered against real Candata: what a candidate's
displayed text actually looks like (the bare code, e.g. "USD", or "code -
description", e.g. "USD - US Dollar"). This module compares the shipment's
value against a candidate's name exactly as given; if Candata's candidates
are not bare codes, `is_exact_match` (or the caller's `value`) needs
adjusting once that is confirmed with real inspection, the same way
src/rpa/locate.py's relations needed fixing after inspecting real Candata.

Never sends Enter, Esc (the emergency stop) or F-keys, and acts on nothing
but the target field's own control and its own candidate list: a run ends
with the screen left for a person to review, and never saves or submits.
"""

from collections.abc import Callable
from dataclasses import dataclass

from src.rpa.keystrokes import chunk_keys, escape_for_type_keys
from src.rpa.locate import FieldCheckError, View, resolve_control
from src.rpa.safety import SafetyGuard

AUTOCOMPLETE_FIELD_TYPE = "autocomplete"


class FillError(RuntimeError):
    """Raised when a field cannot be safely filled or verified. A stop, not a
    guess: the run ends here and a person looks."""


@dataclass
class AutocompleteActions:
    """The real UI actions this module performs, injected so the logic above
    and below is testable without pywinauto.

    `click_input`/`select_all`/`type_keys`/`select_candidate` return nothing;
    `read_value` reads the control's current text; `list_candidates` reads the
    currently shown candidate list (each a `View`-like object whose `.name`
    is its displayed text) and should return an empty list, not raise, while
    the list has not appeared yet.
    """

    click_input: Callable[[View], None]
    select_all: Callable[[View], None]
    type_keys: Callable[[View, str], None]
    read_value: Callable[[View], str]
    list_candidates: Callable[[View], list[View]]
    select_candidate: Callable[[View], None]


def fill_autocomplete_field(
    field_name: str,
    field: dict,
    value: object,
    root: View,
    guard: SafetyGuard,
    actions: AutocompleteActions,
    *,
    chunk_size: int = 8,
    candidate_wait_seconds: float = 5,
    wait_seconds: float = 10,
    check_popups: Callable[[], None] = lambda: None,
) -> str:
    """Fill one autocomplete field and verify it by reading it back.

    Returns `"filled"`, or `"skipped"` for an empty `value` (the box is left
    untouched). Raises `FillError` on anything that should stop the run: the
    field not an autocomplete field or not `"verified"`, not exactly one
    control, a box that already holds a different value, no exact candidate
    match (or more than one), or a read-back mismatch. Raises `StopRun` (via
    `guard`) for Esc, Candata losing focus, or `check_popups` finding an
    unexpected window: all three are checked before every click, select-all,
    typed chunk and candidate selection, and on every poll of the waits.
    """

    def tick() -> None:
        guard.check_focus()  # also checks the stop signal
        check_popups()

    tick()

    if field.get("type") != AUTOCOMPLETE_FIELD_TYPE:
        raise FillError(f"{field_name}: not an autocomplete field, out of scope here")
    if field.get("status") != "verified":
        raise FillError(
            f"{field_name}: status is not 'verified'; run tools/check_candata_fields.py first"
        )

    if value is None or value == "":
        return "skipped"
    text = str(value)

    try:
        control = resolve_control(root, field_name, field)
    except FieldCheckError as exc:
        raise FillError(str(exc)) from exc

    current = actions.read_value(control).strip()
    if current and current != text:
        raise FillError(
            f"{field_name}: the box already holds a different value; not overwriting it"
        )

    escaped = escape_for_type_keys(text)
    tick()
    actions.click_input(control)
    tick()
    actions.select_all(control)
    for chunk in chunk_keys(escaped, chunk_size):
        tick()
        actions.type_keys(control, chunk)
    tick()

    candidates = guard.wait_until(
        lambda: (tick(), actions.list_candidates(control) or None)[-1],
        timeout=candidate_wait_seconds,
        what=f"{field_name} candidate list",
    )
    exact = [c for c in candidates if c.name == text]
    if not exact:
        raise FillError(f"{field_name}: no exact candidate match for {text!r}")
    if len(exact) > 1:
        raise FillError(f"{field_name}: more than one exact candidate match for {text!r}")

    tick()
    actions.select_candidate(exact[0])
    tick()

    read_back = guard.wait_until(
        lambda: (tick(), actions.read_value(control) or None)[-1],
        timeout=wait_seconds,
        what=f"{field_name} read-back",
    )
    if read_back != text:
        raise FillError(f"{field_name}: read back {read_back!r} after selecting {text!r}")
    return "filled"


def fill_autocomplete_fields(
    config: dict,
    values: dict[str, object],
    root: View,
    guard: SafetyGuard,
    make_actions: Callable[[str], AutocompleteActions],
) -> dict[str, str]:
    """Fill every field named in `values` (field name -> the shipment's value
    for it) and verify each by reading it back.

    Refuses to start -- before touching anything -- unless `[meta]
    automation_enabled` is true in `config` and every named field is already
    `status = "verified"`. A person turns `automation_enabled` on in
    config/header_fields.toml after this issue's dry runs; this code never
    does.
    """
    if not config.get("meta", {}).get("automation_enabled"):
        raise FillError("config/header_fields.toml: [meta] automation_enabled is not true")
    not_verified = [name for name in values if config.get(name, {}).get("status") != "verified"]
    if not_verified:
        raise FillError(f"not status = 'verified' yet: {', '.join(sorted(not_verified))}")

    return {
        name: fill_autocomplete_field(name, config[name], value, root, guard, make_actions(name))
        for name, value in values.items()
    }
