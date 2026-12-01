"""Fill plain-text header fields with read-back verification (issue #23).

Only text/integer/decimal fields, and only those issue #26 marks
`status = "verified"` in config/header_fields.toml: bl_number,
cargo_control_number, container (text); gross_weight (decimal); packages
(CCI, integer). Party fields (shipper, consignee, vendor, purchaser),
autocomplete fields (carrier_code, port_of_entry, package_type, currency),
eta and vessel_voyage are out of scope here (see issue #23).

Business decisions behind the formatting below (re-confirm if Candata's
screen or data change):
- gross_weight is the GROSS weight, in kg.
- Several container numbers are comma-separated.
`GROSS_WEIGHT_DECIMALS` and any limit on the container box's length were not
asked; the decimals value here is a placeholder, not a confirmed answer.

Never sends Enter, Esc (the emergency stop) or F-keys, and acts on nothing
but the target field's own control: a run ends with the screen left for a
person to review, and never saves or submits.
"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from src.rpa.locate import FieldCheckError, View, resolve_control
from src.rpa.safety import SafetyGuard

TEXT_FIELD_TYPES = {"text", "integer", "decimal"}

GROSS_WEIGHT_DECIMALS = 2  # NOT yet confirmed with the Candata user

_SPECIAL_KEYS = set("+^%~(){}")
_KEY_TOKEN_RE = re.compile(r"\{.\}|.")


class FillError(RuntimeError):
    """Raised when a field cannot be safely filled or verified. A stop, not a
    guess: the run ends here and a person looks."""


def escape_for_type_keys(text: str) -> str:
    """Escape pywinauto `type_keys`'s special characters (`+^%~(){}`) by
    wrapping each one in braces, so they are typed literally."""
    return "".join(f"{{{ch}}}" if ch in _SPECIAL_KEYS else ch for ch in text)


def _chunk_keys(escaped: str, chunk_size: int) -> list[str]:
    """Split already-escaped text into pieces of about `chunk_size` characters
    each, without ever splitting one `{X}` escape token across two pieces
    (which would send pywinauto an unterminated, malformed token)."""
    tokens = _KEY_TOKEN_RE.findall(escaped)
    return ["".join(tokens[i : i + chunk_size]) for i in range(0, len(tokens), chunk_size)]


def format_value(value: object, field_type: str, *, decimals: int = GROSS_WEIGHT_DECIMALS) -> str:
    """The exact text to type for `value`, per `field_type`."""
    if field_type == "integer":
        return str(round(value))
    if field_type == "decimal":
        return f"{float(value):.{decimals}f}"
    return str(value)


def values_match(typed: str, read_back: str, field_type: str) -> bool:
    """Whether what Candata shows after typing matches what was typed: text
    exactly; integer/decimal as numbers, ignoring formatting Candata adds
    (e.g. a thousands separator)."""
    if field_type == "text":
        return typed == read_back
    cleaned = read_back.replace(",", "").strip()
    try:
        return math.isclose(float(cleaned), float(typed), rel_tol=1e-9, abs_tol=1e-9)
    except ValueError:
        return False


@dataclass
class FieldActions:
    """The real UI actions this module performs on a resolved control,
    injected so the logic above and below is testable without pywinauto.
    `click_input`/`select_all`/`type_keys` return nothing; `read_value` reads
    the control's current text (e.g. `get_value()` or `window_text()`)."""

    click_input: Callable[[View], None]
    select_all: Callable[[View], None]
    type_keys: Callable[[View, str], None]
    read_value: Callable[[View], str]


def fill_text_field(
    field_name: str,
    field: dict,
    value: object,
    root: View,
    guard: SafetyGuard,
    actions: FieldActions,
    *,
    chunk_size: int = 8,
    wait_seconds: float = 10,
) -> str:
    """Fill one field and verify it by reading it back.

    Returns `"filled"`, or `"skipped"` for an empty `value` (the box is left
    untouched). Raises `FillError` on anything that should stop the run: the
    field not `"verified"`, not exactly one control, a box that already holds
    a different value, Esc pressed mid-type, or a read-back mismatch.
    """
    guard.check()
    guard.check_focus()

    if field.get("type") not in TEXT_FIELD_TYPES:
        raise FillError(f"{field_name}: not a text/integer/decimal field, out of scope here")
    if field.get("status") != "verified":
        raise FillError(
            f"{field_name}: status is not 'verified'; run tools/check_candata_fields.py first"
        )

    if value is None or value == "":
        return "skipped"

    try:
        control = resolve_control(root, field_name, field)
    except FieldCheckError as exc:
        raise FillError(str(exc)) from exc

    current = actions.read_value(control).strip()
    text = format_value(value, field["type"])
    if current and not values_match(text, current, field["type"]):
        raise FillError(
            f"{field_name}: the box already holds a different value; not overwriting it"
        )

    escaped = escape_for_type_keys(text)
    actions.click_input(control)
    guard.check()
    actions.select_all(control)
    guard.check()
    for chunk in _chunk_keys(escaped, chunk_size):
        actions.type_keys(control, chunk)
        guard.check()

    read_back = guard.wait_until(
        lambda: actions.read_value(control) or None,
        timeout=wait_seconds,
        what=f"{field_name} read-back",
    )
    if not values_match(text, read_back, field["type"]):
        raise FillError(f"{field_name}: read back {read_back!r} after typing {text!r}")
    return "filled"


def fill_header_fields(
    config: dict,
    values: dict[str, object],
    root: View,
    guard: SafetyGuard,
    make_actions: Callable[[str], FieldActions],
) -> dict[str, str]:
    """Fill every field named in `values` (field name -> the shipment's value
    for it) and verify each by reading it back.

    Refuses to start -- before touching anything -- unless `[meta]
    automation_enabled` is true in `config` and every named field is already
    `status = "verified"`. A person turns `automation_enabled` on in
    config/header_fields.toml after the dry runs issue #23 asks for; this
    code never does.
    """
    if not config.get("meta", {}).get("automation_enabled"):
        raise FillError("config/header_fields.toml: [meta] automation_enabled is not true")
    not_verified = [name for name in values if config.get(name, {}).get("status") != "verified"]
    if not_verified:
        raise FillError(f"not status = 'verified' yet: {', '.join(sorted(not_verified))}")

    return {
        name: fill_text_field(name, config[name], value, root, guard, make_actions(name))
        for name, value in values.items()
    }
